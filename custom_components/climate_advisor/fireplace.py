"""A fireplace or wood stove on the zone, driven by the user's "fireplace on" signal (Issue #1545).

Occupant view: while the fire burns, Climate Advisor holds heating at the Away range when the zone's heat-hold option is
on (Issue #1892, off by default; off, heating follows the comfort range), runs no cooling and no whole-house fan,
spreads the fire room's heat with the furnace blower when a fireplace-room sensor is set, keeps the fire out of every
thermal model's learning, and says when a room gets too warm. Climate Advisor never
turns a fireplace on and never regulates it; it only turns a switch or helper off when everyone leaves (on by default)
or when a manual helper has been left on for six hours.

This module is pure (no Home Assistant import, no clock, no logging). The coordinator owns one
:class:`FireplaceSession` per zone (persisted under ``STATE_KEY`` in the zone's state file, additive), feeds it the
signal and the readings, and acts on the answers. Spec: ``docs/08-COMPUTATION-REFERENCE.md`` "Fireplace".

Thresholds (chosen in simulation, ``tools/sim_harness/fire_night.py``; all internal degrees F):

* Blower circulation starts when the fire room is ``CIRC_START_GAP_F`` above the main sensor and stops when the gap is
  back to ``CIRC_STOP_GAP_F``, with ``CIRC_MIN_DWELL_S`` between two changes (no short cycling of the blower).
* The learning mask lasts while the signal is on, then for a tail: until the fire room is back within
  ``TAIL_CONVERGED_F`` of the main sensor (at most ``TAIL_MAX_S``), or ``TAIL_FIXED_S`` without a room reading. The
  fireplace room is left out of room steering and blower balancing for the same time (Issue #1920).
* Heat notices: at the comfort ceiling, at the ceiling plus ``ALERT_MARGIN`` (3 F, 1.5 C), then at most every
  ``RISE_NOTIFY_INTERVAL_S`` while it still rises; an extreme alert at ``EXTREME`` (85 F, 29.5 C), repeated every
  ``EXTREME_REPEAT_S`` until the room falls.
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
FALL_F = 1.0  # "the room falls": this far below the highest reading of the alert run
#: Below the ceiling by this much, the notice sequence starts over (a later climb is news again).
ALERT_RESET_F = 1.0

#: The signal unavailable or missing this long is announced (a restart's short blip is not).
SIGNAL_LOST_NOTIFY_S = 300

ALERT_CEILING = "ceiling"
ALERT_MARGIN = "margin"
ALERT_RISING = "rising"
ALERT_EXTREME = "extreme"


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
    extreme_peak_f: float | None = None
    signal_lost_since: datetime | None = None
    signal_lost_notified: bool = False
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
        self.alert_level = 0
        self.alert_temp_f = None
        self.alert_at = None
        self.extreme_at = None
        self.extreme_peak_f = None
        return True

    def stop(self, now: datetime) -> bool:
        """The signal turned off. True when the lockout was on (the fire ended; the learning tail starts now)."""
        if not self.active:
            return False
        self.active = False
        self.on_since = None
        self.off_at = now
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
        """True once the signal has been unreadable ``SIGNAL_LOST_NOTIFY_S`` and that is not announced yet."""
        if self.signal_lost_since is None or self.signal_lost_notified:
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

    def step_alerts(self, temp_f: float | None, ceiling_f: float | None, *, unit: str, now: datetime) -> list[str]:
        """The notices due for this reading, in order (``ALERT_*``). Updates the notice state.

        Only while the fire is on. The sequence: the ceiling, the ceiling plus the margin, then "still rising" at most
        every ``RISE_NOTIFY_INTERVAL_S`` while the reading is ``RISE_STEP_F`` above the last notice's. The extreme
        alert runs on its own: first at ``EXTREME``, then every ``EXTREME_REPEAT_S`` until the reading has fallen
        ``FALL_F`` below the run's highest reading. A reading ``ALERT_RESET_F`` below the ceiling starts over.
        """
        if not self.active or temp_f is None:
            return []
        out: list[str] = []
        if ceiling_f is not None:
            margin = alert_margin_f(unit)
            if temp_f < ceiling_f - ALERT_RESET_F:
                self.alert_level = 0
                self.alert_temp_f = None
                self.alert_at = None
            elif self.alert_level < 2 and temp_f >= ceiling_f + margin:
                self._alerted(2, temp_f, now)  # a jump straight past the margin is one notice, not two
                out.append(ALERT_MARGIN)
            elif self.alert_level == 0 and temp_f >= ceiling_f:
                self._alerted(1, temp_f, now)
                out.append(ALERT_CEILING)
            elif self.alert_level == 2 and self._rising_due(temp_f, now):
                self._alerted(2, temp_f, now)
                out.append(ALERT_RISING)
        out.extend(self._step_extreme(temp_f, unit, now))
        return out

    def _alerted(self, level: int, temp_f: float, now: datetime) -> None:
        self.alert_level = level
        self.alert_temp_f = temp_f
        self.alert_at = now

    def _rising_due(self, temp_f: float, now: datetime) -> bool:
        if self.alert_temp_f is None or self.alert_at is None:
            return False
        try:
            waited = seconds_since(self.alert_at, now=now) >= RISE_NOTIFY_INTERVAL_S
        except TypeError:
            return False
        return waited and temp_f >= self.alert_temp_f + RISE_STEP_F

    def _step_extreme(self, temp_f: float, unit: str, now: datetime) -> list[str]:
        limit = extreme_f(unit)
        if self.extreme_at is None:
            if temp_f >= limit:
                self.extreme_at = now
                self.extreme_peak_f = temp_f
                return [ALERT_EXTREME]
            return []
        peak = max(self.extreme_peak_f if self.extreme_peak_f is not None else temp_f, temp_f)
        self.extreme_peak_f = peak
        if temp_f <= peak - FALL_F or temp_f < limit - ALERT_RESET_F:
            # the room is falling: the run ends (a later climb past the limit starts a new one)
            self.extreme_at = None
            self.extreme_peak_f = None
            return []
        try:
            due = seconds_since(self.extreme_at, now=now) >= EXTREME_REPEAT_S
        except TypeError:
            due = False
        if due and temp_f >= limit:
            self.extreme_at = now
            return [ALERT_EXTREME]
        return []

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
            "extreme_peak_f": self.extreme_peak_f,
            "signal_lost_since": _iso(self.signal_lost_since),
            "signal_lost_notified": self.signal_lost_notified,
            "auto_off_sent": self.auto_off_sent,
            "blower_off_pending": self.blower_off_pending,
        }

    @classmethod
    def from_state(cls, raw: Any) -> FireplaceSession:
        """Restore from the stored form; anything missing or malformed reads as "no fire"."""
        if not isinstance(raw, Mapping):
            return cls()
        level = raw.get("alert_level")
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
            extreme_peak_f=_float(raw.get("extreme_peak_f")),
            signal_lost_since=_parse(raw.get("signal_lost_since")),
            signal_lost_notified=raw.get("signal_lost_notified") is True,
            auto_off_sent=raw.get("auto_off_sent") is True,
            blower_off_pending=raw.get("blower_off_pending") is True,
        )
