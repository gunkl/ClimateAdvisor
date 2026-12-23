"""Linked zones (Issue #1986): what a room zone knows about the main zone it belongs to.

Occupant view: a bedroom with its own heater shares walls, a door and often ducts or radiators with the main zone. Its
own learning used to credit all the warmth that came from there to its own heater. A linked room zone records what the
main zone was doing on every chart row, learns the two apart (``predictor_v4``'s ``c_n`` / ``q_n``) and forecasts with
what the main zone is expected to do.

Only the room side reads its neighbour. The main zone keeps learning as before: in simulated homes the same terms made
its own estimate worse, because its rooms follow its temperature too closely to tell the two apart.

Pure (no Home Assistant, no clock): the coordinator reads the main zone and hands the values in. A zone without a link
gets nothing from here. Temperatures are internal degrees F.

Chart row columns: ``near_f`` (the main zone's temperature, null when it could not be read) and ``near_u`` (its heating
share 0..1, cooling as a negative share).
"""

from __future__ import annotations

import bisect
import copy
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .const import (
    CONF_GUEST_TOGGLE,
    CONF_GUEST_TOGGLE_INVERT,
    CONF_HOME_TOGGLE,
    CONF_HOME_TOGGLE_INVERT,
    CONF_LINKED_COOLING_ORDER,
    CONF_LINKED_FOLLOW_HIGH_COST,
    CONF_LINKED_FOLLOW_OCCUPANCY,
    CONF_LINKED_HEATING_ORDER,
    CONF_LINKED_HOUSE_HEATING,
    CONF_LINKED_MAIN_ZONE,
    CONF_LINKED_TURNS_WHEN_HOME,
    CONF_VACATION_TOGGLE,
    CONF_VACATION_TOGGLE_INVERT,
)

#: Entry data key of a room zone's link: the main zone's config entry id. No key: an ordinary zone.
LINK_MAIN = CONF_LINKED_MAIN_ZONE
#: Everything a link saves; an ordinary zone has none of these keys.
LINK_KEYS: tuple[str, ...] = (
    CONF_LINKED_MAIN_ZONE,
    CONF_LINKED_FOLLOW_OCCUPANCY,
    CONF_LINKED_FOLLOW_HIGH_COST,
    CONF_LINKED_HEATING_ORDER,
    CONF_LINKED_COOLING_ORDER,
    CONF_LINKED_TURNS_WHEN_HOME,
)
#: The choices that apply at once (a selector or Settings): a room's two orders, a main zone's house-wide choice.
LINKED_CHOICE_KEYS: tuple[str, ...] = (
    CONF_LINKED_HEATING_ORDER,
    CONF_LINKED_COOLING_ORDER,
    CONF_LINKED_HOUSE_HEATING,
)
#: One main zone and at most this many room zones (owner decision 2026-12-23).
MAX_ROOM_ZONES = 5

SCHEDULES_KEY = "schedules"
_TOGGLES: tuple[str, ...] = (CONF_HOME_TOGGLE, CONF_VACATION_TOGGLE, CONF_GUEST_TOGGLE)
OCCUPANCY_KEYS: tuple[str, ...] = (
    *_TOGGLES,
    CONF_HOME_TOGGLE_INVERT,
    CONF_VACATION_TOGGLE_INVERT,
    CONF_GUEST_TOGGLE_INVERT,
)
#: The settings a room zone can take from its main zone.
FOLLOWED_KEYS: tuple[str, ...] = (*OCCUPANCY_KEYS, SCHEDULES_KEY)

ROW_TEMP = "near_f"
ROW_DUTY = "near_u"
ROW_MIN_CHANGE_F = 0.5  # a move this large between two chart rows writes one
_ROW_MIN_CHANGE_DUTY = 0.1

#: A room is learned apart from its main zone once the history holds this many hours of each one running alone
TURN_LEARNED_ALONE_H = 10.0
TURN_LEARN_DAYS = 60  # over this many days: the seasons change what is worth knowing

USUAL_DAYS = 7  # the main zone's usual running, by hour of day, over this many days
_USUAL_MAX_ROW_S = 1800.0  # a row speaks for at most this long
_USUAL_MIN_S = 3600.0  # an hour of day needs this much recorded time
_USUAL_WITHIN_F = 1.0  # the main zone is expected to run only this close to the temperature it is set to

Near = tuple[float | None, float]


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def main_zone_id(config: Mapping[str, Any] | None) -> str | None:
    """The main zone a room zone is linked to, or None for an ordinary zone."""
    value = config.get(LINK_MAIN) if isinstance(config, Mapping) else None
    return value if isinstance(value, str) and value else None


def linked_rooms(zones: Mapping[str, Mapping[str, Any]], main_id: str) -> list[str]:
    """The room zones linked to ``main_id``. ``zones``: every zone's saved settings by entry id."""
    return [zone for zone, data in zones.items() if zone != main_id and main_zone_id(data) == main_id]


def main_zone_choices(zones: Mapping[str, Mapping[str, Any]], zone_id: str | None) -> list[str]:
    """The zones ``zone_id`` (None: a zone being set up) can be linked to.

    One level only: a zone with room zones of its own cannot become a room zone, and a room zone cannot be a main zone.
    A main zone that already has ``MAX_ROOM_ZONES`` other room zones is left out."""
    if zone_id is not None and linked_rooms(zones, zone_id):
        return []
    return [
        zone
        for zone, data in zones.items()
        if zone != zone_id
        and main_zone_id(data) is None
        and len([r for r in linked_rooms(zones, zone) if r != zone_id]) < MAX_ROOM_ZONES
    ]


def follows_occupancy(own: Mapping[str, Any], main: Mapping[str, Any] | None) -> bool:
    """Whether a room zone uses its main zone's home / vacation / guest toggles (the main zone has any)."""
    return (
        main is not None
        and own.get(CONF_LINKED_FOLLOW_OCCUPANCY, True) is not False
        and any(main.get(key) for key in _TOGGLES)
    )


def follows_high_cost(own: Mapping[str, Any], main: Mapping[str, Any] | None) -> bool:
    """Whether a room zone uses its main zone's TOU schedules (the main zone has any)."""
    return (
        main is not None and own.get(CONF_LINKED_FOLLOW_HIGH_COST, True) is not False and bool(main.get(SCHEDULES_KEY))
    )


def running_settings(own: Mapping[str, Any], main: Mapping[str, Any] | None) -> dict[str, Any]:
    """The settings a zone runs with: its own, less what it takes from its main zone.

    ``main``: the main zone's saved settings, None for an ordinary zone (or when the main zone is gone or disabled), and
    then the result is ``own`` unchanged. The toggles or the schedules of a main zone that has none are not taken: the
    room zone's own stay in use. Never saved."""
    out = dict(own)
    if main is None:
        return out
    if follows_occupancy(own, main):
        for key in OCCUPANCY_KEYS:
            if key in main:
                out[key] = main[key]
            else:
                out.pop(key, None)
    if follows_high_cost(own, main):
        out[SCHEDULES_KEY] = copy.deepcopy(main[SCHEDULES_KEY])
    return out


def row_columns(temp_f: float | None, action: str | None, heat_share: float | None = None) -> dict[str, float | None]:
    """The chart row columns: the main zone's temperature and how hard it heats (or, negative, cools) now."""
    share = 0.0
    if action == "heating":
        share = 1.0 if heat_share is None else min(1.0, max(0.0, heat_share))
    elif action == "cooling":
        share = -1.0
    temp = _num(temp_f)
    return {ROW_TEMP: None if temp is None else round(temp, 2), ROW_DUTY: round(share, 3)}


def needs_row(last_row: Mapping[str, Any] | None, columns: Mapping[str, float | None]) -> bool:
    """True when the main zone changed enough since the last chart row for the learning to need a new one."""
    if not columns:
        return False
    if last_row is None or ROW_DUTY not in last_row:
        return True
    was, now = _num(last_row.get(ROW_DUTY)) or 0.0, _num(columns.get(ROW_DUTY)) or 0.0
    if abs(now - was) >= _ROW_MIN_CHANGE_DUTY:
        return True
    before, after = _num(last_row.get(ROW_TEMP)), _num(columns.get(ROW_TEMP))
    if before is None or after is None:
        return (before is None) != (after is None)
    return abs(after - before) >= ROW_MIN_CHANGE_F


def alone_hours(rows: Iterable[Mapping[str, Any]], now: datetime) -> dict[str, tuple[float, float]]:
    """For heating and for cooling: the hours the room ran while its main zone did not, and the other way round.

    From a room zone's chart rows of the last ``TURN_LEARN_DAYS``. Rows from before the link hold no main zone and do
    not count."""
    since = now - timedelta(days=TURN_LEARN_DAYS)
    seconds = {"heat": [0.0, 0.0], "cool": [0.0, 0.0]}
    last: tuple[datetime, str, float] | None = None
    for row in rows:
        try:
            ts = datetime.fromisoformat(str(row.get("ts")))
        except ValueError:
            continue
        if ts.tzinfo is None or ts < since or ts > now:
            continue
        if last is not None:
            held = min(_USUAL_MAX_ROW_S, max(0.0, (ts - last[0]).total_seconds()))
            for family, action, sign in (("heat", "heating", 1.0), ("cool", "cooling", -1.0)):
                own, near = last[1] == action, last[2] * sign > 0
                if own != near:
                    seconds[family][0 if own else 1] += held
        duty = _num(row.get(ROW_DUTY))
        last = None if duty is None else (ts, str(row.get("hvac") or ""), duty)
    return {family: (own / 3600.0, near / 3600.0) for family, (own, near) in seconds.items()}


def still_to_learn(rows: Iterable[Mapping[str, Any]], now: datetime) -> tuple[frozenset[str], frozenset[str]]:
    """``(the room's device, the main zone's)``: the jobs (``heat`` / ``cool``) each has not yet been seen doing alone
    for long enough to tell the two apart (Issue #1986)."""
    hours = alone_hours(rows, now)
    own, near = (frozenset(f for f, h in hours.items() if h[side] < TURN_LEARNED_ALONE_H) for side in (0, 1))
    return own, near


def usual_duty_by_hour(rows: Iterable[Mapping[str, Any]], now: datetime) -> tuple[float, ...]:
    """The main zone's usual heating (less cooling) share for each local hour of day, from the last days' chart rows.

    An hour of day with too little recorded reads 0: nothing is expected of the main zone then."""
    since = now - timedelta(days=USUAL_DAYS)
    seconds, amount = [0.0] * 24, [0.0] * 24
    last: tuple[datetime, float] | None = None
    for row in rows:
        try:
            ts = datetime.fromisoformat(str(row.get("ts")))
        except ValueError:
            continue
        if ts.tzinfo is None or ts < since or ts > now:
            continue
        if last is not None:
            held = min(_USUAL_MAX_ROW_S, max(0.0, (ts - last[0]).total_seconds()))
            hour = last[0].astimezone(now.tzinfo).hour
            seconds[hour] += held
            amount[hour] += held * last[1]
        duty = _num(row.get(ROW_DUTY))
        last = None if duty is None else (ts, duty)
    return tuple(a / s if s >= _USUAL_MIN_S else 0.0 for a, s in zip(amount, seconds, strict=True))


@dataclass(frozen=True)
class NeighbourForecast:
    """What the main zone is expected to do: its forecast path (else its reading now, held) and its usual running.

    The usual running is from days when it was set as usual. It counts only for a job the main zone can do now, and only
    in hours when its own forecast has it at the temperature it is set to then: not while it is Off, on Away
    temperatures the house has not cooled down to yet, or held back because the rooms heat themselves."""

    path: Sequence[tuple[float, float]] = ()  # (epoch, degrees F), ascending
    usual: Sequence[float] = field(default=(0.0,) * 24)
    band: Sequence[tuple[float, float, float]] = ()  # (epoch, heat to, cool to), ascending; empty: not known
    can: frozenset[str] = frozenset({"heat", "cool"})
    now: datetime | None = None

    def temp_at(self, epoch: float) -> float | None:
        """The main zone's expected temperature; the nearest end of the path outside it."""
        if not self.path:
            return None
        i = bisect.bisect_right(self.path, (epoch, math.inf))
        if i == 0:
            return self.path[0][1]
        if i == len(self.path):
            return self.path[-1][1]
        (t0, v0), (t1, v1) = self.path[i - 1], self.path[i]
        return v0 if t1 <= t0 else v0 + (v1 - v0) * (epoch - t0) / (t1 - t0)

    def _share(self, epoch: float, hour: int) -> float:
        """The usual heating (less cooling) share of an hour of day, or 0 when it is not to be expected then."""
        usual = self.usual[hour]
        if usual == 0.0:
            return 0.0
        heats = usual > 0
        if ("heat" if heats else "cool") not in self.can:
            return 0.0
        temp = self.temp_at(epoch)
        if temp is None or not self.band:
            return usual
        i = max(0, bisect.bisect_right(self.band, (epoch, math.inf, math.inf)) - 1)
        _ts, lower, upper = self.band[i]
        near = temp <= lower + _USUAL_WITHIN_F if heats else temp >= upper - _USUAL_WITHIN_F
        return usual if near else 0.0

    def at(self, epoch: float) -> Near:
        """``(temperature, share)`` at a moment."""
        assert self.now is not None  # narrowing: a forecast is built with its moment
        return self.temp_at(epoch), self._share(epoch, datetime.fromtimestamp(epoch, self.now.tzinfo).hour)

    def at_hour(self, hour: float) -> Near:
        """``(temperature, share)`` at the next time the local clock shows ``hour`` (fractional)."""
        assert self.now is not None  # narrowing: as above
        clock = self.now.hour + self.now.minute / 60
        epoch = self.now.timestamp() + ((hour - clock) % 24) * 3600
        return self.temp_at(epoch), self._share(epoch, int(hour) % 24)


def forecast(
    *,
    now: datetime,
    reading_f: float | None,
    path: Iterable[Mapping[str, Any]] | None,
    rows: Iterable[Mapping[str, Any]],
    band: Iterable[Mapping[str, Any]] | None = None,
    can: frozenset[str] = frozenset({"heat", "cool"}),
) -> NeighbourForecast | None:
    """The main zone's expected future for a room zone's own forecast; None when its temperature is not known.

    ``band``: the temperatures it is set to, by the hour; ``can``: the jobs it can do now."""
    points: list[tuple[float, float]] = []
    for item in path or ():
        temp = _num(item.get("temp"))
        try:
            ts = datetime.fromisoformat(str(item.get("ts")))
        except ValueError:
            continue
        if temp is not None and ts.tzinfo is not None and ts > now:
            points.append((ts.timestamp(), temp))
    reading = _num(reading_f)
    if reading is not None:
        points.append((now.timestamp(), reading))
    if not points:
        return None
    held: list[tuple[float, float, float]] = []
    for item in band or ():
        lower, upper = _num(item.get("lower")), _num(item.get("upper"))
        try:
            ts = datetime.fromisoformat(str(item.get("ts")))
        except ValueError:
            continue
        if lower is not None and upper is not None and ts.tzinfo is not None:
            held.append((ts.timestamp(), lower, upper))
    return NeighbourForecast(
        path=sorted(points), usual=usual_duty_by_hour(rows, now), band=sorted(held), can=can, now=now
    )
