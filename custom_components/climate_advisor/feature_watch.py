"""What the zone's features do now, and what they did in the last week (Issue #2179). Pure: no Home Assistant.

Occupant view: the Activity record says when a comfort period, a high-cost period or an outdoor limit began and ended,
and Analysis says what each did over seven days. Nothing here decides anything: it only notes what other parts decided.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from .time_utils import seconds_since

HIGH_COST: Final = "high_cost"
COMFORT_PERIOD: Final = "comfort_period"
START_EARLY: Final = "start_early"
AWAY_OFF: Final = "away_off"
LINKED_WAIT: Final = "linked_wait"
LINKED_TEST: Final = "linked_test"
NO_HEAT: Final = "no_heat"
NO_COOL: Final = "no_cool"
REFUSING: Final = "refusing"

#: Everything that is watched, in the order the pages show it.
WATCHED: Final[tuple[str, ...]] = (
    HIGH_COST,
    COMFORT_PERIOD,
    START_EARLY,
    AWAY_OFF,
    LINKED_WAIT,
    LINKED_TEST,
    NO_HEAT,
    NO_COOL,
    REFUSING,
)
#: Their start already has an Activity row of its own.
ANNOUNCED_ELSEWHERE: Final = frozenset({START_EARLY})

EVENT_STARTED: Final = "feature_started"
EVENT_ENDED: Final = "feature_ended"
EVENT_TURNED_ON: Final = "thermostat_turned_on"

# Counted in the week from events that other parts already record.
ARRIVAL: Final = "arrival"
TAKEOVER: Final = "backup_takeover"
BLOWER: Final = "blower_balancing"
TURNED_ON: Final = "turned_on"
COUNTED: Final[tuple[str, ...]] = (ARRIVAL, TAKEOVER, BLOWER, TURNED_ON)

WEEK: Final = timedelta(days=7)
READY_WITHIN_F: Final = 1.0  # a start that ended this close to its temperature was ready on time


@dataclass(frozen=True)
class Spell:
    """One stretch of a feature acting: since when, the heating and cooling minutes of that day at its start, and what
    the Activity row needs."""

    since: datetime
    ran_min: float | None = None
    facts: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"since": self.since.isoformat(), "ran_min": self.ran_min, "facts": dict(self.facts)}

    @classmethod
    def from_dict(cls, raw: Any) -> Spell | None:
        """A saved stretch; None for anything damaged."""
        if not isinstance(raw, Mapping):
            return None
        since = _time(raw.get("since"))
        ran, facts = raw.get("ran_min"), raw.get("facts")
        if since is None:
            return None
        return cls(since, _number(ran), {str(k): v for k, v in facts.items()} if isinstance(facts, Mapping) else {})


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _time(value: Any) -> datetime | None:
    """An aware time from its text; None for anything else."""
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return when if when is not None and when.tzinfo is not None else None


def ended_payload(name: str, spell: Spell, now: datetime, ran_min: float | None) -> dict[str, Any]:
    """The event of a stretch that is over. ``ran_min``: heating and cooling minutes of today; what ran during the
    stretch is left out when it passed midnight, because the count starts again there."""
    out: dict[str, Any] = {
        "feature": name,
        "since": spell.since.isoformat(),
        "minutes": round(max(0.0, seconds_since(spell.since, now=now)) / 60),
        **spell.facts,
    }
    same_day = spell.since.astimezone(now.tzinfo).date() == now.date()
    if same_day and ran_min is not None and spell.ran_min is not None and ran_min >= spell.ran_min:
        out["ran_min"] = round(ran_min - spell.ran_min)
    return out


def ready_on_time(event: Mapping[str, Any]) -> bool | None:
    """Whether a "Start early" had the room at its temperature when it ended; None when it was called off before its
    time or the room could not be read."""
    target, room = _number(event.get("target")), _number(event.get("indoor_f"))
    ready, ended = _time(event.get("ready_at")), _time(event.get("time"))
    if target is None or room is None or ready is None or ended is None or ended < ready - timedelta(minutes=2):
        return None
    return room <= target + READY_WITHIN_F if event.get("mode") == "cool" else room >= target - READY_WITHIN_F


def _counted_as(event: Mapping[str, Any]) -> str | None:
    kind = event.get("type")
    if kind == "arrival_preheat_started":
        return ARRIVAL
    if kind == "blower_balance_ended":
        return BLOWER
    if kind == EVENT_TURNED_ON:
        return TURNED_ON
    if kind == "heat_source_hold" and event.get("phase") == "released" and event.get("reason") == "takeover":
        return TAKEOVER
    return None


def week_summary(
    events: Iterable[Mapping[str, Any]], acting: Mapping[str, Spell], now: datetime
) -> list[dict[str, Any]]:
    """What each feature did in the last seven days, in page order; a feature that did nothing is left out.

    ``times``; ``minutes`` in total (watched features, the part inside the week, the stretch under way included);
    ``ran_min``: heating and cooling during them, only when known for every one; ``ready`` of ``checked`` early starts;
    ``now``: it is acting."""
    start = now - WEEK
    rows: dict[str, dict[str, Any]] = {}

    def row(name: str) -> dict[str, Any]:
        return rows.setdefault(name, {"id": name, "times": 0, "now": False})

    for event in events:
        when = _time(event.get("time"))
        if when is None or when < start:
            continue
        if event.get("type") != EVENT_ENDED:
            counted = _counted_as(event)
            if counted is not None:
                row(counted)["times"] += 1
            continue
        name = event.get("feature")
        if name not in WATCHED:
            continue
        found = row(str(name))
        found["times"] += 1
        began = max(_time(event.get("since")) or when, start)
        found["minutes"] = found.get("minutes", 0) + round(max(0.0, seconds_since(began, now=when)) / 60)
        found.setdefault("ran", []).append(_number(event.get("ran_min")))
        if name == START_EARLY and (ready := ready_on_time(event)) is not None:
            found["checked"] = found.get("checked", 0) + 1
            found["ready"] = found.get("ready", 0) + int(ready)
    for name, spell in acting.items():
        if name not in WATCHED:
            continue
        found = row(name)
        found["times"] += 1
        found["now"] = True
        found["minutes"] = found.get("minutes", 0) + round(
            max(0.0, seconds_since(max(spell.since, start), now=now)) / 60
        )
        found.setdefault("ran", []).append(None)
    for found in rows.values():
        ran = found.pop("ran", None)
        if ran and all(r is not None for r in ran):
            found["ran_min"] = round(sum(ran))
    return [rows[name] for name in (*WATCHED, *COUNTED) if name in rows]
