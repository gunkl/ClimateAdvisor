"""A fireplace or wood stove on the zone, driven by the user's "fireplace on" signal (Issue #1545).

Occupant view: while the fire burns, Climate Advisor holds heating at the Away range when the zone's heat-hold option is
on (Issue #1892, off by default; off, heating follows the comfort range), runs no cooling and no whole-house fan,
spreads the fire room's heat with the furnace blower when a fireplace-room sensor is set, keeps the fire out of every
thermal model's learning, and says when a room gets too warm. Climate Advisor never
turns a fireplace on and never regulates it; it only turns a switch or helper off when everyone leaves (on by default)
or when a manual helper has been left on for six hours.

This module is pure (no Home Assistant import, no clock, no logging). The zone part (``fireplace_live``) owns one
:class:`FireplaceSession` per zone (persisted under ``STATE_KEY`` in the zone's state file, additive), feeds it the
signal and the readings, and acts on the answers. Spec: ``docs/08-COMPUTATION-REFERENCE.md`` "Fireplace".

Thresholds (chosen in simulation, ``tools/sim_harness/fire_night.py``; all internal degrees F):

* Blower circulation starts when the fire room is ``CIRC_START_GAP_F`` above the main sensor and stops when the gap is
  back to ``CIRC_STOP_GAP_F``, with ``CIRC_MIN_DWELL_S`` between two changes (no short cycling of the blower).
* The learning mask lasts while the signal is on, then for a tail: until the fire room is back within
  ``TAIL_CONVERGED_F`` of the main sensor (at most ``TAIL_MAX_S``), or ``TAIL_FIXED_S`` without a room reading. The
  fireplace room is left out of room steering and blower balancing for the same time (Issue #1920).
* Heat notices: at the comfort ceiling, at the ceiling plus ``ALERT_MARGIN`` (3 F, 1.5 C), then while it still rises,
  each at most every ``RISE_NOTIFY_INTERVAL_S``; an extreme alert at ``EXTREME`` (85 F, 29.5 C), once per fire and
  again only when the room is ``EXTREME_STEP`` (5 F, 3 C) hotter than the last one said. A dip in the reading or a
  flicker of the signal never shortens those limits (Issue #1897: a stove's reading wobbles all the time).
* A fireplace-room sensor that reads ``STOVE_SENSOR_F`` is on the stove, not in the room (Issue #1897): it still drives
  the blower, and the heat notices read another sensor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .const import (
    CONF_FAN_ENTITY,
    CONF_FAN_REMOTE_ENTITY,
    CONF_FAN_STATE_ENTITY,
    CONF_GUEST_TOGGLE,
    CONF_HOME_TOGGLE,
    CONF_SECOND_CLIMATE_ENTITY,
    CONF_VACATION_TOGGLE,
)
from .time_utils import seconds_since

STATE_KEY = "fireplace"

#: Domains the "fireplace on" signal may come from (plug power or a temperature rule is the user's own template
#: binary_sensor). Only a switch or an input_boolean can be turned off by Climate Advisor.
SIGNAL_DOMAINS: tuple[str, ...] = ("switch", "input_boolean", "binary_sensor")
CONTROLLABLE_DOMAINS: frozenset[str] = frozenset({"switch", "input_boolean"})
#: A manual helper (input_boolean) that nothing else turns off is turned off after this long (owner ruling).
MANUAL_AUTO_OFF_S = 6 * 3600

#: Blower circulation (fire room minus main sensor). Simulation: ``fire_night.sweep()``.
CIRC_START_GAP_F = 3.0
CIRC_STOP_GAP_F = 1.0
CIRC_MIN_DWELL_S = 600

#: The learning tail after the fire goes out.
TAIL_CONVERGED_F = 1.0
TAIL_FIXED_S = 4 * 3600
TAIL_MAX_S = 6 * 3600

#: Heat notices.
ALERT_MARGIN_F = 3.0
ALERT_MARGIN_C_F = 1.5 * 1.8  # 1.5 C, as a degF delta
EXTREME_F = 85.0
EXTREME_C_F = 29.5 * 1.8 + 32.0  # 29.5 C in degF
RISE_NOTIFY_INTERVAL_S = 3600
RISE_STEP_F = 0.5  # "still rising": at least this much above the reading the last notice quoted
EXTREME_REPEAT_S = 1800
EXTREME_STEP_F = 5.0  # the extreme alert is said again only this much above the last one
EXTREME_STEP_C_F = 3.0 * 1.8  # 3 C, as a degF delta
#: Below the ceiling by this much, the notice sequence starts over (a later climb is news again).
ALERT_RESET_F = 1.0
#: A signal off for less than this is the same fire (a flicker, a reload of wood): what was said still counts.
NEW_FIRE_GAP_S = 3600
#: No room gets this hot (49 C): the "room" sensor sits on the stove or its pipe.
STOVE_SENSOR_F = 120.0
#: A fire at least this long whose readings all stayed below STOVE_SENSOR_F shows the sensor was moved off the stove.
STOVE_SENSOR_CLEAR_S = 3600

#: The signal unavailable or missing this long is announced (a restart's short blip is not).
SIGNAL_LOST_NOTIFY_S = 300
#: ... and at most this often: a signal that keeps dropping out is one problem, not a new one each time (Issue #1897).
SIGNAL_LOST_REPEAT_S = 3600

ALERT_CEILING = "ceiling"
ALERT_MARGIN = "margin"
ALERT_RISING = "rising"
ALERT_EXTREME = "extreme"
ALERT_KINDS: frozenset[str] = frozenset({ALERT_CEILING, ALERT_MARGIN, ALERT_RISING, ALERT_EXTREME})


def _parse(value: Any) -> datetime | None:
    """A stored ISO timestamp as an aware datetime, else None (a bad, naive or missing value reads as unset)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def signal_domain(entity_id: str | None) -> str | None:
    """The signal's domain when it is one the fireplace accepts, else None."""
    if not isinstance(entity_id, str) or "." not in entity_id:
        return None
    domain = entity_id.split(".", 1)[0]
    return domain if domain in SIGNAL_DOMAINS else None


#: A zone's own control entities (its fans, occupancy toggles and thermostats). A fireplace signal may never be one of
#: them, in any zone: the fireplace turn-off would then switch off a fan, the occupancy or a thermostat (security M2).
CONTROL_ENTITY_KEYS: tuple[str, ...] = (
    CONF_FAN_ENTITY,
    CONF_FAN_REMOTE_ENTITY,
    CONF_FAN_STATE_ENTITY,
    CONF_HOME_TOGGLE,
    CONF_VACATION_TOGGLE,
    CONF_GUEST_TOGGLE,
    "climate_entity",
    CONF_SECOND_CLIMATE_ENTITY,
)


def signal_is_control_entity(entity_id: str | None, zones: Iterable[Mapping[str, Any]]) -> bool:
    """True when ``entity_id`` is one of the control entities (``CONTROL_ENTITY_KEYS``) of any of ``zones`` (each a
    zone's config); False for no signal."""
    if not isinstance(entity_id, str) or not entity_id.strip():
        return False
    wanted = entity_id.strip().lower()
    for zone in zones:
        for key in CONTROL_ENTITY_KEYS:
            value = zone.get(key)
            if isinstance(value, str) and value.strip().lower() == wanted:
                return True
    return False


def signal_reading(state: str | None) -> bool | None:
    """``True`` (on), ``False`` (off) or ``None`` (missing, unavailable, unknown or anything else)."""
    if state == "on":
        return True
    if state == "off":
        return False
    return None


def alert_margin_f(unit: str) -> float:
    """The "ceiling plus" margin as a degF delta: 3 F, or 1.5 C in a Celsius zone."""
    return ALERT_MARGIN_C_F if unit == "celsius" else ALERT_MARGIN_F


def extreme_f(unit: str) -> float:
    """The extreme-heat threshold in degF: 85 F, or 29.5 C in a Celsius zone."""
    return EXTREME_C_F if unit == "celsius" else EXTREME_F


def extreme_step_f(unit: str) -> float:
    """How much hotter the room must be for another extreme alert, as a degF delta: 5 F, or 3 C in a Celsius zone."""
    return EXTREME_STEP_C_F if unit == "celsius" else EXTREME_STEP_F


def _within(since: datetime | None, seconds: float, now: datetime) -> bool:
    """True when ``since`` is less than ``seconds`` ago. Unset or not comparable (naive vs aware): False."""
    if since is None:
        return False
    try:
        return seconds_since(since, now=now) < seconds
    except TypeError:
        return False


def circulation_next(
    running: bool, gap_f: float | None, *, now: datetime, changed_at: datetime | None, dwell_s: float = CIRC_MIN_DWELL_S
) -> bool:
    """Whether the blower should circulate after this reading (hysteresis plus a minimum dwell).

    ``gap_f`` is the fire room minus the main sensor. Unknown (a sensor briefly missing, or not loaded yet after a
    restart): the blower stays as it is (it stops with the fire anyway). A change waits until ``dwell_s`` after the
    previous one.
    """
    if gap_f is None:
        return running
    want = gap_f > CIRC_STOP_GAP_F if running else gap_f >= CIRC_START_GAP_F
    if want == running:
        return running
    if changed_at is not None:
        try:
            if seconds_since(changed_at, now=now) < dwell_s:
                return running
        except TypeError:  # naive vs aware: do not hold the change
            pass
    return want


@dataclass
class FireplaceSession:
    """One zone's fireplace: whether the lockout is on, the learning tail, the blower and the notices.

    ``active`` is the lockout (the signal on; an unavailable signal keeps the last answer). ``on_since`` is when the
    signal last turned on (the six-hour helper rule counts from it); ``off_at`` is when the fire ended and the
    learning tail started (None once the tail is over). ``blower_on`` is Climate Advisor's own circulation;
    ``blower_declined`` is True once the occupant changed the blower during a fire (Climate Advisor leaves it alone
    until the fire ends). ``blower_off_pending`` is True while Climate Advisor's own circulation has ended but the
    blower-off command could not be sent yet (thermostat not loaded, no usable fan mode, observe-only): it is retried
    on every step until it is sent or the blower reads off.

    ``alert_at`` / ``alert_temp_f`` are the last room notice sent, ``margin_at`` the last "above your range" one and
    ``extreme_at`` / ``extreme_temp_f`` the last extreme alert, all for this fire (``NEW_FIRE_GAP_S``). ``stove_sensor``
    is the fireplace-room sensor found to sit on the stove (Issue #1897), ``room_peak_f`` its highest reading this fire.
    """

    active: bool = False
    on_since: datetime | None = None
    off_at: datetime | None = None
    blower_on: bool = False
    blower_changed_at: datetime | None = None
    blower_declined: bool = False
    alert_level: int = 0
    alert_temp_f: float | None = None
    alert_at: datetime | None = None
    extreme_at: datetime | None = None
    extreme_temp_f: float | None = None
    margin_at: datetime | None = None
    ended_at: datetime | None = None
    stove_sensor: str | None = None
    room_peak_f: float | None = None
    signal_lost_since: datetime | None = None
    signal_lost_notified: bool = False
    signal_lost_said_at: datetime | None = None
    auto_off_sent: bool = False
    blower_off_pending: bool = False

    # ---- the signal ----------------------------------------------------------------------------------------------

    def start(self, now: datetime) -> bool:
        """The signal turned on. True when the lockout was off (a new fire)."""
        if self.active:
            return False
        self.active = True
        self.on_since = now
        self.off_at = None
        self.auto_off_sent = False
        self.blower_declined = False
        self.room_peak_f = None
        if not _within(self.ended_at, NEW_FIRE_GAP_S, now):
            self._forget_alerts()
        return True

    def _forget_alerts(self) -> None:
        """Start the heat notices over (a new fire, or another sensor to read)."""
        self.alert_level = 0
        self.alert_temp_f = None
        self.alert_at = None
        self.margin_at = None
        self.extreme_at = None
        self.extreme_temp_f = None

    def stop(self, now: datetime) -> bool:
        """The signal turned off. True when the lockout was on (the fire ended; the learning tail starts now)."""
        if not self.active:
            return False
        if (
            self.stove_sensor is not None
            and self.on_since is not None
            and self.room_peak_f is not None
            and self.room_peak_f < STOVE_SENSOR_F
            and not _within(self.on_since, STOVE_SENSOR_CLEAR_S, now)
        ):
            self.stove_sensor = None  # a whole fire at room temperatures: the sensor was moved off the stove
        self.active = False
        self.on_since = None
        self.off_at = now
        self.ended_at = now
        self.blower_declined = False
        return True

    def note_signal(self, reading: bool | None, now: datetime) -> str | None:
        """Feed one signal reading. Returns ``"started"``, ``"ended"``, ``"lost"`` (first unavailable reading),
        ``"recovered"`` (readable again, unchanged) or None.

        An unreadable signal keeps the lockout as it was (the user is notified, ``signal_lost_due``).
        """
        if reading is None:
            if self.signal_lost_since is None:
                self.signal_lost_since = now
                return "lost"
            return None
        was_lost = self.signal_lost_since is not None
        self.signal_lost_since = None
        self.signal_lost_notified = False
        if reading:
            if self.start(now):
                return "started"
        elif self.stop(now):
            return "ended"
        return "recovered" if was_lost else None

    def signal_lost_due(self, now: datetime) -> bool:
        """True once the signal has been unreadable ``SIGNAL_LOST_NOTIFY_S`` and that is not announced yet, nor another
        loss within ``SIGNAL_LOST_REPEAT_S``."""
        if self.signal_lost_since is None or self.signal_lost_notified:
            return False
        if _within(self.signal_lost_said_at, SIGNAL_LOST_REPEAT_S, now):
            return False
        try:
            return seconds_since(self.signal_lost_since, now=now) >= SIGNAL_LOST_NOTIFY_S
        except TypeError:
            return False

    def auto_off_due(self, domain: str | None, now: datetime) -> bool:
        """A manual helper (input_boolean) left on ``MANUAL_AUTO_OFF_S`` is due to be turned off (once per fire)."""
        if domain != "input_boolean" or not self.active or self.on_since is None or self.auto_off_sent:
            return False
        try:
            return seconds_since(self.on_since, now=now) >= MANUAL_AUTO_OFF_S
        except TypeError:
            return False

    # ---- the learning mask ---------------------------------------------------------------------------------------

    def masks_learning(
        self, now: datetime, *, room_f: float | None, main_f: float | None, has_room_sensor: bool
    ) -> bool:
        """True while the fire is on, or its tail runs. Ends the tail (``off_at = None``) once it is over.

        The same tail leaves the fireplace room out of room steering and blower balancing (Issue #1920)."""
        if self.active:
            return True
        if self.off_at is None:
            return False
        try:
            elapsed = seconds_since(self.off_at, now=now)
        except TypeError:
            return True
        if has_room_sensor and room_f is not None:
            converged = main_f is not None and room_f - main_f <= TAIL_CONVERGED_F
            over = converged or elapsed >= TAIL_MAX_S
        else:
            # no room sensor, or it reads nothing now: the fixed tail (Issue #1920; before, an unreadable room sensor
            # kept the tail to TAIL_MAX_S)
            over = elapsed >= TAIL_FIXED_S
        if over:
            self.off_at = None
            return False
        return True

    # ---- heat notices --------------------------------------------------------------------------------------------

    def note_room_sensor(self, entity: str | None, room_f: float | None) -> bool:
        """Feed the fireplace-room sensor. True the first time its reading shows it is on the stove (Issue #1897).

        ``stove_sensor`` then names it, across fires and restarts, until another sensor is chosen or a whole fire stays
        at room temperatures. The heat notices start over, because they now read another sensor.
        """
        if self.stove_sensor is not None and self.stove_sensor != entity:
            self.stove_sensor = None
            self.room_peak_f = None
            self._forget_alerts()
        if not self.active or entity is None or room_f is None:
            return False
        self.room_peak_f = room_f if self.room_peak_f is None else max(self.room_peak_f, room_f)
        if self.stove_sensor is not None or room_f < STOVE_SENSOR_F:
            return False
        self.stove_sensor = entity
        self._forget_alerts()
        return True

    def step_alerts(self, temp_f: float | None, ceiling_f: float | None, *, unit: str, now: datetime) -> list[str]:
        """The notices due for this reading, in order (``ALERT_*``). Updates the notice state.

        Only while the fire is on. The sequence: the ceiling, the ceiling plus the margin, then "still rising" while the
        reading is ``RISE_STEP_F`` above the last notice's. A reading ``ALERT_RESET_F`` below the ceiling starts the
        sequence over, but every kind keeps ``RISE_NOTIFY_INTERVAL_S`` between two of its notices, so a room that
        hovers around the ceiling is not announced at every crossing (Issue #1897). From ``EXTREME`` on only the
        extreme alert speaks: once, then again when it is ``extreme_step_f`` hotter, at least ``EXTREME_REPEAT_S``
        later.
        """
        if not self.active or temp_f is None:
            return []
        if temp_f >= extreme_f(unit):
            return self._step_extreme(temp_f, unit, now)
        if ceiling_f is None:
            return []
        if temp_f < ceiling_f - ALERT_RESET_F:
            self.alert_level = 0
        elif self.alert_level < 2 and temp_f >= ceiling_f + alert_margin_f(unit):
            self.alert_level = 2  # a jump straight past the margin is one notice, not two
            if not _within(self.margin_at, RISE_NOTIFY_INTERVAL_S, now):
                self.margin_at = now
                return self._said(ALERT_MARGIN, temp_f, now)
        elif self.alert_level == 0 and temp_f >= ceiling_f:
            self.alert_level = 1
            if not _within(self.alert_at, RISE_NOTIFY_INTERVAL_S, now):
                return self._said(ALERT_CEILING, temp_f, now)
        elif self.alert_level == 2 and self._rising_due(temp_f, now):
            return self._said(ALERT_RISING, temp_f, now)
        return []

    def _said(self, kind: str, temp_f: float, now: datetime) -> list[str]:
        self.alert_temp_f = temp_f
        self.alert_at = now
        return [kind]

    def _rising_due(self, temp_f: float, now: datetime) -> bool:
        if self.alert_temp_f is None or self.alert_at is None:
            return False
        try:
            waited = seconds_since(self.alert_at, now=now) >= RISE_NOTIFY_INTERVAL_S
        except TypeError:
            return False
        return waited and temp_f >= self.alert_temp_f + RISE_STEP_F

    def _step_extreme(self, temp_f: float, unit: str, now: datetime) -> list[str]:
        if self.extreme_at is not None:
            last = self.extreme_temp_f if self.extreme_temp_f is not None else extreme_f(unit)
            if temp_f < last + extreme_step_f(unit) or _within(self.extreme_at, EXTREME_REPEAT_S, now):
                return []
        self.extreme_at = now
        self.extreme_temp_f = temp_f
        # it says more than the ceiling and margin notices: they are not sent on the way down
        self.alert_level = 2
        return self._said(ALERT_EXTREME, temp_f, now)

    # ---- the blower ----------------------------------------------------------------------------------------------

    def set_blower(self, on: bool, now: datetime) -> bool:
        """Record Climate Advisor's own circulation. True when it changed."""
        if on:
            self.blower_off_pending = False
        if on == self.blower_on:
            return False
        self.blower_on = on
        self.blower_changed_at = now
        return True

    # ---- storage -------------------------------------------------------------------------------------------------

    def to_state(self) -> dict[str, Any]:
        """The stored form (an additive key of the zone's state file)."""
        return {
            "active": self.active,
            "on_since": _iso(self.on_since),
            "off_at": _iso(self.off_at),
            "blower_on": self.blower_on,
            "blower_changed_at": _iso(self.blower_changed_at),
            "blower_declined": self.blower_declined,
            "alert_level": self.alert_level,
            "alert_temp_f": self.alert_temp_f,
            "alert_at": _iso(self.alert_at),
            "extreme_at": _iso(self.extreme_at),
            "extreme_temp_f": self.extreme_temp_f,
            "margin_at": _iso(self.margin_at),
            "ended_at": _iso(self.ended_at),
            "stove_sensor": self.stove_sensor,
            "room_peak_f": self.room_peak_f,
            "signal_lost_since": _iso(self.signal_lost_since),
            "signal_lost_notified": self.signal_lost_notified,
            "signal_lost_said_at": _iso(self.signal_lost_said_at),
            "auto_off_sent": self.auto_off_sent,
            "blower_off_pending": self.blower_off_pending,
        }

    @classmethod
    def from_state(cls, raw: Any) -> FireplaceSession:
        """Restore from the stored form; anything missing or malformed reads as "no fire"."""
        if not isinstance(raw, Mapping):
            return cls()
        level = raw.get("alert_level")
        stove = raw.get("stove_sensor")
        return cls(
            active=raw.get("active") is True,
            on_since=_parse(raw.get("on_since")),
            off_at=_parse(raw.get("off_at")),
            blower_on=raw.get("blower_on") is True,
            blower_changed_at=_parse(raw.get("blower_changed_at")),
            blower_declined=raw.get("blower_declined") is True,
            alert_level=level if isinstance(level, int) and not isinstance(level, bool) and 0 <= level <= 2 else 0,
            alert_temp_f=_float(raw.get("alert_temp_f")),
            alert_at=_parse(raw.get("alert_at")),
            extreme_at=_parse(raw.get("extreme_at")),
            extreme_temp_f=_float(raw.get("extreme_temp_f")),
            margin_at=_parse(raw.get("margin_at")),
            ended_at=_parse(raw.get("ended_at")),
            stove_sensor=stove if isinstance(stove, str) and stove else None,
            room_peak_f=_float(raw.get("room_peak_f")),
            signal_lost_since=_parse(raw.get("signal_lost_since")),
            signal_lost_notified=raw.get("signal_lost_notified") is True,
            signal_lost_said_at=_parse(raw.get("signal_lost_said_at")),
            auto_off_sent=raw.get("auto_off_sent") is True,
            blower_off_pending=raw.get("blower_off_pending") is True,
        )
