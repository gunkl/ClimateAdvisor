"""run_production — scenario adapter: feeds existing scenario JSON through the real AutomationEngine.

``run_production_scenario(scenario)`` is the single entry point.  It mirrors
``tools/simulate.py``'s event dispatch but invokes the REAL production engine
methods instead of the standalone simulator state machine.

Returned ``ProductionRunResult`` carries:
  - ``event_log``       — engine ``_emit_event_callback`` decisions
                          ``list[tuple[event_type, payload, datetime|None]]``
  - ``action_log``      — service calls captured by FakeHass
                          ``list[dict]``
  - ``engine_state``    — snapshot of engine flags after all events processed
                          ``dict[str, Any]``
  - ``callback_errors`` — exceptions recorded by FakeScheduler during advance
                          ``list[tuple[datetime, BaseException]]``

Event-type → production-method mapping (mirrors simulate.py process_event):

  temp_update             → _feed_outdoor_temp(): coordinator._apply_outdoor_temp(outdoor_f)
                              in coordinator mode, else engine.update_outdoor_temp(outdoor_f)
                            + inject indoor temp via climate entity attribute
                            + IF indoor changed: run_coro(engine.nat_vent_temperature_check())
                              (if nat-vent active) + run_coro(engine.fan_thermostat_check())
                              (if any CA fan active) + run_coro(engine.comfort_family_temperature_check())
                              (Issue #858, unconditional — the method's own internal gating
                              matches production) — mirrors _async_thermostat_changed's
                              state-listener dispatch (coordinator.py:2837-2862)
                            + run_coro(engine.check_natural_vent_conditions())
  sensor_open             → (use_coordinator=True) states.async_set(entity_id, "on") — fires
                              the real coordinator._async_door_window_changed listener
                              (requires entity_id in config["door_window_sensors"]; owns
                              debounce, pause, and starting the real grace timer)
                            → (use_coordinator=False) run_coro(engine.handle_door_window_open(...))
  sensor_close            → (use_coordinator=True) states.async_set(entity_id, "off") — same
                              real listener, owns resume + all-closed grace-start
                            → (use_coordinator=False) update engine._sensor_check_callback
                              + if no sensors open: run_coro(engine.handle_all_doors_windows_closed())
  sensor_unavailable      → (use_coordinator=True only) states.set_simple(entity_id,
                              "unavailable") — silent, no listener dispatch. Sets up old_state
                              for a SUBSEQUENT plain sensor_open event to correctly compute
                              old_state.state == "unavailable" and exercise the real
                              _async_door_window_changed() reconnect-blip path (Issue #645).
  cancel_override         → (use_coordinator=True only) the two production calls of api.py's
                              ClimateAdvisorCancelOverrideView.post(): decide_sync(ae.cancel_override,
                              reason="user_cancel_override"), then, if it cancelled something,
                              api._schedule_reclassify_after_cancel() (its 10 s re-apply of
                              coordinator._current_classification runs on the virtual clock)
  cancel_fan_override     → (use_coordinator=True only) the same for
                              ClimateAdvisorCancelFanOverrideView.post(),
                              reason="user_cancel_fan_override" (Issue #1243)
  classification          → build DayClassification from event fields
                            + run_coro(engine.apply_classification(classification))
  arrival_window          → coordinator.arrival.async_set(earliest, latest) / async_clear()
  occupancy_away          → engine.set_occupancy_mode("away")
                            + run_coro(engine.handle_occupancy_away())
  occupancy_home          → engine.set_occupancy_mode("home")
                            + run_coro(engine.handle_occupancy_home())
  occupancy_vacation      → engine.set_occupancy_mode("vacation")
                            + run_coro(engine.handle_occupancy_vacation())
  occupancy_change        → dispatches to away/home/vacation by event["mode"]
  occupancy_change_with_override
                          → sets _manual_override_active=True then dispatches
  (all occupancy events)  with a coordinator, the handler runs through
                            coordinator._run_occupancy_handler(mode) (production's entry: the #1409
                            _occupancy_bank_write flag + occupancy_change() context; Issues #1409, #1435)
  bedtime                 → run_coro(engine.handle_bedtime()); with a coordinator, nothing when its own
                            daily sleep_time timer is in the event's minute (the clock already fired it;
                            Issue #1420)
  wakeup                  → run_coro(engine.handle_morning_wakeup()); with a coordinator, nothing when its
                            own daily wake_time timer is in the event's minute (Issue #1420)
  pre_cool                → inject indoor + run_coro(engine.handle_pre_cool(...)); with a coordinator,
                            nothing more when its own pre-cool timer fired in the event's minute (Issue #1420)
  economizer_check        → run_coro(engine.check_window_cooling_opportunity(...))
  thermostat_state_changed
                          → (use_coordinator=True) states.async_set() — fires the real
                            coordinator._async_thermostat_changed listener (full
                            override-detection state machine, no approximation)
                          → (use_coordinator=False) raw state injection only; no
                            override-detection equivalent exists at the engine level
  activate_fan_min_runtime
                          → run_coro(engine.start_min_fan_runtime_cycles()) — real public
                            entry point, activates the fan without a nat-vent session
  reconcile_fan_on_startup
                          → inject indoor/outdoor + run_coro(engine.reconcile_fan_on_startup(
                            thermostat_fan_running=, any_sensor_open=)) — mirrors the
                            coordinator's startup-coalesce call
  fan_backstop_tick      → (use_coordinator=True) real coordinator._compute_fan_status() +
                            coordinator._should_run_untracked_fan_backstop() +, if that
                            gate passes, run_coro(automation_engine.reconcile_fan_on_startup(
                            trigger="backstop_30min")) — the real periodic untracked-fan
                            backstop call site (Issue #627), previously not dispatchable at all
  simulate_restart        → (use_coordinator=True) engine.restore_state(engine.
                            get_serializable_state()) + coordinator._startup_coalesce_active
                            = True — the real continuity boundary an HA restart crosses
                            (Issue #263/#327 clean-slate + fresh coalescing window), not a
                            mirror of what restart does to engine state.  The window ENDS as in
                            production (Issue #1291): a 300 s virtual timer runs the real
                            coordinator._do_startup_coalesce() behind production's own gate
                            (build_coordinator.arm_startup_coalesce_end, shared with the
                            coordinator's initial start, Issue #1297)
  startup_coalesce        → (use_coordinator=True) coordinator._do_startup_coalesce(), unless the
                            start-up/restart timer already ran it (production coalesces once
                            per window, Issue #1297)
  remote_sensor_report    → (use_coordinator=True) states.async_set(entity, value_f) stamped with last_reported and
                            last_updated = the virtual clock, so the real sleep-sensor listener fires and the outer
                            loop's 120-minute freshness rule sees a real report (Issue #1194 e); silence is the
                            absence of this event

No clean production entry points (FINDINGS):
  fan_cycle_on   — _fan_cycle_on() is private; production triggers it via
                   start_min_fan_runtime_cycles() + scheduler timers.  Injecting
                   a virtual `start_min_fan_runtime_cycles()` call at the event
                   time is the closest approximation but does not reproduce the
                   exact on-phase-start semantics of a mid-cycle event.
                   Marked as FINDING: no clean mapping; skip in adapter.
  fan_cycle_off  — same as fan_cycle_on; internal timer callback only.
                   FINDING: no clean mapping; skip in adapter.
  grace_start    — production grace periods start automatically in response to
                   sensor events; there is no external ``start_grace()`` method.
                   FINDING: no clean mapping; skip in adapter (grace state
                   already flows from sensor events).
  grace_end      — same; grace expiry fires via scheduler.  Advance_to() drives it.
                   FINDING: no clean mapping; skip in adapter (timers cover it).
"""

from __future__ import annotations

import contextlib
import dataclasses
import math
import os
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

# Ensure project root on path (support running as a script)
_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from tools.sim_harness._loop import run_coro  # noqa: E402
from tools.sim_harness.build_coordinator import arm_startup_coalesce_end, build_headless_coordinator  # noqa: E402
from tools.sim_harness.build_engine import build_headless_engine  # noqa: E402
from tools.sim_harness.fake_hass import (  # noqa: E402
    FakeHass,
    FakeState,
    configure_thermostat_action,
)
from tools.sim_harness.fake_scheduler import FakeScheduler  # noqa: E402
from tools.sim_harness.ha_stubs import install_ha_stubs  # noqa: E402
from tools.sim_harness.scenario_model import (  # noqa: E402
    ProductionRunResult,
    build_classification_from_event,
    capture_next_action,
    daily_schedule_fires_at,
    merged_scenario_config,
    parse_event_time,
    pin_scenario_emitter_model,
    pin_scenario_thermal_model,
    pin_scenario_v4_model,
    pre_cool_timer_fired_at,
    record_pre_cool_fires,
    resolve_scenario_profiles,
    scenario_start_time,
    snapshot_engine_state,
    sorted_events,
    sync_coordinator_occupancy,
)
from tools.sim_harness.session import drive_scenario  # noqa: E402

# Issue #1127 Increment 5: the Home Assistant stub install is a property of the FakeHass ADAPTER
# (FakeHassSession.__init__), not of importing this module, so a real-HA environment can import
# the runner seam without the stub layer.  The pure helpers moved to scenario_model.py; the old
# private names stay importable from here.
_build_classification_from_event = build_classification_from_event
_snapshot_engine_state = snapshot_engine_state
_parse_event_time = parse_event_time

__all__ = ["FakeHassSession", "ProductionRunResult", "run_production_scenario"]

# Issue #1243: the dashboard's two cancel buttons, each the reason its api.py view passes to cancel_override().
_CANCEL_EVENT_REASONS = {
    "cancel_override": "user_cancel_override",
    "cancel_fan_override": "user_cancel_fan_override",
}


# ---------------------------------------------------------------------------
# Indoor temp injection helpers
# ---------------------------------------------------------------------------


async def _occupancy_handler(engine: Any, coordinator: Any, mode: str) -> None:
    """An occupancy event's handler, through the coordinator's occupancy-change entry when there is one.

    Issue #1409 (test-infrastructure change): production runs every occupancy CHANGE through
    ``ClimateAdvisorCoordinator._run_occupancy_handler`` (the toggle and its delayed away timer), which lets an open
    time-of-use bank take the change's write. Calling the engine handler directly modelled a path production no longer
    takes. Could it hide a failure? No: the engine handler is the same call; the wrapper only sets the flag production
    sets. Engine-only sessions keep the direct call.
    """
    if coordinator is not None and hasattr(coordinator, "_run_occupancy_handler"):
        await coordinator._run_occupancy_handler(mode)
    elif mode == "away":
        await engine.handle_occupancy_away()
    elif mode == "vacation":
        await engine.handle_occupancy_vacation()
    else:
        await engine.handle_occupancy_home()


def _sim_unit(fake_hass: Any) -> str:
    """The unit the harness converts to at this run's Home Assistant boundary (Issue #1970): the scenario's
    ``sim_replay_unit``, ``"fahrenheit"`` (no conversion) unless a Celsius replay (``celsius_replay.py``) set it."""
    return str(getattr(fake_hass, "sim_temp_unit", "fahrenheit"))


def _to_entity_unit(fake_hass: Any, value_f: float, *, step: float | None = None) -> float:
    """A scenario's internal-degrees-F value as the thermostat entity would report it in the run's unit.

    The scenario files state every temperature in degrees F (the integration's own internal unit). In a Celsius run
    the entity attribute the engine reads must be Celsius, as on a real Celsius install; ``step`` rounds to the
    device's step (a setpoint), otherwise to 0.1 (a sensor reading). Fahrenheit runs pass the value through untouched.
    """
    if _sim_unit(fake_hass) != "celsius":
        return value_f
    from custom_components.climate_advisor.temperature import from_fahrenheit  # noqa: PLC0415

    c = from_fahrenheit(float(value_f), "celsius")
    if step:
        return round(c / step) * step
    # A sensor reports to 0.1 C. A whole-F reading is rarely representable, so a Celsius replay can ask for the
    # neighbouring step on either side instead of the nearest (Issue #1976,
    # ``celsius_replay.SENSOR_ROUNDING_OVERRIDES``).
    mode = str(getattr(fake_hass, "sim_sensor_rounding", "nearest"))
    if mode == "up":
        return math.ceil(round(c * 10, 6)) / 10
    if mode == "down":
        return math.floor(round(c * 10, 6)) / 10
    return round(c, 1)


def _from_entity_unit(fake_hass: Any, value: float) -> float:
    """The inverse of ``_to_entity_unit`` for what the harness reads back (a setpoint the engine wrote)."""
    if _sim_unit(fake_hass) != "celsius":
        return value
    from custom_components.climate_advisor.temperature import to_fahrenheit  # noqa: PLC0415

    return to_fahrenheit(float(value), "celsius")


def _inject_indoor_temp(
    fake_hass: FakeHass, climate_entity: str, indoor_f: float | None, *, dispatch: bool = False
) -> None:
    """Update the current_temperature attribute on the climate entity.

    The engine reads indoor temperature via ``_get_indoor_temp_f()`` which
    falls back to ``hass.states.get(climate_entity).attributes["current_temperature"]``
    when no indoor_temp_entity is configured (the default).

    Args:
        dispatch: When True (a coordinator is present — Issue #474), use
            ``states.async_set()`` so the change reaches the coordinator's real
            ``_async_thermostat_changed`` listener. When False (engine-only
            scenarios), use the silent ``states.set()`` — no listeners are
            registered anyway, since no coordinator's ``async_setup()`` ran.
    """
    if indoor_f is None:
        return
    existing = fake_hass.states.get(climate_entity)
    if existing is not None:
        attrs = dict(existing.attributes)
        attrs["current_temperature"] = _to_entity_unit(fake_hass, indoor_f)
        state_str = existing.state
        # Issue #1316: the thermostat's own loop sees the new reading (only an action it derived itself).
        fake_hass.services.rederive_on_reading(climate_entity, state_str, attrs)
    else:
        # No existing entity yet — create with "off" state to match SimState default
        # Issue #968: fan_modes default matches build_engine.py's rationale.
        attrs = {
            "current_temperature": _to_entity_unit(fake_hass, indoor_f),
            "fan_mode": "auto",
            "fan_modes": ["auto", "on"],
        }
        state_str = "off"
    if dispatch:
        fake_hass.states.async_set(climate_entity, state_str, attrs)
    else:
        fake_hass.states.set(climate_entity, FakeState(state=state_str, attributes=attrs))


def _inject_thermostat_mode(
    fake_hass: FakeHass,
    climate_entity: str,
    hvac_mode: str,
    *,
    dispatch: bool = False,
    temperature: float | None = None,
    hvac_action: str | None = None,
    fan_mode_attr: str | None = None,
) -> None:
    """Update the thermostat state string on the climate entity.

    Args:
        dispatch: see ``_inject_indoor_temp``.
        temperature: Issue #483 — optional setpoint to set alongside the mode change,
            for scenarios where the user changes mode AND setpoint in a single
            thermostat interaction (e.g. a Nest/Ecobee "heat at 70" UI action).
            When omitted (the default, all pre-existing scenarios), the entity's
            existing ``temperature`` attribute is left untouched, matching the
            prior behavior exactly.
        hvac_action: Issue #790 — optional ``hvac_action`` attribute to set alongside
            the mode change, for scenarios that need to drive the real
            ``_async_thermostat_changed`` listener's ``old_action``/``new_action``
            transition detection (e.g. a transition into ``"fan"`` that fires
            ``reconcile_fan_on_startup(trigger="thermostat_state_change")``). When
            omitted (the default, all pre-existing scenarios), the entity's existing
            ``hvac_action`` attribute is left untouched, matching the prior behavior
            exactly.
        fan_mode_attr: Issue #1103 — optional ``fan_mode`` attribute, so a scenario can state
            whether the thermostat's running blower is its own schedule (``"auto"``) or a fan
            someone set on (``"on"``). Omitted = attribute left untouched (prior behavior).
    """
    existing = fake_hass.states.get(climate_entity)
    attrs = dict(existing.attributes) if existing is not None else {}
    if temperature is not None:
        attrs["temperature"] = _to_entity_unit(fake_hass, temperature, step=0.5)
    if hvac_action is not None:
        attrs["hvac_action"] = hvac_action
        fake_hass.services.mark_action_scripted(climate_entity)  # Issue #1537: scripted even if equal to the seed
    else:  # Issue #1318: no action injected -- the thermostat answers the occupant's change (a derived action only)
        fake_hass.services.rederive_on_occupant_mode(
            climate_entity, existing.state if existing is not None else None, hvac_mode, attrs
        )
    if fan_mode_attr is not None:
        attrs["fan_mode"] = fan_mode_attr
    if dispatch:
        fake_hass.states.async_set(climate_entity, hvac_mode, attrs)
    else:
        fake_hass.states.set(climate_entity, FakeState(state=hvac_mode, attributes=attrs))


# ---------------------------------------------------------------------------
# Open-sensor tracker
# ---------------------------------------------------------------------------


class _SensorTracker:
    """Track which sensors are currently open; provides the engine callback."""

    def __init__(self) -> None:
        self._open: set[str] = set()

    def open(self, entity_id: str) -> None:
        self._open.add(entity_id)

    def close(self, entity_id: str) -> None:
        self._open.discard(entity_id)

    def any_open(self) -> bool:
        return bool(self._open)

    def all_closed(self) -> bool:
        return not self._open


# ---------------------------------------------------------------------------
# FakeHass adapter: the Session implementation
# ---------------------------------------------------------------------------


class _FakeThermostatView:
    """Read-only ThermostatView over the FakeHass climate entity."""

    def __init__(self, fake_hass: FakeHass, climate_entity: str) -> None:
        self._hass = fake_hass
        self._entity = climate_entity

    def _state(self) -> Any:
        return self._hass.states.get(self._entity)

    def _num(self, value: Any) -> float | None:
        """The entity's number in degrees F (the view is named ``*_f``): a Celsius run converts it back."""
        try:
            return _from_entity_unit(self._hass, float(value))
        except TypeError, ValueError:
            return None

    @property
    def mode(self) -> str | None:
        return getattr(self._state(), "state", None)

    @property
    def setpoint_f(self) -> float | None:
        st = self._state()
        return self._num(st.attributes.get("temperature")) if st is not None else None

    @property
    def action(self) -> str | None:
        st = self._state()
        return st.attributes.get("hvac_action") if st is not None else None

    @property
    def indoor_f(self) -> float | None:
        st = self._state()
        return self._num(st.attributes.get("current_temperature")) if st is not None else None


class FakeHassSession:
    """The FakeHass adapter of the Session protocol (``tools/sim_harness/session.py``).

    Behavior-preserving extraction of the original ``run_production_scenario`` body: the same
    build, the same dispatch table, the same settle, the same final snapshot taken inside the
    patched clock.  ``install_ha_stubs()`` runs here, and nowhere at import time.

    ``probe`` (optional, ``promise_probe.PromiseProbe``) is called after every settled step and,
    when attached, time is advanced in slices of at most five minutes so the probe also sees the
    quiet stretches between events.  Slicing is behavior-neutral (the heap fires callbacks in
    time order either way); ``tests/test_goldens_promises.py`` proves the logs are identical.
    """

    PROBE_SLICE = timedelta(minutes=5)

    def __init__(
        self,
        scenario: dict,
        *,
        use_coordinator: bool = False,
        role: str = "production",
        dry_run: bool = False,
        probe: Any = None,
    ) -> None:
        install_ha_stubs()
        self.scenario = scenario
        self.probe = probe
        self._event_index = 0
        self._closed = False
        self._result: ProductionRunResult | None = None

        # --- Build merged config ---
        merged_config: dict[str, Any] = merged_scenario_config(scenario)
        climate_entity: str = merged_config.get("climate_entity", "climate.test_thermostat")
        self.config = merged_config
        self.climate_entity = climate_entity
        # Issue #1970: the harness converts at the entity boundary only for a Celsius REPLAY of a degrees-F scenario
        # (``sim_replay_unit``, set by ``celsius_replay.celsius_variant``). A scenario whose own ``temp_unit`` is
        # Celsius (every generated household) already states its numbers in entity units: converting those again
        # would feed the engine nonsense.
        self._temp_unit = str(scenario.get("sim_replay_unit", "fahrenheit"))

        # --- Determine start time from first event ---
        events = sorted_events(scenario)
        start_dt = scenario_start_time(events)

        # --- Determine initial thermostat mode (mirrors SimState default: "off") ---
        # Legacy simulator honours config["initial_thermostat_mode"] if present (simulate.py ~line 144).
        initial_thermostat_mode: str = merged_config.get("initial_thermostat_mode", "off")

        # --- Build headless engine (or real coordinator - Issue #474) ---
        coordinator: Any | None = None
        self._pre_cool_patch: Any = None
        if use_coordinator:
            # Issue #1420: note each fire of the coordinator's own pre-cool timer (class-level, so a timer armed
            # during set-up is seen too); stopped by close()
            from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: PLC0415

            self._pre_cool_patch = record_pre_cool_fires(ClimateAdvisorCoordinator)
            self._pre_cool_patch.start()
            # skip_startup_coalesce (scenario field, default False - the honest default,
            # see build_headless_coordinator's docstring): a freshly built coordinator has
            # its real 5-minute post-restart override-detection suppression window active,
            # same as production. A scenario testing steady-state behavior (not startup
            # itself) must opt out via "skip_startup_coalesce": true, or every dispatched
            # event vacuously early-returns before reaching any override-detection guard -
            # this was found and fixed for the #474 proving slice.
            try:
                coordinator, fake_hass, scheduler, event_log = build_headless_coordinator(
                    config=merged_config,
                    climate_entity=climate_entity,
                    climate_state=initial_thermostat_mode,
                    start_time=start_dt,
                    skip_startup_coalesce=bool(scenario.get("skip_startup_coalesce", False)),
                )
            except BaseException:
                self._pre_cool_patch.stop()
                raise
            engine = coordinator.automation_engine
        else:
            # Issue #1443: a bare engine has no coordinator, so the scenario owns the facts the engine reads (its
            # thermal model and hourly forecast; see "Optional ODE inputs" below). Handed over at construction.
            from custom_components.climate_advisor.engine_inputs import StaticEngineInputs  # noqa: PLC0415

            engine, fake_hass, scheduler, event_log = build_headless_engine(
                config=merged_config,
                climate_entity=climate_entity,
                climate_state=initial_thermostat_mode,
                start_time=start_dt,
                role=role,
                dry_run=dry_run,
                inputs=StaticEngineInputs(
                    thermal=scenario["thermal_model"] if isinstance(scenario.get("thermal_model"), dict) else {},
                    hourly_forecast=(
                        scenario["hourly_forecast"] if isinstance(scenario.get("hourly_forecast"), list) else []
                    ),
                ),
            )

        # --- Issue #1048: opt-in thermostat quirk (scenario config "thermostat_quirk") ---
        # "sensi_like": set_temperature ignores the hvac_mode kwarg and is rejected while
        # the thermostat is Off. Absent by default, so all existing scenarios are unchanged.
        _quirk = merged_config.get("thermostat_quirk")
        if _quirk:
            fake_hass.set_entity_quirk(climate_entity, _quirk)

        # --- Issue #1973: the scenario's ``device_profiles`` (tools/sim_harness/device_profiles.py) ---
        # The profile knobs that need no config key (quirks, echo delays, setpoint step / drift / range, a fan that
        # ignores off) are set on the FakeHass here; the config-level ones were folded into merged_config above.
        _profiles = resolve_scenario_profiles(scenario)
        if _profiles:
            _profiles.apply_fakehass(
                fake_hass,
                climate_entity,
                fan_entity=merged_config.get("fan_entity", "fan.whf"),
                temp_unit=merged_config.get("temp_unit", "fahrenheit"),
            )

        # --- Issue #1194 (e): opt-in cloud-thermostat echo delay (scenario config "thermostat_echo_delay_s") ---
        # A set_temperature is reported back this many seconds later and without CA's Context (Nest/Ecobee-style).
        # Absent by default, so all existing scenarios keep the instant, context-carrying echo.
        _echo = merged_config.get("thermostat_echo_delay_s")
        if _echo:
            fake_hass.set_echo_delay(climate_entity, float(_echo))

        # --- Issue #1310: the thermostat derives the hvac_action it reports after CA's commands ---
        # Only for a thermostat that reports one (the default since Issue #1537, seeded from the first moment;
        # config "thermostat_reports_hvac_action": false opts out); the deadband is the
        # real-HA sim thermostat's 1.5 F, converted for a Celsius install.
        # "thermostat_action": "scripted" keeps the scenario's injected hvac_action through CA's mode changes too
        # (a world whose equipment never starts, e.g. the Issue #1194 e cap scenarios).
        # Issue #1537 (owner decision 2026-11-13, "Sims report hvac_action"): reporting is the DEFAULT, like a
        # real thermostat; the value is the thermostat's own loop (FakeHass.seed_hvac_action), never CA's
        # decisions. "thermostat_reports_hvac_action": false models a thermostat with no such attribute.
        # One rule shared with build_headless_multi_zone (Issue #1539).
        configure_thermostat_action(fake_hass, climate_entity, merged_config)

        # --- Sensor tracker - drives engine._sensor_check_callback (engine-only mode) ---
        # Issue #476: when a coordinator is present, its real __init__ already wired
        # engine._sensor_check_callback = coordinator._any_sensor_open (production
        # wiring, reads real fake_hass entity state). Overwriting it here with the
        # _SensorTracker stub - which coordinator-mode sensor_open/sensor_close
        # dispatch never updates (it dispatches via states.async_set() through the
        # real listener instead) - silently breaks any check that depends on "is a
        # sensor still open" via the engine's callback (e.g. _on_grace_expired's
        # re-pause-on-expiry-with-sensor-open decision: found returning re_paused=False
        # even with a sensor genuinely left open, because the callback always reported
        # False). Only wire the tracker for engine-only scenarios.
        tracker = _SensorTracker()
        if coordinator is None:
            engine._sensor_check_callback = tracker.any_open

        # --- Optional ODE inputs (Issue #236 D - scenario schema extension) ---
        # A scenario may supply a learned thermal model and/or an hourly forecast so
        # the production ODE ceiling guard (and the forecast/floor-imminence nat-vent
        # guards) can be exercised. The LEGACY simulator has no ODE and ignores these
        # keys entirely, so adding them to a scenario only affects the production run.
        #   "thermal_model":   dict with keys the engine reads, e.g.
        #                      {"confidence": "high", "k_passive": -0.18,
        #                       "k_active_heat": ..., "k_active_cool": ..., "k_vent": ...,
        #                       "k_solar": ...}
        #   "hourly_forecast": list of {"datetime": ISO8601, "temperature": float}
        # Issue #1443: in coordinator mode they are seeded into the COORDINATOR, the single owner production reads
        # them from (the coordinator passes them in at each engine decision); a bare engine got them at construction.
        if "thermal_model" in scenario and isinstance(scenario["thermal_model"], dict) and coordinator is not None:
            coordinator._thermal_model = scenario["thermal_model"]
            pin_scenario_thermal_model(coordinator, scenario["thermal_model"])
        # Issue #1230 R6b: ``v4_model`` is a compact spec of the zone's FITTED v4 model (see v4_model_from_spec). The
        # primary engine (``config.primary_engine``, harness default v3) reads it for the decisions' rates and path.
        if "v4_model" in scenario and isinstance(scenario["v4_model"], dict) and coordinator is not None:
            pin_scenario_v4_model(coordinator, scenario["v4_model"])
        # Issue #1775: ``emitter_model`` is the same for a zone whose primary is the radiator / underfloor model.
        if "emitter_model" in scenario and isinstance(scenario["emitter_model"], dict) and coordinator is not None:
            pin_scenario_emitter_model(coordinator, scenario["emitter_model"])
        if "hourly_forecast" in scenario and isinstance(scenario["hourly_forecast"], list) and coordinator is not None:
            # Production's coordinator owns the forecast (_refresh_hourly_forecast); the engine holds no copy.
            coordinator._hourly_forecast_temps = scenario["hourly_forecast"]

        # Issue #1310: a passive copy of each day record production finalizes (_async_end_of_day ->
        # learning.record_day), keyed by date, so a scenario can assert the day's runtime split with
        # field_equals on engine_state._finalized_days.<date>.<field>. Calls through unchanged; the learning
        # store itself trims by the real wall-clock date, so it cannot be read back for a past sim date.
        self.finalized_days: dict[str, dict] = {}
        if coordinator is not None and getattr(coordinator, "learning", None) is not None:
            _record_day = coordinator.learning.record_day

            def _observe_record_day(record: Any, _orig: Any = _record_day) -> Any:
                with contextlib.suppress(Exception):
                    self.finalized_days[str(record.date)] = dataclasses.asdict(record)
                return _orig(record)

            coordinator.learning.record_day = _observe_record_day

        fake_hass.sim_temp_unit = self._temp_unit  # Issue #1970: the unit the entity boundary speaks (default F)
        # Issue #1976: which neighbouring 0.1 C a whole-F reading is reported as (a Celsius replay only).
        fake_hass.sim_sensor_rounding = str(scenario.get("sim_sensor_rounding", "nearest"))
        self.coordinator = coordinator
        self.engine = engine
        self.fake_hass = fake_hass
        self.scheduler = scheduler
        self.event_log = event_log
        self._tracker = tracker
        self._thermostat = _FakeThermostatView(fake_hass, climate_entity)

        # --- Everything from here runs under scheduler.installed() (patched clock + timers) ---
        self._stack = contextlib.ExitStack()
        if self._pre_cool_patch is not None:
            self._stack.callback(self._pre_cool_patch.stop)
        try:
            self._stack.enter_context(scheduler.installed())
            if probe is not None:
                probe.attach(self)
        except BaseException:
            self._stack.close()
            raise

    # -- Session protocol -----------------------------------------------------

    def now(self) -> datetime:
        return self.scheduler.now()

    def thermostat(self) -> _FakeThermostatView:
        return self._thermostat

    def advance_to(self, ts: datetime) -> None:
        """Advance the clock to ``ts`` (step 1 of the original loop), firing due timers."""
        if self.probe is None:
            self.scheduler.advance_to(ts)
            return
        # With a probe: the same advance, in slices of at most PROBE_SLICE, probe after each.
        while self.scheduler.now() + self.PROBE_SLICE < ts:
            self.scheduler.advance_to(self.scheduler.now() + self.PROBE_SLICE)
            self.probe.step("tick")
        self.scheduler.advance_to(ts)
        self.probe.step("tick")

    def _note_bare_engine_heating(self) -> None:
        """Issue #1872 (review A2/B#8): a bare engine has no coordinator listener, so hand it the fake thermostat's
        reported hvac_action at the event's time, the way the coordinator's ``_note_equipment_activity`` does live.
        Input plumbing for the heating-run record (recent-heating start guard), not the outcome layer."""
        if self.coordinator is not None:
            return
        state = self.fake_hass.states.get(self.climate_entity)
        action = state.attributes.get("hvac_action") if state is not None else None
        if isinstance(action, str) and action:
            self.engine.note_heating_state(action.lower() == "heating", self.scheduler.now())

    def feed(self, event: dict) -> None:
        """Dispatch one event to its production entry point (step 2), then settle (step 3)."""
        etype = event.get("type", "")
        self._note_bare_engine_heating()
        _dispatch_event(
            event,
            etype,
            self.engine,
            self.fake_hass,
            self.scheduler,
            self._tracker,
            self.climate_entity,
            self.config,
            self.coordinator,
        )

        # 3. Settle (Issue #476 - supersedes the #474 trailing-only fix, which
        # only caught the LAST event). A coordinator-mode dispatch
        # (fake_hass.states.async_set(...) in _dispatch_event) enqueues the
        # real listener (e.g. _async_door_window_changed) as a task via
        # async_create_task - it does NOT run synchronously. Without settling
        # here, that task sits queued until the NEXT event's own
        # advance_to(event_dt) call, which only drains it as an incidental
        # side effect of firing whatever UNRELATED heap entry happens to be
        # due first (found via a real scenario: a periodic 5-min thermal-
        # sampler tick happened to be due mid-way to the next event, so the
        # queued door/window listener ran at ITS fire time, not the actual
        # dispatch time - sensor_opened was logged ~5 minutes late). Worse,
        # if that listener itself schedules a NEW async_call_later() heap
        # entry (e.g. the debounce timer), that entry is pushed AFTER
        # advance_to()'s own heap-loop already exited, so it silently sits
        # unfired for yet another event before it can fire.
        # advance_to(scheduler.now()) re-enters the same heap-fire ->
        # drain-tasks -> recheck-heap loop advance_to() already implements,
        # settling arbitrarily deep chains to a fixed point at the ACTUAL
        # dispatch time, before any more wall-clock time is allowed to pass.
        self.scheduler.advance_to(self.scheduler.now())
        self._note_bare_engine_heating()

        if self.probe is not None:
            if etype == "simulate_restart" and self.coordinator is not None:
                self.probe.notify_restart(self.scheduler.now())
            self.probe.step(f"event[{self._event_index}]:{etype}")
        self._event_index += 1

    def finish(self) -> ProductionRunResult:
        """Capture the final snapshot (inside the patched clock), close, and return the result."""
        if self._result is not None:
            return self._result
        # Issue #895: must stay inside scheduler.installed() - engine._get_indoor_temp_f()
        # now evaluates _in_sleep_window(dt_util.now(), ...) for the sleep-sensor swap, so
        # snapshotting outside the patched clock context hits an unconfigured dt_util.now()
        # (a bare MagicMock) instead of the scenario's virtual clock. This also makes the
        # snapshot semantically correct: "final state" should reflect the scenario's own
        # simulated end time, not real wall-clock time.
        try:
            engine_state = snapshot_engine_state(self.engine)
            if self.finalized_days:  # Issue #1310 (absent when no day was finalized: snapshots unchanged)
                engine_state["_finalized_days"] = dict(self.finalized_days)
            # Issue #1276 (opt-in, owner-approved 2026-11-06): record the real Next Action card text so a
            # scenario can assert on what the occupant is told, which no other surface exposes. Computed once
            # at the end of the run from the last temp_update outdoor value (Tier A runs no weather entity, so
            # production's refresh cycle never computes the card). Absent unless the scenario sets
            # "capture_next_action": true, so every other golden's snapshot is unchanged.
            if self.scenario.get("capture_next_action") and self.coordinator is not None:
                engine_state["_next_action"] = self._capture_next_action()
        finally:
            self.close()
        result = ProductionRunResult(
            event_log=list(self.event_log),
            action_log=self._action_log_in_degrees_f(),
            engine_state=engine_state,
            callback_errors=list(self.scheduler.callback_errors),
        )
        if self.probe is not None:
            result.promise_report = self.probe.report()
        self._result = result
        return result

    def _action_log_in_degrees_f(self) -> list[dict]:
        """The service calls the engine made, with setpoints in the scenario's degrees F (Issue #1970).

        A Fahrenheit run returns the log untouched. In a Celsius run the engine commanded Celsius values (on the
        thermostat's step); the judging layer reads the scenario's own unit, so each setpoint is converted back at
        this one boundary, exactly (no rounding), and the outcome layer is not touched.
        """
        log = list(self.fake_hass.action_log)
        if self._temp_unit != "celsius":
            return log
        converted = []
        for entry in log:
            data = entry.get("data")
            if entry.get("domain") == "climate" and isinstance(data, dict):
                new = dict(data)
                for key in ("temperature", "target_temp_low", "target_temp_high"):
                    if isinstance(new.get(key), int | float):
                        new[key] = _from_entity_unit(self.fake_hass, new[key])
                entry = {**entry, "data": new}
            converted.append(entry)
        return converted

    def _capture_next_action(self) -> dict[str, Any]:
        """Issue #1276: the real ``_compute_next_action`` text for the run's final state.

        Delegates to ``scenario_model.capture_next_action``, shared with the real-HA adapter so the
        opt-in field means the same thing on both tiers.
        """
        return capture_next_action(self.coordinator, self.engine, self.scenario)

    def close(self) -> None:
        """Leave the patched clock/timer context (idempotent)."""
        if not self._closed:
            self._closed = True
            self._stack.close()

    def __enter__(self) -> FakeHassSession:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def run_production_scenario(
    scenario: dict,
    *,
    use_coordinator: bool = False,
    role: str = "production",
    dry_run: bool = False,
    probe: Any = None,
) -> ProductionRunResult:
    """Run a scenario dict through the REAL AutomationEngine and return results.

    Args:
        scenario: Parsed scenario JSON dict (as returned by json.load).
        use_coordinator: When True (Issue #474), build a real
            ``ClimateAdvisorCoordinator`` via ``build_headless_coordinator()``
            instead of a bare engine via ``build_headless_engine()``. Event
            types that need coordinator-listener fidelity
            (``thermostat_state_changed``, indoor-temp ticks inside
            ``temp_update``) dispatch through ``fake_hass.states.async_set()``
            so the real ``_async_thermostat_changed`` listener runs, instead
            of the old hand-approximated mirror. Required for any scenario
            previously tagged ``track: "integration"`` /
            ``simulator_support: false``.
        role: Issue #611 (Block 5, subtask O) - forwarded to
            ``build_headless_engine(role=...)``. Only meaningful with
            ``use_coordinator=False``; ``build_headless_coordinator()`` always
            builds its engine as the production role (a coordinator-driven
            shadow engine is Phase 4/Q's scope, not this offline harness's).
        dry_run: Issue #611 - forwarded to ``build_headless_engine(dry_run=...)``.
            Same coordinator-mode restriction as ``role`` above.
        probe: Optional ``PromiseProbe`` (Issue #1128 I2). Default None is byte-identical
            to the pre-seam behavior.

    Returns:
        ProductionRunResult with event_log, action_log, engine_state, callback_errors.
    """
    session = FakeHassSession(scenario, use_coordinator=use_coordinator, role=role, dry_run=dry_run, probe=probe)
    try:
        return drive_scenario(session, scenario)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Event dispatcher
# ---------------------------------------------------------------------------


def _dispatch_event(
    event: dict,
    etype: str,
    engine: Any,
    fake_hass: FakeHass,
    scheduler: FakeScheduler,
    tracker: _SensorTracker,
    climate_entity: str,
    config: dict[str, Any],
    coordinator: Any | None = None,
) -> None:
    """Dispatch a single scenario event to the correct production engine method.

    ``coordinator`` (Issue #474) is non-None only when
    ``run_production_scenario(..., use_coordinator=True)`` built a real
    ``ClimateAdvisorCoordinator``. Event types that need coordinator-listener
    fidelity check for it explicitly.
    """

    if etype == "temp_update":
        _handle_temp_update(event, engine, fake_hass, climate_entity, coordinator)

    elif etype == "sensor_open":
        entity_id = event.get("entity", "binary_sensor.window")
        if coordinator is not None:
            if event.get("seed_fresh"):
                # Issue #623: models the exact race that caused the transient-open
                # regression — a sensor's raw HA state already reads "open" (as
                # apply_classification()'s _any_monitored_sensor_open() would see
                # it), but the debounce-timer registration that
                # _async_door_window_changed() would normally have performed
                # hasn't run yet (in production: an unrelated coordinator refresh
                # cycle won the race against the event-loop scheduling that
                # listener). Silent set_simple() (no listener dispatch, so
                # _door_open_timers stays empty — same as the real race) but
                # stamped with a fresh last_changed so _sensor_debounce_pending()
                # must still recognize it as pending via the timestamp check.
                fake_hass.states.set_simple(entity_id, "on", {}, last_changed=scheduler.now())
            elif event.get("seed"):
                # Issue #523: models a window that was ALREADY open before HA
                # restarted — no fresh on/off transition ever occurs (HA's
                # _async_door_window_changed listener only fires on a state
                # CHANGE event, not on the value already in place when it
                # subscribes), so the debounce-driven pause path never engages.
                # Only _do_startup_coalesce()'s own raw _is_sensor_open() read
                # sees this sensor open. Uses the silent states.set() (no
                # listener dispatch) instead of async_set(). last_changed stays
                # None ("not tracked") — this sensor is genuinely long-settled,
                # unlike the seed_fresh variant above (Issue #623).
                fake_hass.states.set_simple(entity_id, "on", {})
            else:
                # Issue #476: real state-change dispatch through the coordinator's
                # actual _async_door_window_changed listener (registered via
                # _subscribe_door_window_listeners() in async_setup(), requires the
                # entity_id to be in the scenario's config["door_window_sensors"]).
                # This owns debounce (harness default sensor_debounce_seconds=0, so
                # effectively instant), pause/resume, and starting the real grace
                # timer — none of that is approximated here.
                fake_hass.states.async_set(entity_id, "on", {})
        else:
            # Issue #1507 (event-layer change): the bare engine is told through the tracker, as before, and the
            # contact's own state is now written too, silently (no listener dispatch: no coordinator is
            # subscribed). Before, it stayed unset, so anything that reads the contact itself -- the promise
            # probe's sealed-house check (P9 whf_sealed) -- saw every window closed while the whole-house fan
            # ran on the opened one. The engine's own inputs are unchanged.
            fake_hass.states.set_simple(entity_id, "on", {}, last_changed=scheduler.now())
            tracker.open(entity_id)
            run_coro(engine.handle_door_window_open(entity_id))

    elif etype == "sensor_unavailable" and coordinator is not None:
        # Issue #1181: real state-change dispatch through the coordinator's actual
        # _async_door_window_changed() listener, like sensor_open / sensor_close -- so a window sensor that
        # goes dark mid-pause exercises the real "dark sensor holds a pause it caused" path. It still leaves
        # the entity "unavailable" with old_state populated, which is what Issue #645's scenario needs for the
        # SUBSEQUENT plain sensor_open (a group/helper sensor re-registering "on" after an HA restart).
        # Coordinator-only (no engine-only equivalent).
        entity_id = event.get("entity", "binary_sensor.window")
        fake_hass.states.async_set(entity_id, "unavailable", {})

    elif etype == "sensor_close":
        entity_id = event.get("entity", "binary_sensor.window")
        if coordinator is not None:
            fake_hass.states.async_set(entity_id, "off", {})
        else:
            # Mirror of sensor_open: the contact's own state reads closed again (silent write).
            fake_hass.states.set_simple(entity_id, "off", {}, last_changed=scheduler.now())
            tracker.close(entity_id)
            if tracker.all_closed():
                run_coro(engine.handle_all_doors_windows_closed())
            # If sensors still open, production does nothing on partial close —
            # it waits for all_closed() to be called.

    elif etype == "classification":
        classification = _build_classification_from_event(event, config)
        # Issue #295: pass the current injected indoor temp so apply_classification
        # can evaluate the pre-cool achievement gate — mirrors coordinator behaviour
        # where _get_indoor_temp() is always passed on each cycle.
        _cls_indoor_f = None
        _climate_st = fake_hass.states.get(climate_entity)
        if _climate_st is not None:
            _cls_indoor_f = _climate_st.attributes.get("current_temperature")
            if _cls_indoor_f is not None:
                try:
                    # The entity speaks the install's unit; apply_classification takes degrees F (Issue #1976).
                    _cls_indoor_f = _from_entity_unit(fake_hass, float(_cls_indoor_f))
                except TypeError, ValueError:
                    _cls_indoor_f = None
        # Issue #474: when a real coordinator is present, also set its own
        # _current_classification — _async_thermostat_changed's override-detection
        # branches read self._current_classification (coordinator's own copy, not
        # engine._current_classification) to know what mode CA expects.
        if coordinator is None:
            # Issue #1872: a bare engine has no coordinator to hand it the classification's forecast highs, so the
            # harness does what the coordinator's engine_facts() does (day_highs = today/tomorrow high). Without it an
            # engine-only hot day would read "no cooling need" where production reads one (a tier divergence).
            from custom_components.climate_advisor.engine_inputs import StaticEngineInputs  # noqa: PLC0415

            _inputs = getattr(engine, "_inputs", None)
            if isinstance(_inputs, StaticEngineInputs):
                _inputs.day_highs = (
                    getattr(classification, "today_high", None),
                    getattr(classification, "tomorrow_high", None),
                )
        if coordinator is not None:
            coordinator._current_classification = classification
            # Issue #602: mirrors the real production hook (coordinator.py's regular
            # classification cycle) that ensures today's DailyRecord exists — without
            # this, self._today_record stays None for the whole scenario (it's
            # otherwise only created by the once-daily _async_send_briefing() trigger,
            # which this harness never fires unless a scenario explicitly seeds
            # weather), silently blocking setpoint-only override detection.
            coordinator._ensure_today_record(classification)
        # Issue #786/#1393: mirrors real production's per-cycle sequence (coordinator.py's
        # _async_update_data_impl(): _resolve_tou_schedule_state() EARLY, then apply_classification(), then
        # _apply_tou_schedule()). Purely additive for every scenario without a "schedules" config key
        # (_resolve_tou_schedule_state() no-ops and the flag is False). With a bank window open the cycle's
        # apply_classification() is told the bank owns the setpoint, exactly as the coordinator tells it.
        _tou_owns = False
        if coordinator is not None:
            coordinator._resolve_tou_schedule_state()
            _tou_owns = coordinator._tou_bank_owns_setpoint()
        run_coro(
            engine.apply_classification(classification, indoor_temp=_cls_indoor_f, tou_bank_owns_setpoint=_tou_owns)
        )
        if coordinator is not None:
            run_coro(coordinator._apply_tou_schedule())

    elif etype in ("occupancy_away", "occupancy_home", "occupancy_vacation"):
        mode = etype.split("_", 1)[1]
        engine.set_occupancy_mode(mode)
        sync_coordinator_occupancy(coordinator, mode)
        run_coro(_occupancy_handler(engine, coordinator, mode))

    elif etype == "occupancy_change":
        mode = event.get("mode", "home")
        engine.set_occupancy_mode(mode)
        sync_coordinator_occupancy(coordinator, mode)
        run_coro(_occupancy_handler(engine, coordinator, mode))

    elif etype == "arrival_window":
        # Issue #1981 (additive): the ``set_arrival_window`` action, or ``clear_arrival_window`` without times.
        if coordinator is not None:
            if event.get("earliest"):
                first, last = (datetime.fromisoformat(event[key]).replace(tzinfo=UTC) for key in ("earliest", "latest"))
                run_coro(coordinator.arrival.async_set(first, last))
            else:
                run_coro(coordinator.arrival.async_clear())

    elif etype == "occupancy_change_with_override":
        # Set override active, then dispatch occupancy.  Issue #1435 (test-infrastructure change, dispatch only): this
        # branch called the engine handler directly, so with a coordinator it skipped _run_occupancy_handler (the
        # #1409 _occupancy_bank_write flag and occupancy_change() context) -- a path production never takes, the
        # mirror of the plain occupancy events fixed in #1409.  Could it hide a failure? No: the same engine handler
        # runs; the entry only adds what production adds.  Engine-only sessions keep the direct call.
        engine._manual_override_active = True
        mode = event.get("mode", "home")
        engine.set_occupancy_mode(mode)
        sync_coordinator_occupancy(coordinator, mode)
        run_coro(_occupancy_handler(engine, coordinator, mode))

    elif etype in ("bedtime", "wakeup"):
        # Issue #1420 (test-infrastructure change, dispatch only): with a coordinator its own daily timer
        # (async_setup's async_track_time_change at sleep_time / wake_time) is real here and the clock already
        # fired it on reaching the event time; production has only that timer, so a handler call as well was a
        # second write production never makes (two wake-up writes).  Could it hide a failure? No: the decision is
        # still production's, made by the real coordinator callback; events at any other minute, and engine-only
        # sessions (no timers), keep the direct call.
        if not daily_schedule_fires_at(coordinator, etype, scheduler.now()):
            run_coro(engine.handle_bedtime() if etype == "bedtime" else engine.handle_morning_wakeup())

    elif etype == "economizer_check":
        outdoor_temp = float(event.get("outdoor_temp", event.get("outdoor_f", 70.0)))
        indoor_temp = event.get("indoor_temp", event.get("indoor_f"))
        if indoor_temp is not None:
            indoor_temp = float(indoor_temp)
            _inject_indoor_temp(fake_hass, climate_entity, indoor_temp)
        _feed_outdoor_temp(engine, coordinator, outdoor_temp)
        windows_open = bool(event.get("windows_open", False))
        hour = int(event.get("hour", -1))
        run_coro(engine.check_window_cooling_opportunity(outdoor_temp, indoor_temp, windows_open, hour))

    elif etype == "reconcile_fan_on_startup":
        # Step-1 blind-spot closure: no golden previously exercised this real, public
        # engine entry point at all. In production, coordinator._do_startup_coalesce()
        # calls this with an archetype-resolved thermostat_fan_running signal (real
        # thermostat attrs for FAN_MODE_HVAC, the physical WHF entity state for
        # FAN_MODE_WHOLE_HOUSE, per Issue #423) — the scenario supplies that already-
        # resolved boolean directly, since resolving it from raw entity state is the
        # coordinator's job, not this engine method's. This is NOT a coordinator-dispatch
        # approximation (contrast the deleted thermostat_state_changed override-detection
        # mirror, Issue #474) — it's a direct call to a real public AutomationEngine
        # method with externally-supplied inputs, the same legitimate pattern as
        # "classification"/"economizer_check"/"pre_cool" events.
        outdoor_f = event.get("outdoor_f")
        if outdoor_f is not None:
            _feed_outdoor_temp(engine, coordinator, float(outdoor_f))
        indoor_f = event.get("indoor_f")
        if indoor_f is not None:
            _inject_indoor_temp(fake_hass, climate_entity, float(indoor_f))
        run_coro(
            engine.reconcile_fan_on_startup(
                indoor=engine._get_indoor_temp_f(),
                outdoor=engine._last_outdoor_temp,
                thermostat_fan_running=bool(event.get("thermostat_fan_running", False)),
                any_sensor_open=bool(event.get("any_sensor_open", False)),
            )
        )

    elif etype == "startup_coalesce":
        # Issue #523: direct call to the real coordinator's _do_startup_coalesce()
        # entry point — the same legitimate pattern as reconcile_fan_on_startup
        # above, not a coordinator-dispatch approximation. In production this
        # method runs inside _async_update_data_impl(), gated on
        # (_startup_timer_fired and _startup_coalesce_active and
        # _current_classification) once the 300s post-restart timer fires and a
        # subsequent refresh cycle runs. Driving that full periodic-refresh/
        # weather-retry machinery through the fake scheduler just to reach this
        # one method is unnecessary indirection — this calls it directly so a
        # scenario can assert its real, current behavior (sensor pause vs.
        # nat-vent vs. classification) against real sensor/temp/classification
        # state, exactly as it runs in production once reached.
        # Issue #1297: production coalesces once per window. If the harness's own +300 s timer
        # (arm_startup_coalesce_end) already ran it, this event is that same refresh (e.g. a tie
        # at exactly +300 s: the scheduler fires due timers before the event) and does nothing.
        if coordinator is not None and not getattr(coordinator, "_sim_startup_coalesce_done_by_timer", False):
            run_coro(coordinator._do_startup_coalesce())

    elif etype == "fan_backstop_tick":
        # Issue #627: direct call to the real coordinator's periodic backstop_30min
        # untracked-fan reconcile — the same legitimate "real entry point, externally-
        # supplied trigger" pattern as reconcile_fan_on_startup/startup_coalesce above,
        # not a mirror of the decision logic. Before Issue #627 there was no dispatchable
        # event for this call site at all — it runs inline inside
        # _async_update_data_impl(), and driving that whole method through the fake
        # scheduler just to reach it is unnecessary indirection. This calls the same two
        # real methods coordinator.py itself calls, in the same order:
        # _compute_fan_status() (real ground-truth derivation) to get _is_untracked, then
        # _should_run_untracked_fan_backstop() (the exact gate Issue #627 fixed) to decide
        # whether to fire reconcile_fan_on_startup(trigger="backstop_30min") — the same
        # method reconcile_fan_on_startup calls with the same trigger label production
        # uses for this call site.
        if coordinator is not None:
            _is_untracked_tick = coordinator._compute_fan_status() == "running (untracked)"
            if coordinator._should_run_untracked_fan_backstop(_is_untracked_tick):
                _cs_tick = fake_hass.states.get(climate_entity)
                _tick_fan_mode = str(_cs_tick.attributes.get("fan_mode", "")) if _cs_tick else ""
                _tick_hvac_action = str(_cs_tick.attributes.get("hvac_action", "")).lower() if _cs_tick else ""
                if _tick_hvac_action not in ("heating", "cooling"):
                    run_coro(
                        coordinator.automation_engine.reconcile_fan_on_startup(
                            indoor=coordinator._get_indoor_temp(),
                            outdoor=coordinator._last_outdoor_temp,
                            thermostat_fan_running=coordinator._derive_thermostat_fan_running_for_reconcile(
                                fan_mode_attr=_tick_fan_mode,
                                hvac_action_attr=_tick_hvac_action,
                            ),
                            any_sensor_open=coordinator._any_sensor_open(),
                            trigger="backstop_30min",
                        )
                    )

    elif etype == "thermostat_state_changed":
        # Issue #474: when a real coordinator is present, dispatch via
        # states.async_set() — this fires the coordinator's actual
        # _async_thermostat_changed listener (coordinator.py:2910-3461), which
        # owns the full 3-branch override-detection state machine
        # (door-pause / re-override-during-grace / normal), startup-coalesce
        # suppression, the expected-confirmation guard, and HVAC-session
        # tracking. There is no longer a hand-approximated substitute for any
        # of that here — the 18-line override-detection mirror that used to
        # live in this branch covered only the "normal" case and had already
        # gone stale post-#249 (see override_detection_and_confirmation.json).
        #
        # When no coordinator is present (engine-only scenarios), only inject
        # the raw state — there is no coordinator-equivalent override
        # detection to approximate at the engine level; a scenario that needs
        # override-detection fidelity must run with use_coordinator=True.
        new_hvac_mode = event.get("hvac_mode", "off")
        new_temperature = event.get("temperature")  # optional (Issue #483)
        new_hvac_action = event.get("hvac_action")  # optional (Issue #790)
        new_fan_mode_attr = event.get("thermostat_fan_mode")  # optional (Issue #1103)
        if coordinator is not None:
            _inject_thermostat_mode(
                fake_hass,
                climate_entity,
                new_hvac_mode,
                dispatch=True,
                temperature=new_temperature,
                hvac_action=new_hvac_action,
                fan_mode_attr=new_fan_mode_attr,
            )
        else:
            _inject_thermostat_mode(
                fake_hass,
                climate_entity,
                new_hvac_mode,
                temperature=new_temperature,
                hvac_action=new_hvac_action,
                fan_mode_attr=new_fan_mode_attr,
            )

    elif etype in _CANCEL_EVENT_REASONS:
        # Issues #476, #1243: the dashboard's "Cancel Override" / "Cancel Fan Override" buttons. The same two
        # production calls both api.py views make (ClimateAdvisorCancelOverrideView /
        # ClimateAdvisorCancelFanOverrideView.post()): ae.cancel_override(reason=...) through decide_sync, then, when
        # something was cancelled, api._schedule_reclassify_after_cancel() -- its 10 s follow-up runs on the virtual
        # clock (FakeScheduler patches api.async_call_later). Only the HTTP response wording is left out. Requires a
        # real coordinator: the follow-up re-applies coordinator-owned state (coordinator._current_classification).
        if coordinator is not None:
            from custom_components.climate_advisor.api import _schedule_reclassify_after_cancel  # noqa: PLC0415
            from custom_components.climate_advisor.engine_inputs import decide_sync  # noqa: PLC0415

            ae = coordinator.automation_engine
            if decide_sync(coordinator, ae.cancel_override, reason=_CANCEL_EVENT_REASONS[etype]):
                _schedule_reclassify_after_cancel(coordinator.hass, coordinator, ae)

    elif etype in ("fan_cycle_on", "fan_cycle_off", "grace_start", "grace_end"):
        # FINDINGS: no clean production entry point — see module docstring.
        # These event types are driven internally by the scheduler (timers) in
        # production; the adapter skips them as the scheduler already drives them
        # via advance_to() before each event.
        pass

    elif etype == "activate_fan_min_runtime":
        # Real, public production entry point (start_min_fan_runtime_cycles(), called
        # at coordinator startup / after override-clear) — NOT the internal timer-driven
        # mid-cycle re-trigger the module docstring's fan_cycle_on/off FINDING refers to.
        # Added for Step 2 fan_thermostat_check two-phase synthetic coverage: activates
        # the fan (self._fan_active=True) WITHOUT a nat-vent session
        # (self._natural_vent_active stays False), the precondition needed to reach
        # Check 1's STOP_DEACTIVATE branch and Check 2's non-nat-vent floor stop.
        run_coro(engine.start_min_fan_runtime_cycles())

    elif etype == "nat_vent_temperature_check":
        # Bug 3 (Issue #321): Dispatch midpoint-cycling re-evaluation to the production engine.
        # Used by nat_vent_thermostat_cycling pending scenario to assert cycling behavior.
        indoor_temp = float(event.get("indoor_temp", event.get("indoor_f", 70.0)))
        _inject_indoor_temp(fake_hass, climate_entity, indoor_temp)
        run_coro(engine.nat_vent_temperature_check(indoor_temp, outdoor=engine._last_outdoor_temp))

    elif etype == "external_fan_state_change":
        # Issue #482: models a genuinely external actor changing the configured WHF
        # fan_entity's HA state directly (e.g. someone flips a physical switch, or
        # calls the fan.turn_on/off service from the HA UI outside of CA). Unlike
        # CA's OWN commands (which route through automation.py's
        # _call_fan_service_with_context via services.async_call and so carry a
        # real Context — see _handle_temp_update-adjacent CA-driven paths above),
        # this dispatches states.async_set() DIRECTLY with no context, exactly
        # modeling "no CA attribution available" for a real external change. Only
        # meaningful with use_coordinator=True — reaches the real
        # _async_fan_entity_changed listener the same way sensor_open/thermostat_
        # state_changed do.
        entity_id = event.get("entity", config.get("fan_entity", "fan.whf"))
        new_state = event.get("state", "off")
        if coordinator is not None:
            fake_hass.states.async_set(entity_id, new_state, {})
        # No engine-only equivalent — command-only/bare-engine mode has no
        # _async_fan_entity_changed listener to dispatch to at all.

    elif etype == "external_entity_state_change":
        # Issue #677: generalizes external_fan_state_change above to set an arbitrary
        # entity's state AND attributes — needed to model the QuietCool RF remote's
        # event.* entity (fan_remote_entity) re-announcing a still-valid timer_* token
        # after a restart, which coordinator._read_live_remote_timer_provenance() reads
        # live from hass.states.get() during startup coalescing. Unlike
        # external_fan_state_change (hardcoded empty attributes dict, sufficient for a
        # plain on/off fan entity), this entity's decoded command lives in
        # attributes["event_type"] and its state field IS the press timestamp (see
        # docs/fan-remote-spec.md § Firmware Event Contract) — both need to be settable.
        # Only meaningful with use_coordinator=True — same rationale as
        # external_fan_state_change.
        entity_id = event.get("entity")
        new_state = event.get("state", "unknown")
        attributes = event.get("attributes", {})
        if entity_id and coordinator is not None:
            fake_hass.states.async_set(entity_id, new_state, attributes)

    elif etype == "remote_sensor_report":
        # Issue #1194 (e), additive: the remote (sleep) sensor REPORTS a value, the way a real sensor does -- the state
        # event reaches the coordinator's real sleep-sensor listener (``_on_sleep_indoor_temp_changed``) and the state
        # carries ``last_reported`` / ``last_updated`` = the virtual clock, which the loop's 120-minute freshness rule
        # reads.  ``external_entity_state_change`` cannot stand in: it never stamps ``last_reported``, and an
        # unstamped state is treated as fresh forever, so a stale-sensor scenario could not exist.  Silence is modelled
        # by the ABSENCE of this event (the last report ages with the virtual clock).  ``value_f`` is in the
        # install's reporting unit (the entity's ``unit_of_measurement``, default F).
        entity_id = event.get("entity")
        if entity_id and event.get("value_f") is not None:
            unit = event.get("unit", "\u00b0F")
            reported = event["value_f"]
            if "unit" not in event and _sim_unit(fake_hass) == "celsius":
                # Issue #1976: a Celsius install's remote sensor reports in C (0.1), never an F number labelled F.
                reported, unit = _to_entity_unit(fake_hass, float(reported)), "\u00b0C"
            fake_hass.states.async_set(entity_id, str(reported), {"unit_of_measurement": unit})
            stamped = fake_hass.states.get(entity_id)
            stamp = scheduler.now()
            stamped.last_updated = stamp
            stamped.last_reported = stamp

    elif etype == "pre_cool":
        # Issue #258: Dispatch the pre-cool trigger to the production engine.
        # nat_vent_just_closed=True when the event marks the post-nat-vent trigger;
        # False when using the wake_time-4h fallback path.
        indoor_f = event.get("indoor_f")
        indoor_temp = float(indoor_f) if indoor_f is not None else None
        if indoor_temp is not None:
            _inject_indoor_temp(fake_hass, climate_entity, indoor_temp)
        nat_vent_just_closed = bool(event.get("nat_vent_just_closed", False))
        # Issue #1420: with a coordinator, its own pre-cool timer firing in this minute IS the pre-cool (production's
        # only write); the handler is not called a second time.  Engine-only sessions have no timer: direct call.
        if not pre_cool_timer_fired_at(coordinator, scheduler.now()):
            run_coro(engine.handle_pre_cool(indoor_temp=indoor_temp, nat_vent_just_closed=nat_vent_just_closed))

    elif etype == "coordinator_refresh" and coordinator is not None:
        # Issue #481: dispatches the real periodic coordinator cycle
        # (DataUpdateCoordinator.async_request_refresh() -> _async_update_data()) at a
        # specific simulated time. Requires use_coordinator=True — there is no
        # engine-only equivalent since _async_update_data() (and the incident detection
        # it runs at its tail, _detect_and_emit_incidents()) is coordinator-owned.
        # Production calls the equivalent (async_refresh()) every 30 minutes via
        # update_interval; the harness's _MockDataUpdateCoordinator only auto-runs
        # _async_update_data() once, at async_config_entry_first_refresh() during setup
        # (tools/sim_harness/ha_stubs.py — the stub does not implement async_refresh()
        # at all, only async_request_refresh()/async_config_entry_first_refresh()), so
        # scenarios that need to exercise a LATER cycle (e.g. incident detection
        # evaluated against a later-injected indoor temp) must dispatch it explicitly.
        # Purely additive — no existing event type's semantics changed.
        run_coro(coordinator.async_request_refresh())

    elif etype == "simulate_restart" and coordinator is not None:
        # Issue #627: models an HA restart mid-scenario using the REAL production
        # continuity boundary — engine.get_serializable_state() (the real save-path
        # method) followed by engine.restore_state() (the real load-path method,
        # including its Issue #263/#327 clean-slate wipe of _fan_override_active/
        # _fan_remote_timer_hours while preserving _pre_fan_hvac_mode/_fan_active) — not
        # a hand-rolled mirror of what restart does. Also resets
        # coordinator._startup_coalesce_active to True, its real __init__ default,
        # since a fresh coordinator/process is exactly what a restart produces. This is
        # the only way to reach the exact post-restart state (Issue #627's premature
        # backstop_30min misfire) without spinning up a second full coordinator.
        engine.restore_state(engine.get_serializable_state())
        coordinator._startup_coalesce_active = True
        # Issue #1291: the window must also END, as in production. Before, nothing ever
        # cleared the flag, so for the rest of the scenario _async_thermostat_changed
        # returned early and no occupant thermostat change was ever seen as the occupant's.
        arm_startup_coalesce_end(coordinator, scheduler)
        # Issue #645: restore_state() intentionally does NOT reset _paused_by_door/
        # _pre_pause_mode/_paused_with_hvac_already_off/_paused_entity/_paused_since or
        # _natural_vent_active — per its own docstring, it relies on AutomationEngine.
        # __init__ having already set them to their clean defaults, since in real
        # production a restart constructs a brand-new engine instance. This harness reuses
        # the SAME live engine object across simulate_restart (there is no second
        # construction to rely on), so those fields would otherwise silently leak across
        # the simulated restart — masking exactly the kind of post-restart bug
        # (Issue #645) this event type exists to reproduce. Match __init__'s literal
        # defaults here so simulate_restart is faithful to the real clean-slate guarantee.
        engine._paused_by_door = False
        engine._pre_pause_mode = None
        engine._paused_with_hvac_already_off = False
        engine._paused_entity = None
        engine._paused_since = None
        engine._natural_vent_active = False
        # Issue #1513 (test-infrastructure change): the observe-only WHF notice flags are not persisted, so a real
        # restart's new engine starts with both False and notifies again for a fan still running on a sealed house,
        # which opens a fresh P9/P2 notice span after the journal reset. Keeping the old engine's True here modelled a
        # restart production cannot produce: no second notice, so P9 reported a false miss (nightly 42838336649,
        # day 16007000162). Could it hide a real failure? No: a run with no notice at all is still a miss, and the
        # flags are __init__ defaults, which is exactly what production restarts with.
        engine._whf_observe_notified = False
        engine._whf_observe_rule2_notified = False

    elif etype == "automation_toggle":
        # Issue #1128 I3 (additive): the occupant flips the "automation" switch.  Coordinator mode
        # goes through the real ``set_automation_enabled()`` (which also sets ``engine.dry_run``,
        # exactly what the switch entity calls); engine-only mode sets the same ``dry_run`` the
        # observe-only gate in ``_call_service_with_context`` reads.  ``enabled`` defaults to False.
        enabled = bool(event.get("enabled", False))
        if coordinator is not None:
            # Issue #1694: the switch and the dashboard now call the async entry (it first puts the plain target back
            # when a setpoint adjustment is on the thermostat); the harness calls the same one.
            from custom_components.climate_advisor.coordinator import switch_automation  # noqa: PLC0415

            run_coro(switch_automation(coordinator, enabled))
        else:
            engine.dry_run = not enabled

    elif etype == "linked_share" and coordinator is not None:
        # Issue #1986: what the zones linked with this one decided for it (see ``linked_share``).
        from tools.sim_harness.linked_share import apply_linked_share  # noqa: PLC0415

        apply_linked_share(coordinator, event)

    elif etype == "indoor_unreadable":
        # Issue #1128 I3 (additive): the indoor temperature source drops out (``unreadable`` true,
        # the default) or comes back (``unreadable`` false, optionally with ``indoor_f``).  An outage
        # clears ``current_temperature`` on the climate entity -- the very attribute the engine
        # resolves indoor from -- so every engine read returns "no value", as in production.
        existing = fake_hass.states.get(climate_entity)
        attrs = dict(existing.attributes) if existing is not None else {}
        state_str = existing.state if existing is not None else "off"
        if bool(event.get("unreadable", True)):
            attrs["current_temperature"] = None
        elif event.get("indoor_f") is not None:
            attrs["current_temperature"] = _to_entity_unit(fake_hass, float(event["indoor_f"]))
        else:
            return  # recovery without a value: the next temp_update restores it
        if coordinator is not None:
            fake_hass.states.async_set(climate_entity, state_str, attrs)
        else:
            fake_hass.states.set(climate_entity, FakeState(state=state_str, attributes=attrs))

    # All other unknown types are silently ignored (mirrors simulate.py's final `return None`)


def _feed_outdoor_temp(engine: Any, coordinator: Any | None, outdoor_f: float) -> None:
    """Deliver an outdoor reading the way production does.

    Issue #1193 (C7, test-infrastructure change) — semantic justification: the
    previous semantics (engine.update_outdoor_temp() only) were WRONG in coordinator
    mode because they modelled a house where the engine knows the outdoor temperature
    but the coordinator's _last_outdoor_temp is still None. Production never produces
    that state: the outdoor sensor / weather listener reaches
    coordinator._apply_outdoor_temp(), which sets coordinator._last_outdoor_temp AND
    calls engine.update_outdoor_temp() from the same reading. With the split state, the
    coordinator's indoor-change checks (_async_run_temp_reactive_checks ->
    nat_vent_temperature_check(indoor, outdoor=None)) cleared an armed OUTDOOR_RISE
    nat-vent exit that production fires, and fan_backstop_tick read a stale
    coordinator outdoor after economizer_check / reconcile_fan_on_startup. Could this
    let a real failure pass silently? No: the engine still receives the identical
    reading (via the same call production makes). The coordinator now sees it too,
    which also runs production's outdoor windows gate (_apply_outdoor_windows_gate may
    clear windows_recommended on the shared classification) and updates its data
    attribute, exactly as the real listener does. Engine-only scenarios are unchanged.
    """
    if coordinator is not None:
        coordinator._apply_outdoor_temp(outdoor_f, record_history=False)
    else:
        engine.update_outdoor_temp(outdoor_f)


def _apply_scenario_humidity(
    event: dict, engine: Any, fake_hass: FakeHass, climate_entity: str, coordinator: Any | None
) -> None:
    """Issue #1690: the optional ``humidity`` / ``outdoor_humidity`` (RH %) of a ``temp_update``.

    Coordinator mode: the thermostat's own humidity sensor and the outdoor sensor's own humidity sensor report
    (``humidity_devices.report_scenario_humidity``, shared with the real-HA adapter: the same-device lookup is seeded,
    only these entities are stamped). Once a run has carried ``outdoor_humidity``, every later ``outdoor_f`` is also
    written silently to the outdoor temperature sensor's state (in the install's unit), as real HA's adapter does on
    every event: the dew point pairs the humidity with the temperature the coordinator was fed, and the coordinator's
    own 5-minute outdoor refresh (which reads that sensor) never reverts a later ``outdoor_f`` to a frozen value.
    ``_feed_outdoor_temp`` hands the value over directly and never writes the sensor, so runs without
    ``outdoor_humidity`` (every golden) are unchanged. Engine-only mode: the bare engine's ``StaticEngineInputs``
    tracks the event's temperatures on EVERY ``temp_update`` and its humidity when given.
    """
    from tools.sim_harness import humidity_devices  # noqa: PLC0415

    humidity, outdoor_humidity = event.get("humidity"), event.get("outdoor_humidity")
    if coordinator is None:
        from custom_components.climate_advisor.engine_inputs import StaticEngineInputs  # noqa: PLC0415

        inputs = getattr(engine, "_inputs", None)
        if isinstance(inputs, StaticEngineInputs):
            if event.get("indoor_f") is not None:
                inputs.indoor_f = float(event["indoor_f"])
            if event.get("outdoor_f") is not None:
                inputs.outdoor_f = float(event["outdoor_f"])
            if humidity is not None:
                inputs.humidity = float(humidity)
            if outdoor_humidity is not None:
                inputs.outdoor_humidity = float(outdoor_humidity)
        return
    if outdoor_humidity is not None:
        fake_hass._sim_outdoor_humidity_seen = True  # type: ignore[attr-defined]
    if event.get("outdoor_f") is not None and getattr(fake_hass, "_sim_outdoor_humidity_seen", False):
        from custom_components.climate_advisor.temperature import UNIT_SYMBOL, from_fahrenheit  # noqa: PLC0415

        sensor = humidity_devices.require_outdoor_sensor(coordinator.config)
        unit = coordinator.config.get("temp_unit", "fahrenheit")
        fake_hass.states.set(
            sensor,
            FakeState(
                state=str(from_fahrenheit(float(event["outdoor_f"]), unit)),
                attributes={"unit_of_measurement": UNIT_SYMBOL.get(unit, "°F")},
            ),
        )
    if humidity is None and outdoor_humidity is None:
        return
    humidity_devices.report_scenario_humidity(
        coordinator, climate_entity, event, fake_hass.states.async_report_humidity
    )


def _handle_temp_update(
    event: dict,
    engine: Any,
    fake_hass: FakeHass,
    climate_entity: str,
    coordinator: Any | None = None,
) -> None:
    """Handle temp_update: inject temperatures, then re-evaluate nat-vent conditions.

    Reflects TWO distinct real production triggers, not one:
      1. ``_async_thermostat_changed`` (coordinator.py:2910-3461) — a state-listener
         that fires on every indoor current_temperature ATTRIBUTE change and calls
         ``nat_vent_temperature_check()`` (if nat-vent active) and
         ``fan_thermostat_check()`` (if any CA fan active). Issue #474: when a real
         coordinator is present, the indoor-temp injection dispatches via
         ``states.async_set()``, so the real listener runs this logic itself —
         no approximation needed. When no coordinator is present (engine-only
         scenarios — the majority of the existing golden suite), this function
         still calls ``nat_vent_temperature_check()``/``fan_thermostat_check()``
         directly: unlike the old ``thermostat_state_changed`` override-detection
         mirror (deleted — see that branch), this one isn't approximating a
         multi-branch state machine prone to drift, it's a direct, unconditional
         call guarded by the same two flags production reads — legitimate
         engine-level Tier-A fidelity, not coordinator-dispatch duplication, and
         it's what most existing golden scenarios rely on.
      2. ``check_natural_vent_conditions()`` — the periodic ``_async_update_data``
         cycle re-evaluation, dispatched unconditionally below regardless of mode
         (it's a real, distinct production trigger, not a coordinator-listener
         approximation).
    """
    outdoor_f = event.get("outdoor_f")
    indoor_f = event.get("indoor_f")

    existing = fake_hass.states.get(climate_entity)
    old_indoor = existing.attributes.get("current_temperature") if existing is not None else None

    if outdoor_f is not None:
        _feed_outdoor_temp(engine, coordinator, float(outdoor_f))

    # Issue #1193 (same class as _feed_outdoor_temp): in production the coordinator
    # owns the predicted-indoor curve (_last_predicted_indoor, rebuilt each cycle) and
    # its indoor-change listener passes it to comfort_family_temperature_check(). The
    # old harness gave the event's curve only to the engine, so in coordinator mode the
    # listener ran with an empty curve, a state production never has once a curve
    # exists. Give the coordinator the same curve the engine gets.
    if coordinator is not None and event.get("predicted_indoor"):
        coordinator._last_predicted_indoor = event["predicted_indoor"]

    if indoor_f is not None:
        _inject_indoor_temp(fake_hass, climate_entity, float(indoor_f), dispatch=coordinator is not None)

    _apply_scenario_humidity(event, engine, fake_hass, climate_entity, coordinator)

    new_indoor = float(indoor_f) if indoor_f is not None else None
    if (
        coordinator is None
        and new_indoor is not None
        and indoor_f is not None
        and (_to_entity_unit(fake_hass, float(indoor_f)) != old_indoor)
    ):
        if engine._natural_vent_active:
            run_coro(engine.nat_vent_temperature_check(new_indoor, outdoor=engine._last_outdoor_temp))
        if engine._fan_active or engine._natural_vent_active:
            run_coro(
                engine.fan_thermostat_check(
                    indoor=engine._get_indoor_temp_f(),
                    outdoor=engine._last_outdoor_temp,
                    trigger="tick",
                )
            )
        # Issue #858: third sibling call, same "direct, unconditional call guarded
        # by the same flags production reads" fidelity as the two above —
        # coordinator._async_thermostat_changed's real dispatch to
        # comfort_family_temperature_check() on every current_temperature change.
        run_coro(engine.comfort_family_temperature_check(new_indoor, predicted_indoor=event.get("predicted_indoor")))

    # Production: coordinator calls check_natural_vent_conditions() on each update.
    # This is the correct re-evaluation entry point for temperature changes.
    run_coro(engine.check_natural_vent_conditions())

    # Issue #236 (ceiling-D): the ODE ceiling guard lives inside apply_classification,
    # which production re-runs every coordinator cycle. The harness models classification
    # as a one-shot, so a temp_update may carry a `predicted_indoor` curve to re-invoke
    # apply_classification (with the current classification) — faithfully reproducing the
    # periodic ceiling-guard re-evaluation. Legacy ignores this field.
    predicted = event.get("predicted_indoor")
    # Issue #1230 R6b: ``plan_cycle`` models the coordinator's periodic plan cycle without a v3 predicted curve: the
    # primary engine predicts and the classification is re-applied with what the decisions would read.
    plan_cycle = bool(event.get("plan_cycle"))
    if (predicted or plan_cycle) and getattr(engine, "_current_classification", None) is not None:
        # Issue #295: pass current indoor temp so achievement gate is evaluated on cycle.
        _tu_indoor_f = float(indoor_f) if indoor_f is not None else None
        _plan_kwargs: dict[str, Any] = {}
        if coordinator is not None:
            # In production the decisions read the PRIMARY engine's curve (control_predicted_indoor), refreshed by the
            # cycle just before them. With the harness default (primary v3) that is the event's own curve, injected
            # into the coordinator above: byte-identical to passing it to the engine directly.
            run_coro(coordinator._refresh_control_prediction())
            predicted = coordinator.control_predicted_indoor()
            if plan_cycle:
                # The rest of the production sequence (coordinator._async_update_data_impl): the nat-vent plan is
                # computed from that curve and its cutoff handed to apply_classification. Only for ``plan_cycle``:
                # an event that merely carries a curve keeps handing the engine no cutoff, as every golden was signed.
                coordinator._compute_and_cache_nat_vent_plan()
                _plan = getattr(coordinator, "_nat_vent_plan", None) or {}
                _plan_kwargs = {
                    "nat_vent_cutoff": _plan.get("nat_vent_cutoff"),
                    "nat_vent_cutoff_already_reached": bool(_plan.get("nat_vent_cutoff_already_reached", False)),
                }
        run_coro(
            engine.apply_classification(
                engine._current_classification,
                predicted_indoor=predicted,
                indoor_temp=_tu_indoor_f,
                **_plan_kwargs,
            )
        )
