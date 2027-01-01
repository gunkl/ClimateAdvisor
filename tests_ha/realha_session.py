"""RealHASession - the real-Home-Assistant adapter of the Session seam (Step 2 / Issue #1127, Increment 6).

One scenario, one world: a real Home Assistant core, a real Climate Advisor config entry and coordinator, the
dev thermostat sim in its ``scripted`` profile (indoor temperature comes from the scenario; ``hvac_action`` comes
from the sim's own compressor model), a frozen clock the adapter turns forward timer by timer, and a recorder
on the service-call bus.  It returns the SAME ``RunResult`` the FakeHass adapter returns, so the unchanged
outcomes layer (``tools/sim_harness/outcomes.py``) judges both worlds with identical rules.

This module imports no Home Assistant stub (``ha_stubs``) and installs none.

Protocol shape
--------------
Real Home Assistant is asynchronous, so the three Session calls that touch the world (``feed``, ``advance_to``,
``finish``) are coroutines here; ``now()`` and ``thermostat()`` stay synchronous.  ``make_session(...,
engine="realha")`` returns an unstarted session; ``async_drive_scenario`` starts it, runs the shared loop
(advance to each event's time, then feed it) and finishes.  Nothing here uses ``run_coro``: every dispatch is
awaited inside the HA loop (design R11).

Dispatch modes (design 8.2) - how many events used each is reported in ``RealHASession.dispatch_modes``:

* ``state-write``      the adapter writes a state or entity value; real listeners react
* ``service-occupant`` a real service call carrying a marked occupant Context
* ``time-travel``      the adapter only moves the clock; the production schedule fires
* ``real-lifecycle``   a real unload + setup (``simulate_restart``) or the real API view (``cancel_override``,
                       ``cancel_fan_override``)
* ``direct-callback``  the same production method FakeHass calls, awaited inside the HA loop (declared fallback)
* ``no-op``            event types the FakeHass adapter also ignores (``grace_start`` ...)

Deliberate environment choices (reported, never hidden):

* ``periodic_refresh=False`` (default): after every set-up the coordinator's 30-minute refresh timer is
  cancelled, exactly as the FakeHass stub coordinator never schedules one.  Scenarios hand-feed the day
  classification; a real periodic cycle would re-derive it from synthetic weather and replace the scenario's
  premise.  ``coordinator_refresh`` events still run a real refresh.
* No weather entity exists (as in FakeHass), so Climate Advisor finds no forecast and never classifies the day
  on its own; scenarios hand-feed the classification.
* Because there is no forecast, a refresh never reached production's start-up coalescing gate before Issue #1337 (it
  sat inside the refresh's ``if forecast:`` block; the no-forecast refresh now runs it too, and the adapter is then a
  no-op).  The adapter completes that gate after every real refresh (Issue #1309, the
  real-HA mirror of Tier A's #1291/#1297): the real 300 s timer fires and requests a real refresh, and the
  refresh then runs the real ``_do_startup_coalesce()`` when ``_startup_timer_fired and _startup_coalesce_active
  and _current_classification``.  So a start-up window (initial start, every ``simulate_restart``) ENDS at +300 s.
* The sim thermostat reports tenths of a degree (HA's default is whole degrees in F; FakeHass passes every reading
  through unrounded).
* Outdoor temperature reaches Climate Advisor through a real entity read by its real listener
  (``outdoor_temp_source: input_number``, which unlike ``sensor`` is not stale-checked).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.util.async_ import get_scheduled_timer_handles
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from tests_ha.house import CLIMATE_ENTITY, House, WholeHouseFan, build_house
from tests_ha.house.builder import OUTDOOR_F_SENSOR
from tests_ha.house.settle import quiesce, track_executor
from tools.sim_harness.scenario_model import (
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
    scenario_start_time,
    snapshot_engine_state,
    sorted_events,
    sync_coordinator_occupancy,
)

__all__ = ["RealHASession", "async_drive_scenario"]

_SCENARIO_LOG = logging.getLogger("custom_components.climate_advisor.scenario")
_MONOTONIC_RESOLUTION = 1e-9
MIN_STEP = timedelta(seconds=1)
MAX_STEP = timedelta(seconds=30)  # the sim thermostat's own tick: the physics never sees a bigger jump
# Issue #1745: clock-step budget.  Every ``freezer.tick`` the driver makes is a step; a scenario that needs more than
# ``max(STEP_BUDGET_FLOOR, STEP_BUDGET_PER_MINUTE * simulated_minutes)`` of them is stopping the clock at something that
# is not a decision (the #1743 probe did: ~60 steps per simulated minute).  The numbers come from the measured
# distribution over the goldens and every other real-HA scenario run (``docs/sim-harness-spec.md``, realha_session
# row): normal scenarios take 4.0-4.5 steps per simulated minute (6.0 at worst, one golden), and one under 30 minutes
# at most 133 steps; so 8 per minute and a floor of 200 leave 1.3-1.5x headroom and still catch a 60-per-minute timer.
STEP_BUDGET_PER_MINUTE = 8.0
STEP_BUDGET_FLOOR = 200
_SIM_MODES = {"off", "heat", "cool"}
# Behavioral settings the shared house seed carries but a FakeHass scenario config never had.  Left in, they would
# change what "no value configured" means (e.g. the seed's sleep_cool=78 replaces production's default 72), so the
# adapter removes them unless the scenario sets them (design: the scenario's config is the whole premise).
_SEED_ONLY_KEYS = (
    "sleep_heat",
    "sleep_cool",
    "weather_bias_enabled",
    "welcome_home_debounce",
)
_NOOP_EVENTS = frozenset({"fan_cycle_on", "fan_cycle_off", "grace_start", "grace_end"})

# event type -> dispatch mode, for the event types whose mode does not depend on the event's content
_MODE_BY_TYPE = {
    "sensor_open": "state-write",
    "sensor_close": "state-write",
    "sensor_unavailable": "state-write",
    "external_fan_state_change": "state-write",
    "external_entity_state_change": "state-write",
    "thermostat_state_changed": "service-occupant",
    "simulate_restart": "real-lifecycle",
    "cancel_override": "real-lifecycle",
    "cancel_fan_override": "real-lifecycle",
    "coordinator_refresh": "real-lifecycle",
    "startup_coalesce": "direct-callback",
    "fan_backstop_tick": "direct-callback",
    "reconcile_fan_on_startup": "direct-callback",
    "economizer_check": "direct-callback",
    "nat_vent_temperature_check": "direct-callback",
    "activate_fan_min_runtime": "direct-callback",
    "automation_toggle": "direct-callback",
    "linked_share": "direct-callback",
    "classification": "direct-callback",
    "occupancy_away": "direct-callback",
    "occupancy_home": "direct-callback",
    "occupancy_vacation": "direct-callback",
    "occupancy_change": "direct-callback",
    "occupancy_change_with_override": "direct-callback",
    "arrival_window": "real-lifecycle",
}


class ClockStepBudgetExceeded(AssertionError):
    """The driver stepped the frozen clock far more often than the scenario's simulated time warrants (Issue #1745)."""


def _describe_callable(obj: Any, depth: int = 0) -> str:
    """``Owner.method`` for a callback, looking through HA's job and partial wrappers and the timer helpers that hold
    the real action (``_TrackTimeInterval.action``, ``Debouncer.function``), so the report names what the timer runs."""
    obj = getattr(obj, "target", obj)  # HassJob
    obj = getattr(obj, "func", obj)  # functools.partial
    name = getattr(obj, "__qualname__", None) or type(obj).__qualname__
    owner = getattr(obj, "__self__", None)
    if depth < 2 and owner is not None:
        for attr in ("action", "function"):
            inner = getattr(owner, attr, None)
            if callable(inner) or hasattr(inner, "target"):
                return f"{name} -> {_describe_callable(inner, depth + 1)}"
    return name


def _callback_name(handle: Any) -> str:
    """A readable name for the callback a timer handle will run (``SelfMeasure._tick``), for the step report."""
    callback = getattr(handle, "_callback", None)
    args = getattr(handle, "_args", ()) or ()
    if getattr(callback, "__name__", "") == "_run_async_call_action":  # HA's wrapper: the HassJob is its argument
        job = next((a for a in args if hasattr(a, "job_type") and hasattr(a, "target")), None)
        if job is not None:
            return f"{callback.__name__} -> {_describe_callable(job)}"
    return _describe_callable(callback)


class _ErrorCapture(logging.Handler):
    """Collects exceptions Climate Advisor logged (the real-HA analog of FakeScheduler.callback_errors)."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.errors: list[tuple[datetime, BaseException]] = []

    def emit(self, record: logging.LogRecord) -> None:
        exc = record.exc_info[1] if record.exc_info else None
        if exc is not None:
            self.errors.append((dt_util.utcnow(), exc))


# A handle's repr names its callback's source file (``... at /abs/path/file.py:123``).  The checkout directory is
# called "ClimateAdvisor" and on CI the virtualenv lives inside it, so every Home Assistant helper timer (the
# sim's ``_TrackTimeInterval``, ``_run_async_call_action``) carried that word in its PATH and was blamed on
# Climate Advisor (Issue #1125: 100 goldens "leaked" a timer on CI and none did locally).  Ownership is decided on
# what the callback IS (class / module names), and by file only when that file is inside the integration package.
_SOURCE_PATH = re.compile(r"[^\s'\"<>()]*[/\\][^\s'\"<>()]*\.py")
_OWNER_NAMES = ("climate_advisor", "AutomationEngine", "ClimateAdvisor")


def _is_climate_advisor_timer(text: str) -> bool:
    """True when the timer handle's repr belongs to Climate Advisor, whatever directory the checkout is in."""
    paths = _SOURCE_PATH.findall(text)
    if any("custom_components/climate_advisor/" in p.replace("\\", "/") for p in paths):
        return True
    return any(name in _SOURCE_PATH.sub("", text) for name in _OWNER_NAMES)


def _first_value(events: list[dict], key: str, default: float | None) -> float | None:
    for e in events:
        if e.get(key) is not None:
            return float(e[key])
    return default


class RealHASession:
    """The real-HA adapter of the Session protocol.  Build with ``make_session(scenario, engine="realha", ...)``."""

    def __init__(
        self,
        scenario: dict,
        *,
        hass: HomeAssistant,
        freezer: Any,
        config_dir: Path,
        probe: Any = None,
        periodic_refresh: bool = False,
        classification_mode: str = "hand",
        use_coordinator: bool | None = None,  # accepted for make_session parity; real HA always has a coordinator
    ) -> None:
        if probe is not None:
            raise NotImplementedError("the promise probe has no real-HA source adapter yet")
        if classification_mode != "hand":
            raise NotImplementedError("classification_mode='derive' is not implemented (design 8.2 option)")
        self.scenario = scenario
        self.hass = hass
        self.freezer = freezer
        self.config_dir = config_dir
        self.periodic_refresh = periodic_refresh
        self.config: dict[str, Any] = merged_scenario_config(scenario)
        self.scenario_climate_entity: str = self.config.get("climate_entity", "climate.test_thermostat")
        self.dispatch_modes: Counter[str] = Counter()
        self.notes: list[str] = []
        self.house: House | None = None
        self.event_log: list[tuple[str, dict, datetime | None]] = []
        self._errors = _ErrorCapture()
        self._patch: Any = None
        self._pre_cool_patch: Any = None
        self._event_index = 0
        self._result: ProductionRunResult | None = None
        self._closed = False
        self._events = sorted_events(scenario)
        self.leaked_timers: list[str] = []
        self._coalesced_by_timer = False  # Issue #1309: the +300 s timer's refresh already coalesced this window
        self._cancel_coalesce_recheck: Any = None
        # Issue #1745: the clock-step budget's counters.  ``step_stops`` says why each step ended where it did.
        self.clock_steps = 0
        self.simulated_seconds = 0.0
        self.step_stops: Counter[str] = Counter()

    # ------------------------------------------------------------------ build
    @property
    def coordinator(self) -> Any:
        assert self.house is not None
        return self.house.coordinator

    @property
    def engine(self) -> Any:
        return self.coordinator.automation_engine

    def _contact_ids(self) -> list[str]:
        ids = [e for e in self.config.get("door_window_sensors", []) if isinstance(e, str)]
        for ev in self._events:
            if ev.get("type") in ("sensor_open", "sensor_close", "sensor_unavailable"):
                eid = ev.get("entity", "binary_sensor.window")
                if eid not in ids:
                    ids.append(eid)
        return ids

    async def start(self) -> None:
        """Build the house for this scenario (setup, optional settle) and install the event tee."""
        from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
        from custom_components.climate_advisor.pre_cool_live import PreCoolLive

        scenario, cfg = self.scenario, self.config
        first = (
            parse_event_time(self._events[0]["time"], datetime(2024, 1, 15, 8, 0, 0, tzinfo=UTC))
            if self._events
            else None
        )
        start = scenario_start_time(self._events)
        # engine-only scenarios have no start-up window in FakeHass; coordinator scenarios keep it unless they opt out
        self._want_window = bool(scenario.get("use_coordinator", False)) and not scenario.get(
            "skip_startup_coalesce", False
        )
        settle = timedelta(0)
        if first is None:
            self.notes.append("scenario has no events")
        contacts = self._contact_ids()

        # --- Climate Advisor's view of the house: scenario config over harness defaults, entity ids remapped
        ca_config = {k: v for k, v in cfg.items() if k not in ("climate_entity", "sim_schedules")}
        for key in _SEED_ONLY_KEYS:
            ca_config.setdefault(key, ...)  # a FakeHass scenario never had these; production's own default applies
        if not cfg.get("fan_entity"):
            ca_config[
                "fan_entity"
            ] = ...  # the flow never stores a fan entity it was not given (builder default is null)
        ca_config.update(
            {
                "door_window_sensors": contacts,
                "outdoor_temp_source": "input_number",  # a sensor source is stale-checked; scenarios do not re-report
                "outdoor_temp_entity": "sensor.house_outdoor_f",
            }
        )

        # --- the scenario's own devices keep their entity ids, so the event stream needs no translation
        init_states = {c: "off" for c in contacts}

        # the capture must see set-up events too, so the tee is a class-level patch for the session's lifetime
        original = ClimateAdvisorCoordinator._emit_event
        session = self

        def _emit_and_capture(coordinator_self: Any, event_type: str, data: dict) -> Any:
            result = original(coordinator_self, event_type, data)
            session.event_log.append((event_type, data, dt_util.utcnow()))
            return result

        self._patch = patch.object(ClimateAdvisorCoordinator, "_emit_event", _emit_and_capture)
        self._patch.start()
        # Issue #1420: note when the coordinator's own pre-cool timer fires, so a pre_cool event in that minute is
        # the timer (time-travel), not a second handler call
        self._pre_cool_patch = record_pre_cool_fires(PreCoolLive)
        self._pre_cool_patch.start()
        logging.getLogger("custom_components.climate_advisor").addHandler(self._errors)

        # A FakeHass scenario that never reports a temperature leaves the reading None; do not invent one
        indoor0 = _first_value(self._events, "indoor_f", None)
        outdoor0 = _first_value(self._events, "outdoor_f", None)
        self._no_indoor = indoor0 is None and outdoor0 is None  # the sim needs a number once an outdoor reading exists
        if indoor0 is None and not self._no_indoor:
            indoor0 = 72.0
            self.notes.append(
                "scenario reports outdoor but never indoor temperature; the sim thermostat starts at 72 F"
            )
        track_executor(self.hass.loop)
        self.house = await build_house(
            self.hass,
            self.freezer,
            self.config_dir,
            units="us",
            profile="scripted",
            fan=None,
            weather=False,
            contacts=[],
            startup="cold",
            start=start - settle,
            initial_indoor_f=indoor0 if indoor0 is not None else 70.0,
            outdoor_f=outdoor0,
            ca_config=ca_config,
            extra_states=init_states,
            initial_hvac_mode=cfg.get("initial_thermostat_mode", "off"),
            before_ca_setup=self._add_devices,
        )
        self._quiesce()
        self._apply_injected_inputs()
        if settle:
            await self._advance(settle)
        if not self._want_window:
            # what FakeHass does for skip_startup_coalesce: the window closes by flag, not by running a coalesce
            self.coordinator._startup_coalesce_active = False
        self._arm_startup_coalesce_end()

    def _arm_startup_coalesce_end(self) -> None:
        """Let the start-up window this set-up opened END at +300 s, as in production (Issue #1309).

        Production (``coordinator.async_setup``) arms ``async_call_later(300)``; its callback sets
        ``_startup_timer_fired`` and requests a refresh, and that refresh runs ``_do_startup_coalesce()`` when
        ``_startup_timer_fired and _startup_coalesce_active and _current_classification``.  That method clears
        ``_startup_coalesce_active`` and re-applies the plan, so a thermostat change made inside the window is
        overwritten (owner decision #1235).  Here the real timer fires and the real refresh runs, but with no
        weather entity the refresh finds no forecast and, before Issue #1337, the gate inside its ``if forecast:`` block
        was never reached: the window never ended and every later occupant change was ignored as start-up noise.
        Production's no-forecast refresh now runs the gate itself, and this adapter finds it already clear.

        So after every real refresh of this coordinator instance the adapter evaluates the same gate and awaits the
        REAL ``_do_startup_coalesce()``.  It is a no-op whenever production's own gate could already have run (the
        flag is then clear), and it adds no trigger of its own: the refresh that reaches it is the one production's
        timer (or a weather retry / ``coordinator_refresh`` event) requested.  If the timer fired before any
        classification existed, production waits for the next periodic refresh; this adapter cancels that periodic
        timer (``periodic_refresh=False``), so it re-checks the gate every 30 min (``update_interval``) instead,
        exactly as Tier A's ``arm_startup_coalesce_end`` does.  A second start (``simulate_restart``) re-arms this
        for the new coordinator instance and drops the previous re-check, as unloading the old instance does.
        """
        self._drop_coalesce_recheck()
        self._coalesced_by_timer = False
        coordinator = self.coordinator
        original = coordinator._async_update_data_impl

        async def _refresh_then_gate() -> Any:
            was_active = coordinator._startup_coalesce_active
            result = await original()
            if was_active and coordinator._startup_timer_fired and not coordinator._startup_coalesce_active:
                # Issue #1337: production's own no-forecast refresh coalesced this window (the timer's refresh), so a
                # later explicit startup_coalesce event is that same refresh and does nothing, as production would.
                self._coalesced_by_timer = True
            await self._startup_coalesce_gate(coordinator)
            return result

        coordinator._async_update_data_impl = _refresh_then_gate

    async def _startup_coalesce_gate(self, coordinator: Any) -> None:
        """Production's refresh-cycle coalescing gate (see ``_arm_startup_coalesce_end``)."""
        if coordinator is not self.coordinator or self._closed:
            return  # an unloaded instance (after a restart) never coalesces again
        if not (coordinator._startup_timer_fired and coordinator._startup_coalesce_active):
            return
        if coordinator._current_classification:
            self._coalesced_by_timer = True
            await coordinator._do_startup_coalesce()
            return
        if not self.periodic_refresh and self._cancel_coalesce_recheck is None:

            async def _recheck(_now: Any) -> None:
                self._cancel_coalesce_recheck = None
                await self._startup_coalesce_gate(coordinator)

            self._cancel_coalesce_recheck = async_call_later(self.hass, 1800, _recheck)

    def _drop_coalesce_recheck(self) -> None:
        if self._cancel_coalesce_recheck is not None:
            self._cancel_coalesce_recheck()
            self._cancel_coalesce_recheck = None

    def _seed_schedule_helpers(self) -> None:
        """The schedule helpers a scenario defines (``build_coordinator.seed_schedule_helpers``): the scenario turns
        them on and off itself, and ``schedule.get_schedule`` answers with their week."""
        plans = self.config.get("sim_schedules")
        if not plans:
            return
        for entity_id in plans:
            self.hass.states.async_set(entity_id, "off")

        async def _get_schedule(call: ServiceCall) -> dict[str, Any]:
            asked = call.data["entity_id"]
            return {e: plans[e] for e in ([asked] if isinstance(asked, str) else asked) if e in plans}

        self.hass.services.async_register(
            "schedule", "get_schedule", _get_schedule, supports_response=SupportsResponse.ONLY
        )

    async def _add_devices(self, house: House) -> None:
        self._seed_schedule_helpers()
        """Called by build_house between the sim and Climate Advisor set-up: the scenario's fan and notify service."""
        sim = self.hass.data["ca_dev_thermostat_sim"][house.sim_entry.entry_id]["thermostat_entity"]
        # HA's climate entity reports whole degrees in F by default (72.5 -> 72), which several goldens' half-degree
        # readings do not survive.  Scenarios assume a thermostat that reports tenths (like the FakeHass one).
        sim._attr_precision = 0.1
        if self._no_indoor:
            sim._current_temp = None  # no reading at all, as the FakeHass thermostat has before its first temp_update
            sim.async_write_ha_state()
        notify = self.config.get("notify_service", "notify.test")
        if isinstance(notify, str) and "." in notify and notify != "notify.notify":
            domain, name = notify.split(".", 1)
            async_mock_service(self.hass, domain, name)
        fan_entity = self.config.get("fan_entity")
        if isinstance(fan_entity, str) and fan_entity:
            house.fan = WholeHouseFan(
                self.hass,
                command_entity=fan_entity,
                state_entity=self.config.get("fan_state_entity"),
                feedback=bool(self.config.get("fan_state_feedback", True)),
            )

    def _quiesce(self) -> None:
        """Cancel the coordinator's periodic refresh timer (see module docstring)."""
        if self.periodic_refresh:
            return
        coordinator = self.coordinator
        coordinator._unschedule_refresh()
        coordinator._schedule_refresh = lambda: None  # production reads update_interval as a timedelta; keep it set

    def _apply_injected_inputs(self) -> None:
        """Optional ODE inputs the scenario supplies, seeded into the COORDINATOR, as Tier A does (Issue #1440/#1443).

        The coordinator is the single owner of the thermal model and the hourly forecast; it passes the facts in at
        each engine decision and the engine holds no copy. Before #1440 this seeded only the engine's forecast
        copy (the coordinator's only for ``v4_model`` scenarios), so the coordinator's first refresh pushed its empty
        list over it and the plan, which the coordinator builds from its own list, never saw the scenario forecast.
        Seeding the owner gives real HA the input Tier A has; the refresh then keeps the still-future hours (#1337).
        """
        if not hasattr(self.engine, "inputs"):
            # A pre-#1443 tree (scripts/revert_proof.py runs this adapter against old custom_components): its engine
            # still reads its own copies, so they are seeded too, as Tier A did then. Never runs against this tree.
            if isinstance(self.scenario.get("thermal_model"), dict):
                self.engine._thermal_model = self.scenario["thermal_model"]
            if isinstance(self.scenario.get("hourly_forecast"), list):
                self.engine._hourly_forecast_temps = self.scenario["hourly_forecast"]
        if isinstance(self.scenario.get("thermal_model"), dict):
            self.coordinator.predictions.thermal_model = self.scenario["thermal_model"]
            pin_scenario_thermal_model(self.coordinator, self.scenario["thermal_model"])
        if isinstance(self.scenario.get("hourly_forecast"), list):
            # an older tree (scripts/revert_proof.py) has no weather part: the coordinator holds the forecast itself
            if hasattr(self.coordinator, "weather"):
                self.coordinator.weather.hourly = self.scenario["hourly_forecast"]
            else:
                self.coordinator._hourly_forecast_temps = self.scenario["hourly_forecast"]
        # Issue #1230 R6b: the zone's fitted v4 model
        if isinstance(self.scenario.get("v4_model"), dict):
            pin_scenario_v4_model(self.coordinator, self.scenario["v4_model"])
        # Issue #1775: the radiator / underfloor model, for a zone whose primary engine is the emitter model
        if isinstance(self.scenario.get("emitter_model"), dict):
            pin_scenario_emitter_model(self.coordinator, self.scenario["emitter_model"])

    # ------------------------------------------------------------- Session API
    def now(self) -> datetime:
        return dt_util.utcnow()

    def thermostat(self) -> Any:
        assert self.house is not None
        return self.house.thermostat

    def _next_due(self) -> float | None:
        """Seconds until the next live loop timer is due (negative/zero when one is already due)."""
        return self._next_due_handle()[0]

    def _next_due_handle(self) -> tuple[float | None, Any]:
        """``(seconds until the next live loop timer is due, that timer's handle)``; ``(None, None)`` when none.

        Issue #1743: the loop-lag probe (#1730) is not a stop. It is a measurement-only timer that re-arms every
        second and no decision reads it; stopping at it made every scenario step once per simulated second instead of
        up to every 30 s (goldens up to 9x slower; the nightly real-HA job passed its 60 minutes). It still fires: each
        step's ``async_fire_time_changed`` runs every due timer, the probe included.
        """
        from custom_components.climate_advisor.self_measure import SelfMeasure  # noqa: PLC0415

        loop = self.hass.loop
        base = loop.time() + _MONOTONIC_RESOLUTION
        best: float | None = None
        best_handle: Any = None
        for handle in get_scheduled_timer_handles(loop):
            if not isinstance(handle, asyncio.TimerHandle) or handle.cancelled():
                continue
            if isinstance(getattr(handle._callback, "__self__", None), SelfMeasure):  # noqa: SLF001
                continue
            due = handle.when() - base
            if best is None or due < best:
                best, best_handle = due, handle
        return best, best_handle

    def _tick(self, step: timedelta, why: str) -> None:
        """Turn the frozen clock forward by ``step`` and count it (Issue #1745); ``why`` names what ended the step."""
        self.freezer.tick(step)
        self.clock_steps += 1
        self.simulated_seconds += step.total_seconds()
        self.step_stops[why] += 1

    def step_budget(self) -> float:
        """The most clock steps this scenario may take for the simulated time it covered."""
        return max(float(STEP_BUDGET_FLOOR), STEP_BUDGET_PER_MINUTE * self.simulated_seconds / 60.0)

    def step_report(self, top: int = 5) -> str:
        """One line: steps, simulated minutes, steps per minute, and the callbacks the clock stopped at most often."""
        minutes = self.simulated_seconds / 60.0
        rate = self.clock_steps / minutes if minutes else 0.0
        stops = ", ".join(f"{name} x{n}" for name, n in self.step_stops.most_common(top))
        return f"{self.clock_steps} clock steps over {minutes:.1f} simulated min ({rate:.1f}/min); stopped at: {stops}"

    def check_step_budget(self) -> None:
        """Fail when the driver stepped the clock more often than the budget allows (Issue #1745)."""
        if self.clock_steps > self.step_budget():
            raise ClockStepBudgetExceeded(
                f"real-HA driver clock-step budget exceeded: {self.step_report()}; budget "
                f"max({STEP_BUDGET_FLOOR}, {STEP_BUDGET_PER_MINUTE:g}/min) = {self.step_budget():.0f}. A timer that is "
                f"not a decision is making the driver stop the frozen clock (see _next_due_handle; Issue #1743 was "
                f"SelfMeasure._tick)."
            )

    async def _advance(self, span: timedelta) -> None:
        """Turn the clock forward by ``span``, stopping at each timer that comes due (1 s floor, 30 s cap)."""
        assert self.house is not None
        remaining = span
        while remaining > timedelta(0):
            step = min(MAX_STEP, remaining)
            why = "<30 s cap or end of span>"
            due, handle = self._next_due_handle()
            if due is not None:
                stop = max(timedelta(seconds=max(due, 0.0)), MIN_STEP)
                if stop < step:
                    step, why = stop, _callback_name(handle)
            self._tick(step, why)
            async_fire_time_changed(self.hass)
            await self._drain()
            remaining -= step

    async def _drain(self) -> None:
        """Let everything runnable finish, without ever blocking on the frozen clock.

        ``hass.async_block_till_done`` waits for tracked tasks, including one that is merely sleeping; on a frozen
        clock that never ends.  So: settle the loop (``quiesce``: no thread-pool job in flight, nothing ready, no
        timer due - a property of the loop, not an iteration count), and if a tracked task is still left it is a
        sleeper: move the clock a second so it can wake, up to 30 s of simulated time per drain.  Nothing here
        depends on how fast the machine is (Issue #1125).
        """
        hass = self.hass
        for _ in range(30):
            await quiesce(hass.loop)
            if not hass._tasks:
                return
            self._tick(timedelta(seconds=1), "<drain: a tracked task is sleeping>")
            async_fire_time_changed(hass)
        await quiesce(hass.loop)

    async def advance_to(self, ts: datetime) -> None:
        now = dt_util.utcnow()
        if ts > now:
            await self._advance(ts - now)
        # FakeScheduler.advance_to(ts) fires every timer due AT ts before the event at ts is fed; real HA's
        # time-change timers sit up to 0.5 s past the whole second, so fire those now, before the event.
        await self._settle()

    async def _settle(self) -> None:
        """Fire anything already due at 'now' (zero-width), repeatedly, until quiet - FakeHass's advance_to(now)."""
        assert self.house is not None
        for _ in range(10):
            due = self._next_due()
            if due is None or due > 0.5:
                break
            async_fire_time_changed(self.hass)
            await self._drain()
        await self._drain()

    async def feed(self, event: dict) -> None:
        etype = event.get("type", "")
        _SCENARIO_LOG.info(
            "EVENT[%d] %s @ %s %s",
            self._event_index,
            etype,
            dt_util.utcnow().isoformat(),
            {k: v for k, v in event.items() if k not in ("note", "time", "type")},
        )
        mode = await self._dispatch(event, etype)
        self.dispatch_modes[mode] += 1
        await self._settle()
        self._event_index += 1

    def _set_indoor(self, temp_f: float) -> None:
        """The scripted sim thermostat reports a new indoor reading (its first one when it had none)."""
        assert self.house is not None
        sim = self.hass.data["ca_dev_thermostat_sim"][self.house.sim_entry.entry_id]["thermostat_entity"]
        if sim._current_temp is None:
            sim._current_temp = float(temp_f)  # the sim's own log line formats the previous reading
        self.house.set_indoor(temp_f)

    def _report_outdoor(self, temp_f: float) -> None:
        """The outdoor sensor reports a reading.  ``force_update`` makes an unchanged reading a state change
        too, so Climate Advisor's listener sees the first reading even when it equals the sensor's initial value."""
        assert self.house is not None
        self.house.set_outdoor(temp_f)
        self.hass.states.async_set(OUTDOOR_F_SENSOR, str(float(temp_f)), force_update=True)

    def _report_humidity(self, event: dict) -> None:
        """Issue #1690: the optional ``humidity`` / ``outdoor_humidity`` (RH %) of a ``temp_update``, as FakeHass
        models them (``humidity_devices.report_scenario_humidity``): the thermostat's and the outdoor sensor's own
        humidity sensors report, and the coordinator's same-device lookup is seeded (the house registers no devices).
        Real HA stamps ``last_updated`` itself (wall clock); the outdoor sensor is written on every event already."""
        from tools.sim_harness import humidity_devices  # noqa: PLC0415

        coordinator = self.coordinator

        def _report(entity_id: str, rh: float) -> None:
            self.hass.states.async_set(entity_id, str(rh), humidity_devices.HUMIDITY_ATTRS, force_update=True)

        humidity_devices.report_scenario_humidity(coordinator, coordinator.config["climate_entity"], event, _report)

    # --------------------------------------------------------------- dispatch
    async def _dispatch(self, event: dict, etype: str) -> str:  # noqa: PLR0912, PLR0915
        assert self.house is not None
        house, hass, cfg = self.house, self.hass, self.config
        engine = self.engine
        coordinator = self.coordinator

        if etype == "temp_update":
            outdoor_f, indoor_f = event.get("outdoor_f"), event.get("indoor_f")
            # FakeHass applies both readings, then evaluates once.  Real listeners see them one at a time, so
            # whichever is written first is evaluated against the other's OLD value (a real property of two
            # separate sensors).  Outdoor first: swapping to indoor-first fixes issue-392 and breaks
            # bedtime_natvent_continuation and 2026-03-28-overnight (see the ledger entry for issue-392).
            if outdoor_f is not None:
                self._report_outdoor(float(outdoor_f))
            if indoor_f is not None:
                self._set_indoor(float(indoor_f))
            self._report_humidity(event)
            await self._drain()
            # the periodic cycle's nat-vent re-evaluation: a real production trigger the scenario models per tick
            await engine.natural_vent.check_natural_vent_conditions()
            predicted = event.get("predicted_indoor")
            if event.get("plan_cycle") and getattr(engine, "_current_classification", None) is not None:
                # Issue #1230 R6b: the plan cycle (same sequence as run_production's ``plan_cycle``): the primary engine
                # predicts, the nat-vent plan is computed from what the decisions read, the classification re-applied.
                coordinator.predictions.last_predicted_indoor = predicted or []
                await coordinator.predictions.refresh_control_prediction()
                coordinator.window_advice.compute_plan()
                plan = coordinator.window_advice.plan or {}
                await engine.apply_classification(
                    engine._current_classification,
                    predicted_indoor=coordinator.predictions.control_predicted_indoor(),
                    indoor_temp=float(indoor_f) if indoor_f is not None else None,
                    nat_vent_cutoff=plan.get("nat_vent_cutoff"),
                    nat_vent_cutoff_already_reached=bool(plan.get("nat_vent_cutoff_already_reached", False)),
                )
                return "direct-callback"
            if predicted:
                # FakeHass hands the scenario's predicted curve to these two calls; the listener has no such curve
                new_indoor = float(indoor_f) if indoor_f is not None else None
                if new_indoor is not None:
                    await engine.heat_or_cool.comfort_family_temperature_check(new_indoor, predicted_indoor=predicted)
                if getattr(engine, "_current_classification", None) is not None:
                    await engine.apply_classification(
                        engine._current_classification, predicted_indoor=predicted, indoor_temp=new_indoor
                    )
                return "direct-callback"
            return "state-write"

        if etype == "sensor_open":
            hass.states.async_set(event.get("entity", "binary_sensor.window"), "on", {})
            await self._drain()
            if event.get("seed") or event.get("seed_fresh"):
                self.notes.append(
                    "seed/seed_fresh: FakeHass sets the state silently; real HA always notifies listeners"
                )
            return "state-write"
        if etype == "sensor_close":
            hass.states.async_set(event.get("entity", "binary_sensor.window"), "off", {})
            return "state-write"
        if etype == "sensor_unavailable":
            hass.states.async_set(event.get("entity", "binary_sensor.window"), "unavailable", {})
            return "state-write"
        if etype == "external_fan_state_change":
            hass.states.async_set(event.get("entity", cfg.get("fan_entity", "fan.whf")), event.get("state", "off"), {})
            return "state-write"
        if etype == "remote_sensor_report":
            # Issue #1876 (review C1): the remote (bedroom) sensor REPORTS a value, as FakeHass's handler does
            # (run_production): a real state write in the install's unit, stamped by HA's own (time-travelled) clock,
            # so the coordinator's real sleep-sensor listener and the freshness rule see it. Before, this event type was
            # ignored on real HA and every bedroom-sensor scenario ran on the main reading there.
            if event.get("entity") and event.get("value_f") is not None:
                hass.states.async_set(
                    event["entity"],
                    str(event["value_f"]),
                    {"unit_of_measurement": event.get("unit", "\u00b0F")},
                    force_update=True,
                )
                await self._drain()
            return "state-write"
        if etype == "external_entity_state_change":
            if event.get("entity"):
                hass.states.async_set(event["entity"], event.get("state", "unknown"), event.get("attributes", {}))
            return "state-write"

        if etype == "thermostat_state_changed":
            return await self._thermostat_state_changed(event)

        if etype == "classification":
            classification = build_classification_from_event(event, cfg)
            coordinator._current_classification = classification
            coordinator.day_record.ensure(classification)
            # Issue #1393: production order -- resolve early, tell apply_classification() the bank owns the setpoint.
            coordinator.tou.resolve()
            await engine.apply_classification(
                classification,
                indoor_temp=house.thermostat.indoor_f,
                tou_bank_owns_setpoint=coordinator.tou.bank_owns_setpoint(),
            )
            await coordinator.tou.async_apply_bank()
            return "direct-callback"

        if etype in (
            "occupancy_away",
            "occupancy_home",
            "occupancy_vacation",
            "occupancy_change",
            "occupancy_change_with_override",
        ):
            if etype == "occupancy_change_with_override":
                engine._manual_override_active = True
            occ = event.get("mode", "home") if "change" in etype else etype.split("_", 1)[1]
            engine.set_occupancy_mode(occ)
            # Production's occupancy toggle writes the coordinator's mode (and regenerates the timeline) BEFORE the
            # handler runs, then runs the handler through the coordinator's occupancy-change entry
            # (``occupancy.run_handler``, Issue #1409), which lets an open time-of-use bank take the change's write.
            # Test-infrastructure change (Issue #1409, mirrors run_production._occupancy_handler): this adapter used to
            # call the engine handler directly and sync the coordinator afterwards -- a path production does not take,
            # so the #1409 single write could never be seen on Tier B. Could it hide a failure? No: the same engine
            # handler runs; the entry only sets the flag production sets, and the coordinator mode is what production
            # has at that moment.
            sync_coordinator_occupancy(coordinator, occ)
            if coordinator is not None and hasattr(coordinator, "occupancy"):
                await coordinator.occupancy.run_handler(occ)
            else:
                handler = {"away": engine.handle_occupancy_away, "vacation": engine.handle_occupancy_vacation}.get(
                    occ, engine.handle_occupancy_home
                )
                await handler()
            return "direct-callback"

        if etype == "arrival_window":
            # Issue #1981: the real action (run_production calls what it calls); no times clears the window.
            times = {key: f"{event[key]}+00:00" for key in ("earliest", "latest") if event.get(key)}
            await hass.services.async_call(
                "climate_advisor",
                "set_arrival_window" if times else "clear_arrival_window",
                {"entry_id": coordinator.config_entry.entry_id, **times},
                blocking=True,
            )
            return "real-lifecycle"

        if etype in ("bedtime", "wakeup"):
            return await self._scheduled_event(event, etype)
        if etype == "pre_cool":
            indoor_f = event.get("indoor_f")
            if indoor_f is not None:
                self._set_indoor(float(indoor_f))
                await self._drain()
            if pre_cool_timer_fired_at(coordinator, dt_util.utcnow()):
                # Issue #1420: the coordinator's own pre-cool timer fired as the clock reached the event time; that
                # is production's only pre-cool write, so the handler is not called a second time
                return "time-travel"
            await engine.handle_pre_cool(
                indoor_temp=float(indoor_f) if indoor_f is not None else None,
                nat_vent_just_closed=bool(event.get("nat_vent_just_closed", False)),
            )
            return "direct-callback"

        if etype == "economizer_check":
            outdoor_temp = float(event.get("outdoor_temp", event.get("outdoor_f", 70.0)))
            indoor_temp = event.get("indoor_temp", event.get("indoor_f"))
            if indoor_temp is not None:
                indoor_temp = float(indoor_temp)
                self._set_indoor(indoor_temp)
            self._report_outdoor(outdoor_temp)
            await self._drain()
            await engine.window_cooling.check(
                outdoor_temp, indoor_temp, bool(event.get("windows_open", False)), int(event.get("hour", -1))
            )
            return "direct-callback"

        if etype == "nat_vent_temperature_check":
            indoor_temp = float(event.get("indoor_temp", event.get("indoor_f", 70.0)))
            self._set_indoor(indoor_temp)
            await self._drain()
            await engine.natural_vent.nat_vent_temperature_check(indoor_temp, outdoor=engine._last_outdoor_temp)
            return "direct-callback"

        if etype == "reconcile_fan_on_startup":
            if event.get("outdoor_f") is not None:
                self._report_outdoor(float(event["outdoor_f"]))
            if event.get("indoor_f") is not None:
                self._set_indoor(float(event["indoor_f"]))
            await self._drain()
            await engine.fan_owner.reconcile(
                indoor=engine._get_indoor_temp_f(),
                outdoor=engine._last_outdoor_temp,
                thermostat_fan_running=bool(event.get("thermostat_fan_running", False)),
                any_sensor_open=bool(event.get("any_sensor_open", False)),
            )
            return "direct-callback"

        if etype == "startup_coalesce":
            # Issue #1309: production coalesces once per window.  If the +300 s timer's refresh already ran it,
            # this event is that same refresh (as in Tier A, Issue #1297) and does nothing.
            if not self._coalesced_by_timer:
                await coordinator._do_startup_coalesce()
            return "direct-callback"

        if etype == "fan_backstop_tick":
            is_untracked = coordinator.fan.status() == "running (untracked)"
            if coordinator.fan.should_run_backstop(is_untracked):
                st = hass.states.get(CLIMATE_ENTITY)
                fan_mode = str(st.attributes.get("fan_mode", "")) if st else ""
                action = str(st.attributes.get("hvac_action", "")).lower() if st else ""
                if action not in ("heating", "cooling"):
                    await engine.fan_owner.reconcile(
                        indoor=coordinator.readings.indoor_temp(),
                        outdoor=coordinator._last_outdoor_temp,
                        thermostat_fan_running=coordinator.fan.running_for_reconcile(
                            fan_mode_attr=fan_mode, hvac_action_attr=action
                        ),
                        any_sensor_open=coordinator.openings.any_open(),
                        trigger="backstop_30min",
                    )
            return "direct-callback"

        if etype == "activate_fan_min_runtime":
            await engine.fan_owner.start_min_runtime_cycles()
            return "direct-callback"

        if etype == "automation_toggle":
            # Issue #1507: the occupant flips the "automation" switch. The switch entity and the dashboard both call
            # switch_automation() (it first puts the plain setpoint back when an adjustment is on the thermostat, then
            # enters or leaves observe-only); the FakeHass tier calls the same entry. It used to be ignored here, so a
            # scenario's switch-off never happened on real HA.
            from custom_components.climate_advisor.coordinator import switch_automation  # noqa: PLC0415

            await switch_automation(coordinator, bool(event.get("enabled", False)))
            await self._drain()
            return "direct-callback"

        if etype == "linked_share":
            from tools.sim_harness.linked_share import apply_linked_share  # noqa: PLC0415

            apply_linked_share(coordinator, event)  # Issue #1986: what the linked zones decided for this zone
            await self._drain()
            return "direct-callback"

        if etype == "coordinator_refresh":
            await coordinator.async_refresh()
            return "real-lifecycle"

        if etype in ("cancel_override", "cancel_fan_override"):
            return await self._cancel_override(fan=etype == "cancel_fan_override")

        if etype == "simulate_restart":
            await house.restart(settle=False)
            self._quiesce()
            self._apply_injected_inputs()
            self._arm_startup_coalesce_end()  # Issue #1309: the restart's window ends at +300 s
            return "real-lifecycle"

        if etype in _NOOP_EVENTS:
            return "no-op"
        self.notes.append(f"unknown event type ignored: {etype}")
        return "no-op"

    async def _scheduled_event(self, event: dict, etype: str) -> str:
        """bedtime / wakeup: time-travel when the coordinator's own daily timer is in the event's minute, else the
        direct callback.  Issue #1420: the time is the one the coordinator scheduled (its config and defaults), so a
        scenario without ``sleep_time`` no longer gets a second bedtime call at the 22:30 default."""
        assert self.house is not None
        if daily_schedule_fires_at(self.coordinator, etype, dt_util.utcnow()):
            return "time-travel"  # the production schedule already fired as the clock reached the event time
        handler = self.engine.handle_bedtime if etype == "bedtime" else self.engine.handle_morning_wakeup
        await handler()
        return "direct-callback"

    async def _thermostat_state_changed(self, event: dict) -> str:
        """The person changes the thermostat: a real service call on the sim with a marked occupant Context."""
        assert self.house is not None
        mode = event.get("hvac_mode", "off")
        if event.get("hvac_action") is not None:
            self.notes.append("hvac_action cannot be forced on the sim thermostat (its compressor model owns it)")
        if mode in _SIM_MODES:
            await self.house.occupant_sets_thermostat(mode=mode, setpoint_f=event.get("temperature"))
        else:
            # a mode the sim does not offer (e.g. heat_cool): write the state the way a bare state change would
            self.notes.append(f"hvac_mode {mode!r} is not offered by the sim thermostat; state written directly")
            st = self.hass.states.get(CLIMATE_ENTITY)
            attrs = dict(st.attributes) if st else {}
            if event.get("temperature") is not None:
                attrs["temperature"] = event["temperature"]
            self.hass.states.async_set(CLIMATE_ENTITY, mode, attrs)
        if event.get("thermostat_fan_mode") is not None:
            await self.house.occupant_sets_fan_mode(event["thermostat_fan_mode"])
        return "service-occupant"

    async def _cancel_override(self, *, fan: bool = False) -> str:
        """The dashboard's Cancel Override / Cancel Fan Override button: the real API view, not a copy of its logic."""
        from custom_components.climate_advisor.api import (
            ClimateAdvisorCancelFanOverrideView,
            ClimateAdvisorCancelOverrideView,
        )

        request = MagicMock()
        request.app = {"hass": self.hass}
        request.query = {}
        view = ClimateAdvisorCancelFanOverrideView if fan else ClimateAdvisorCancelOverrideView
        await view().post(request)
        return "real-lifecycle"

    # ----------------------------------------------------------------- finish
    def _action_log(self) -> list[dict]:
        assert self.house is not None
        out: list[dict] = []
        for call in self.house.calls:
            if call.origin == "occupant" or call.domain == "weather":
                continue
            data = dict(call.data)
            if data.get("entity_id") == CLIMATE_ENTITY:
                data["entity_id"] = self.scenario_climate_entity
            out.append(
                {
                    "domain": call.domain,
                    "service": call.service,
                    "data": data,
                    "ts": call.at,
                    "context": call.context_id,
                }
            )
        return out

    async def finish(self) -> ProductionRunResult:
        if self._result is not None:
            return self._result
        try:
            engine_state = snapshot_engine_state(self.engine)
            engine_state["_thermostat_hvac_mode"] = self.house.thermostat.mode if self.house else None
            # Issue #1276: the same opt-in Next Action capture as FakeHassSession (shared helper), so a golden
            # that asserts the card text is judged on real HA too. Absent unless the scenario opts in.
            if self.scenario.get("capture_next_action") and self.house is not None:
                engine_state["_next_action"] = capture_next_action(self.coordinator, self.engine, self.scenario)
            result = ProductionRunResult(
                event_log=list(self.event_log),
                action_log=self._action_log(),
                engine_state=engine_state,
                callback_errors=list(self._errors.errors),
            )
        finally:
            await self.close()
        self._result = result
        return result

    def _collect_leaked_timers(self) -> None:
        """After the unload, record (and cancel) any timer Climate Advisor left armed.

        HA's autouse ``verify_cleanup`` would fail the test for it with no way to ledger the finding, so the
        adapter turns it into data: ``leaked_timers`` is part of the run result's verdict (assertion index -2),
        and the timer is cancelled so the harness itself stays clean.
        """
        for handle in list(get_scheduled_timer_handles(self.hass.loop)):
            if not isinstance(handle, asyncio.TimerHandle) or handle.cancelled():
                continue
            text = f"{handle!r} {handle._args!r}"
            if _is_climate_advisor_timer(text):
                self.leaked_timers.append(text[:300])
                handle.cancel()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._close_world()
        finally:
            # Issue #1745: after the teardown (so the world is always cleaned up), and never over an error already
            # propagating (that error is the finding; the step report would only bury it).
            if sys.exc_info()[0] is None:
                self.check_step_budget()

    async def _close_world(self) -> None:
        self._drop_coalesce_recheck()
        logging.getLogger("custom_components.climate_advisor").removeHandler(self._errors)
        if self.house is not None:
            await self.house.close()
            self._collect_leaked_timers()
        for p in (self._pre_cool_patch, self._patch):
            if p is not None:
                with contextlib.suppress(RuntimeError):
                    p.stop()


async def async_drive_scenario(session: RealHASession, scenario: dict) -> ProductionRunResult:
    """The shared scenario loop (``session.drive_scenario``) for an async world: advance to each event, feed it."""
    try:
        await session.start()
        for event in sorted_events(scenario):
            await session.advance_to(parse_event_time(event.get("time", ""), session.now()))
            await session.feed(event)
        return await session.finish()
    finally:
        await session.close()
