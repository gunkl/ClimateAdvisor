"""Whole-house fan safety in the running zone (Issue #1144): the fan never runs in a sealed house or beside the AC.

This part reads the ground truth (the fan's physical state, the doors and windows, the thermostat, and when a person
turned either of them on) and asks the engine for a check whenever one of them changes, and every 15 seconds while the
fan runs. The rules are in ``whf_safety_decision``; the engine enforces them and sends the commands
(``AutomationEngine.request_whf_safety_check``).
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import (
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    CONF_FAN_STATE_ENTITY,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_WHOLE_HOUSE,
)
from .hvac_action import is_hvac_compressor_active
from .whf_safety_decision import (
    WHF_ACTIVE_HVAC_MODES,
    WHF_OWN_COMMAND_ECHO_S,
    WHF_SENSOR_UNKNOWN_GRACE_S,
    SensorReading,
    WhfSafetySnapshot,
    sensor_reading,
)
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


def check_after_event(after: Callable[[Any, Any], None]) -> Callable[[Any], Any]:
    """Run ``after(self, event)`` once the decorated state-change listener has finished (Issue #1144).

    The WHF safety rules are about the fan's physical state, so the check must run whatever the listener
    decided (it has many early returns for attribution/echo reasons) and AFTER it has recorded any override
    (avoiding the #1130 refresh race). A decorator rather than a wrapper method so a test that binds the
    listener onto a stub with ``types.MethodType`` still runs it as one function.
    """

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def wrapped(self: Any, event: Any, **kwargs: Any) -> Any:  # kwargs: the #1603 re-check flag
            try:
                return await fn(self, event, **kwargs)
            finally:
                try:
                    after(self, event)
                except Exception:  # a safety hook must never break the listener it follows
                    _LOGGER.debug("WHF safety post-listener hook failed", exc_info=True)

        return wrapped

    return decorate


def check_after_call(trigger: str) -> Callable[[Any], Any]:
    """Like ``check_after_event`` for a part's method with no event argument (the RF burst flush)."""

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(self, *args, **kwargs)
            finally:
                self.host.whf_safety.request_check(trigger)

        return wrapped

    return decorate


def after_thermostat_event(coordinator: Any, event: Any) -> None:
    """``check_after_event`` hook of the coordinator's thermostat listener."""
    safety = getattr(coordinator, "whf_safety", None)  # None on a stand-in that a test builds
    if safety is not None:
        safety.after_thermostat(event)


def after_sensor_event(coordinator: Any, event: Any) -> None:
    """``check_after_event`` hook of the coordinator's door/window listener."""
    safety = getattr(coordinator, "whf_safety", None)
    if safety is not None:
        safety.after_sensor(event)


class WhfSafetyHost(ZoneHost):
    """What only this part asks of its zone."""

    def guard_climate_state(self) -> Any:
        """The thermostat's state for a rule that protects the house: with two of them, the one most active."""
        return self._c._guard_climate_state()

    @property
    def door_window_sensors(self) -> list[str]:
        """The monitored door and window sensors, groups resolved."""
        return getattr(self._c, "_resolved_sensors", []) or []

    def state_is_open(self, state: Any) -> bool:
        """Whether a door or window sensor's state means open (its polarity counted in)."""
        return self._c._state_is_open(state)


class WhfSafetyLive(ZonePart):
    """One zone's view of what the whole-house fan's safety rules need. Event loop only."""

    host: WhfSafetyHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = WhfSafetyHost(coordinator)
        self._unsub: list[Callable[[], None]] = []
        # Issue #1144: one-shot armed when a door/window sensor goes unavailable, so the WHF safety
        # check re-runs once it has been unknown for the 60 s benefit of the doubt (cancelled on shutdown).
        self._unreadable_sensor_cancel: Callable[[], None] | None = None
        self._started_at: datetime | None = None
        # Issue #1389: set up during Home Assistant's own start (not a reload) -- an unreadable door/window
        # sensor's 60 s grace waits for HA to finish starting (_sensors_readable_at), since a group helper
        # or a slow integration reads unavailable until then.
        self._ha_starting: bool = False
        self._sensors_readable_at: datetime | None = None
        # Issue #1288: when the fan (physically on) and the compressor (heating/cooling) were first seen on together.
        self._overlap_since: datetime | None = None
        # Issue #1178: when the whole-house-fan entity last woke from unavailable/unknown (a reconnect, not a press).
        self._reconnected_at: datetime | None = None

    # ---- life cycle ----

    def start_ticking(self) -> None:
        """Arm the 15-second check, once per load.

        Called by the coordinator early in its setup, not with the other parts' ``async_start``: that one waits for
        other features first, and the age of a sensor counts from this moment (``_started_at``). Whether Home Assistant
        is still starting must be read here too: it could finish during those waits.
        """
        # Issue #1144: cheap always-on WHF safety tick (rule 1 within 30 s). Returns immediately unless the
        # whole-house fan is physically on, so it costs two state reads per 15 s on every other install.
        self._started_at = dt_util.utcnow()
        self._unsub.append(
            async_track_time_interval(
                self.host.hass,
                self.host.scoped_sync(self._on_tick),
                timedelta(seconds=15),
            )
        )
        # Issue #1389: on HA's own start the door/window sensors are not readable yet (unavailable until their
        # integration loads); the unreadable-sensor grace starts once HA has started. A reload (HA running) is
        # unchanged: the sensors are already loaded, so their own ages are the truth.
        if getattr(self.host.hass, "is_running", True) is False:
            self._ha_starting = True
            self._unsub.append(async_at_started(self.host.hass, self.host.scoped_sync(self._on_ha_started)))

    def stop(self) -> None:
        if self._unreadable_sensor_cancel is not None:  # Issue #1144
            self._unreadable_sensor_cancel()
            self._unreadable_sensor_cancel = None
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    @property
    def started_at(self) -> datetime | None:
        """When the 15-second check was armed: the age of a sensor that does not exist counts from here."""
        return self._started_at

    def note_reconnected(self, at: datetime) -> None:
        """The fan's entity came back from unavailable reading on (``fan``'s listener): nobody pressed anything."""
        self._reconnected_at = at

    def check_after_thermostat(self, event: Event) -> None:
        """The check once ``sources`` has handled a change of the thermostat not in use, as ``check_after_event`` runs
        it after the coordinator's own listeners. Never raises."""
        try:
            self.after_thermostat(event)
        except Exception:  # noqa: BLE001 - a safety hook must never break the listener it follows
            _LOGGER.debug("WHF safety post-listener hook failed", exc_info=True)

    def after_thermostat(self, event: Any) -> None:
        """A thermostat reported a change: check when its mode or its action changed."""
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is not None and new is not None and old.state != new.state:
            self.request_check("thermostat_mode")
        elif (
            old is not None
            and new is not None
            and old.attributes.get("hvac_action") != new.attributes.get("hvac_action")
        ):
            # Issue #1288: the rule-2 state backstop is about the compressor really running, which is an attribute.
            self.request_check("thermostat_action")

    def after_sensor(self, event: Any) -> None:
        """A monitored door or window reported a change."""
        new = event.data.get("new_state")
        if new is not None and new.state in ("unavailable", "unknown"):
            self.arm_unreadable_sensor_check()
        self.request_check("sensor_changed")

    @callback
    def _on_tick(self, now: datetime) -> None:
        """15 s WHF safety tick (Issue #1144): ask the enforcer only while the fan is physically on."""
        self._tick()

    def _tick(self) -> None:
        """The tick's logic, undecorated so unit tests can run it (``@callback`` is a MagicMock in the stub layer)."""
        if self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return
        if self.host.fan.physical_state() is not True:
            return
        self.request_check("tick")

    def request_check(self, trigger: str) -> None:
        """Queue a WHF safety check on the engine (Issue #1144). Sync, never raises into a listener."""
        engine = getattr(self.host, "engine", None)
        if engine is None:
            return
        try:
            self._overlap_for_s()  # Issue #1288: every trigger moves the overlap clock, checked or not
        except Exception:
            _LOGGER.debug("WHF rule-2 overlap tracking failed", exc_info=True)
        try:
            self.host.decide_sync(engine.request_whf_safety_check, trigger)
        except Exception:
            _LOGGER.warning("WHF safety check request failed: trigger=%s", trigger, exc_info=True)

    def _overlap_for_s(self) -> float | None:
        """Seconds the fan has read physically on beside a heating/cooling thermostat, continuously (Issue #1288).

        Ground truth only: the fan's physical reading (a command-only fan never overlaps here) and the thermostat's
        live mode plus ``hvac_action``. The clock starts at the first observation of both together -- every WHF
        trigger (fan and thermostat state changes, including an ``hvac_action``-only change, and the 15 s tick)
        passes through here -- and resets the moment either reads off. Feeds the rule-2 state backstop.
        """
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        state = self.host.guard_climate_state()
        both = (
            fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH)
            and state is not None
            and state.state in WHF_ACTIVE_HVAC_MODES
            and is_hvac_compressor_active(state.attributes.get("hvac_action"))
            and self.host.fan.physical_state() is True
        )
        if not both:
            self._overlap_since = None
            return None
        now = dt_util.utcnow()
        since = self._overlap_since
        if not isinstance(since, datetime):
            since = self._overlap_since = now
        return max(0.0, (now - since).total_seconds())

    def sensor_readings(self) -> tuple[tuple[SensorReading, ...], list[str]]:
        """The one reading of the door/window sensors for every "is the house sealed" judge (Issue #1177).

        Feeds the WHF safety enforcer's snapshot, Climate Advisor's own fan-start gate, the ceiling guard's
        "the fan cannot run" test and the P9 promise reading, so they cannot disagree. A sensor that is
        unavailable/unknown carries ``unknown_for_s`` (``house_is_sealed`` counts it open for 60 s, closed
        after); a MISSING entity is aged from ``_started_at`` the same way (an unknown start counts as
        past the grace). Returns the readings and the ids of sensors that have been unreadable past the grace.
        """
        now = dt_util.utcnow()
        started = self._started_at
        since_start = max(0.0, (now - started).total_seconds()) if isinstance(started, datetime) else None
        readable_for = self.sensors_readable_for_s(now)
        readings: list[SensorReading] = []
        stale: list[str] = []
        for sensor_id in self.host.door_window_sensors:
            state = self.host.hass.states.get(sensor_id)
            changed = getattr(state, "last_changed", None)
            age = max(0.0, (now - changed).total_seconds()) if isinstance(changed, datetime) else None
            reading = sensor_reading(
                state=state.state if state is not None else None,
                is_open=self.host.state_is_open(state),
                age_s=age,
                since_start_s=since_start,
                readable_for_s=readable_for,
            )
            readings.append(reading)
            if reading.unknown_for_s is not None and reading.unknown_for_s > WHF_SENSOR_UNKNOWN_GRACE_S:
                stale.append(sensor_id)
        return tuple(readings), stale

    def sensors_readable_for_s(self, now: datetime) -> float | None:
        """Seconds the door/window sensors have been readable, for the unreadable-sensor grace (Issue #1389).

        0.0 while Home Assistant is still starting (a sensor reading unavailable then is still loading, not
        dead), the seconds since HA started once it has, and None when this integration was set up with HA
        already running (a reload: no clamp, the sensors' own ages decide as before).
        """
        if self._ha_starting:
            return 0.0
        readable_at = self._sensors_readable_at
        if isinstance(readable_at, datetime):
            return max(0.0, (now - readable_at).total_seconds())
        return None

    @callback
    def _on_ha_started(self, _hass: Any = None) -> None:
        """Home Assistant finished starting: the unreadable-sensor grace starts now (Issue #1389).

        A sensor still unreadable gets its 60 s from here, and the safety check re-runs when it ends so a
        genuinely dead sensor on a sealed house is still acted on (seconds later than before, not never).
        """
        self._ha_starting = False
        self._sensors_readable_at = dt_util.utcnow()
        readings, _stale = self.sensor_readings()
        if any(r.unknown_for_s is not None for r in readings):
            _LOGGER.info(
                "WHF safety: Home Assistant started with a door/window sensor still unreadable — its 60 s grace"
                " starts now (Issue #1389)"
            )
            self.arm_unreadable_sensor_check()

    def snapshot(self) -> WhfSafetySnapshot:
        """Ground truth for the WHF safety enforcer (Issue #1144): fan state and age, sensor readings.

        A sensor that is unavailable/unknown/missing carries ``unknown_for_s`` (the enforcer counts it open
        for 60 s, closed after). Ages come from HA's own ``last_changed``, so they survive anything this
        integration does to its internal flags.
        """
        now = dt_util.utcnow()

        def _age(state: Any) -> float | None:
            changed = getattr(state, "last_changed", None)
            if isinstance(changed, datetime):
                return max(0.0, (now - changed).total_seconds())
            return None

        readings, stale = self.sensor_readings()

        fan_state_id = self.host.config.get(CONF_FAN_STATE_ENTITY) or self.host.config.get(CONF_FAN_ENTITY)
        fan_state = self.host.hass.states.get(fan_state_id) if fan_state_id else None
        if fan_state is None or fan_state.state in ("unavailable", "unknown"):
            fan_state = self.host.hass.states.get(self.host.config.get(CONF_FAN_ENTITY) or "") or fan_state
        fan_on = self.host.fan.physical_state()
        fan_on_for_s = _age(fan_state) if fan_state is not None else None
        return WhfSafetySnapshot(
            fan_on=fan_on,
            fan_on_for_s=fan_on_for_s,
            sensors=readings,
            stale_names=tuple(stale),
            occupant_fan_on_at=self._occupant_fan_on_at(fan_on, fan_on_for_s),
            occupant_hvac_on_at=self._occupant_hvac_on_at(),
            overlap_for_s=self._overlap_for_s(),
        )

    def _occupant_fan_on_at(self, fan_on: bool | None, fan_on_for_s: float | None) -> datetime | None:
        """When the occupant turned the whole-house fan on, from its physical on-time (Issue #1144).

        Event-based fan-override detection can be skipped -- startup coalescing (Issue #491, seed 7000031: 5
        minutes of AC beside the fan) or another fan override already active (Issue #1168: a blower override
        under ``both`` makes the fan listener ignore the WHF turning on) -- and then no WHF-press stamp exists, so
        the enforcer's newest-action-wins rule 2 could not see the fan-on as newer than the AC. This ground-truth
        stamp is the state-based backstop for every such case; the engine prefers its own press stamp when it has
        one. Climate Advisor's own fan activity never counts (owner decision 7): a CA-owned fan
        (``_fan_active`` / nat-vent) or an on-transition within ``WHF_OWN_COMMAND_ECHO_S`` of CA's last real
        fan command is not an occupant action. A fan that was already on when Home Assistant started has no
        transition to date, so it yields no stamp.
        """
        ae: AutomationEngine | None = self.host.engine  # None on a partially built coordinator (tests)
        if ae is None:
            return None
        if fan_on is not True or fan_on_for_s is None or ae._fan_active or ae._natural_vent_active:
            return None
        on_at = dt_util.now() - timedelta(seconds=fan_on_for_s)
        if not self._after_startup(on_at):
            return None
        own = ae._fan_toggle_command_time
        if isinstance(own, datetime) and abs((on_at - own).total_seconds()) <= WHF_OWN_COMMAND_ECHO_S:
            return None
        # Issue #1178: an entity that woke from unavailable/unknown already on was reconnected, not pressed.
        reconnected = self._reconnected_at
        if isinstance(reconnected, datetime) and abs((on_at - reconnected).total_seconds()) <= WHF_OWN_COMMAND_ECHO_S:
            return None
        return on_at

    def _occupant_hvac_on_at(self) -> datetime | None:
        """When the occupant turned HVAC on (heat/cool/heat_cool/auto), from the thermostat's mode age (Issue #1144).

        The mirror of ``_occupant_fan_on_at``: thermostat override detection is suppressed
        during startup coalescing (Issue #321), so ``handle_manual_override`` never stamps the occupant's HVAC-on
        and rule 2 would wrongly let an OLDER fan win over it (the enforcer would suppress the occupant's heat).
        Climate Advisor's own mode writes never count: a mode change within ``WHF_OWN_COMMAND_ECHO_S`` of CA's last
        HVAC command is CA's.
        """
        ae = self.host.engine
        if not self.host.settling or ae is None:
            return None
        state = self.host.hass.states.get(self.host.controlled_thermostat())
        changed = getattr(state, "last_changed", None) if state is not None else None
        if state is None or state.state not in WHF_ACTIVE_HVAC_MODES or not isinstance(changed, datetime):
            return None
        if not self._after_startup(changed):
            return None
        for own in (ae._last_commanded_hvac_time, ae._hvac_command_time):
            if isinstance(own, datetime) and abs((changed - own).total_seconds()) <= WHF_OWN_COMMAND_ECHO_S:
                return None
        return changed

    def _after_startup(self, when: datetime) -> bool:
        """True when ``when`` is a real state change after this integration started (not a restored state)."""
        started = self._started_at
        if not isinstance(started, datetime):
            return True
        return when > started

    def arm_unreadable_sensor_check(self) -> None:
        """Re-run the WHF safety check once a just-unavailable sensor passes the 60 s grace (Issue #1144)."""
        if self._unreadable_sensor_cancel is not None:
            self._unreadable_sensor_cancel()

        @callback
        def _fire(_now: Any) -> None:
            self._unreadable_sensor_cancel = None
            self.request_check("sensor_unavailable")

        self._unreadable_sensor_cancel = self.host.call_later(
            WHF_SENSOR_UNKNOWN_GRACE_S + 1.0, self.host.scoped_sync(_fire)
        )
