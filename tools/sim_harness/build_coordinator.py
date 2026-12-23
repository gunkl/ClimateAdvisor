"""build_coordinator — construct a headless ClimateAdvisorCoordinator (Issue #474).

``build_headless_coordinator()`` is the coordinator-level counterpart to
``build_engine.build_headless_engine()``. It installs HA stubs, imports
``ClimateAdvisorCoordinator``, wires up ``FakeHass`` (with real state-change
dispatch — see ``fake_hass.py``) and ``FakeScheduler`` (with the
coordinator-namespace patches added in ``fake_scheduler.py``), and replicates
``__init__.py``'s exact startup sequence so the constructed coordinator is
production-equivalent, not a hand-approximation.

The coordinator constructs its own internal ``AutomationEngine`` — this
function does NOT also call ``build_headless_engine()``. A coordinator
scenario gets its engine via ``coordinator.automation_engine``.

Returned tuple: ``(coordinator, fake_hass, scheduler, event_log)``

  - ``coordinator`` — the live ``ClimateAdvisorCoordinator`` instance
  - ``fake_hass``   — ``FakeHass``; read ``fake_hass.action_log`` for service
                      calls, use ``fake_hass.states.async_set(...)`` to
                      inject a state change that reaches real coordinator
                      listeners (e.g. ``_async_thermostat_changed``)
  - ``scheduler``   — ``FakeScheduler``; call ``scheduler.advance_to/by(...)``
                      inside the ``scheduler.installed()`` context manager
  - ``event_log``   — ``list[tuple[str, dict, datetime]]``; appended by
                      ``coordinator.automation_engine._emit_event_callback``
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
import weakref
from datetime import UTC, datetime
from typing import Any

from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_engine import _DEFAULT_CONFIG, scenario_fan_modes
from tools.sim_harness.fake_hass import FakeHass, FakeState, configure_thermostat_action
from tools.sim_harness.fake_scheduler import FakeScheduler
from tools.sim_harness.ha_stubs import EVENT_HOMEASSISTANT_STARTED, install_ha_stubs

# Issue #1518: every headless coordinator built without a config_dir gets its own temp folder. The unit tier, the
# Tier-A goldens and the nightly harness build thousands per run, so each folder is removed when the FakeHass it
# belongs to is released (or the process exits), and folders left by a killed run are swept once per process.
_SIM_TMP_PREFIXES = ("ca_sim_coordinator_", "ca_sim_multi_zone_")
_SIM_TMP_STALE_S = 6 * 3600
_swept_stale_sim_dirs = False


def _sweep_stale_sim_dirs() -> None:
    """Remove this harness's own temp folders older than _SIM_TMP_STALE_S (left by a killed run). Once per process."""
    global _swept_stale_sim_dirs
    if _swept_stale_sim_dirs:
        return
    _swept_stale_sim_dirs = True
    now = time.time()
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        entries = list(os.scandir(tempfile.gettempdir()))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.name.startswith(_SIM_TMP_PREFIXES) or not entry.is_dir(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            if (uid is None or st.st_uid == uid) and now - st.st_mtime > _SIM_TMP_STALE_S:
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            continue


_owned_sim_dirs: dict[str, Any] = {}


def _owned_sim_dir(prefix: str, owner: Any) -> str:
    """A fresh temp config_dir that is deleted when ``owner`` is garbage-collected or the process exits."""
    _sweep_stale_sim_dirs()
    path = tempfile.mkdtemp(prefix=prefix)
    _owned_sim_dirs[path] = weakref.finalize(owner, shutil.rmtree, path, True)
    return path


def cleanup_owned_sim_dirs() -> int:
    """Remove every temp config_dir this process created that is still on disk; returns how many were removed.

    The test session calls this at its end (tests/conftest.py pytest_sessionfinish) as a backstop to the at-exit
    finalizers; the stale sweep catches anything a killed run still leaves.
    """
    removed = 0
    for path, fin in list(_owned_sim_dirs.items()):
        if fin.alive:
            fin()
            removed += 1
        _owned_sim_dirs.pop(path, None)
    return removed


def build_headless_coordinator(
    config: dict[str, Any] | None = None,
    *,
    climate_entity: str = "climate.test_thermostat",
    climate_state: str = "off",
    climate_attributes: dict[str, Any] | None = None,
    start_time: datetime | None = None,
    config_dir: str | None = None,
    skip_startup_coalesce: bool = False,
) -> tuple[Any, FakeHass, FakeScheduler, list[tuple[str, dict, datetime | None]]]:
    """Build and return a headless ClimateAdvisorCoordinator.

    Args:
        config: Runtime config dict.  Merged over ``_DEFAULT_CONFIG`` (the
                same defaults ``build_headless_engine`` uses); pass only the
                keys you want to differ.
        climate_entity: Entity ID for the climate device.
        climate_state: Initial thermostat state string.
        climate_attributes: Initial thermostat attributes dict.
        start_time: Virtual clock start time.  Defaults to 2024-01-15 08:00 UTC.
        config_dir: Directory for StatePersistence/ChartStateLog/LearningEngine
                    file I/O.  Defaults to a fresh ``tempfile.mkdtemp()`` so
                    scenario runs never read stale state left by a prior run
                    (each coordinator gets an isolated directory, matching the
                    ``tmp_path`` fixture pattern already used by
                    ``test_occupancy.py`` etc.). A folder the harness creates is
                    removed again (Issue #1518); a caller's folder is never touched.
        skip_startup_coalesce: When True, clears ``_startup_coalesce_active``
            right after construction. **Default False is the honest default**
            — a freshly built coordinator genuinely has this 5-minute
            post-restart override-detection suppression window active, same
            as real production, and `_async_thermostat_changed` early-returns
            before reaching ANY override-detection guard while it's set. A
            scenario testing steady-state override detection (not
            startup/restart behavior itself) must set this True or every
            dispatched event will vacuously pass through the early-return
            without exercising the guard it's meant to test — this is
            EXACTLY the bug found and fixed for the #474 proving slice
            (`away_setpoint_change_not_override`). Scenarios that are
            specifically ABOUT startup/restart/coalescing behavior (e.g. a
            future migration of `grace_timer_expired_on_restart`) must leave
            this False to exercise the real suppression window. With False,
            the window also ENDS as in production: 300 s after the start the
            real ``_do_startup_coalesce()`` runs behind production's gate
            (``arm_startup_coalesce_end``, Issue #1297).

    Returns:
        ``(coordinator, fake_hass, scheduler, event_log)``
    """
    # 1. Install HA stubs — idempotent, safe to call multiple times
    install_ha_stubs()

    # 2. Import ClimateAdvisorCoordinator AFTER stubs are installed.
    #
    #    Issue #497 follow-up: some test files (test_occupancy.py) temporarily
    #    swap homeassistant.helpers.update_coordinator.DataUpdateCoordinator for
    #    a minimal stand-in — missing real methods like
    #    async_config_entry_first_refresh — to force-reimport the coordinator
    #    module for their own narrow purposes, and never restore it. Because
    #    Python binds a class's bases at class-statement time (not on later
    #    attribute lookup), once that's happened for this process,
    #    ClimateAdvisorCoordinator stays bound to the crippled stand-in for
    #    the rest of the session — install_ha_stubs() resetting the attribute
    #    above doesn't retroactively change it.
    #
    #    Deliberately NOT fixed by deleting/reimporting the coordinator module
    #    here: other test files (test_thermal_predictions.py) hold module-level
    #    references to functions from this module captured at collection time
    #    and patch it by string path at test-run time — forcing a second
    #    reimport mid-session makes those two resolve to different module
    #    objects and silently breaks their patches (found via full-suite run
    #    after trying that approach). Patch the specific missing method
    #    directly onto the class instead — additive only, doesn't touch
    #    sys.modules identity, so no other test's cached references shift.
    from custom_components.climate_advisor.coordinator import (  # noqa: PLC0415
        ClimateAdvisorCoordinator,
    )

    # coordinator.py's __init__ calls super().__init__(hass, _LOGGER, name=...,
    # update_interval=...) — that resolves via the base bound at class-statement
    # time, not a name lookup fixed up by patching individual methods. If the
    # base is the crippled stand-in, super().__init__() never sets self.data/
    # self.last_update_success either (confirmed: patching just the two async
    # methods alone still left self.data missing at runtime). __bases__
    # reassignment is layout-compatible here — both candidates are plain
    # single-inheritance-from-object classes with no __slots__ — so this fixes
    # __init__ and every other inherited method in one place instead of
    # patching methods one at a time as gaps are discovered.
    from tools.sim_harness.ha_stubs import _MockDataUpdateCoordinator  # noqa: PLC0415

    if not issubclass(ClimateAdvisorCoordinator, _MockDataUpdateCoordinator):
        ClimateAdvisorCoordinator.__bases__ = (_MockDataUpdateCoordinator,)

    # 3. Build merged config (same defaults as the engine harness)
    merged_config: dict[str, Any] = {**_DEFAULT_CONFIG}
    merged_config["climate_entity"] = climate_entity
    if config:
        merged_config.update(config)

    # 4. Virtual clock + FakeHass
    if start_time is None:
        start_time = datetime(2024, 1, 15, 8, 0, 0, tzinfo=UTC)

    scheduler = FakeScheduler(start=start_time)
    fake_hass = FakeHass(clock_fn=scheduler.now)
    fake_hass.set_scheduler(scheduler)

    # Isolated config_dir — see docstring. A folder the harness creates is removed with fake_hass (Issue #1518).
    fake_hass.config.config_dir = config_dir or _owned_sim_dir("ca_sim_coordinator_", fake_hass)

    # 5. Seed initial climate entity state (mirrors build_engine's defaults —
    #    a dual-setpoint thermostat, the most capable real-world unit).
    _default_hvac_modes = merged_config.get(
        "thermostat_hvac_modes",
        ["off", "heat", "cool", "heat_cool"],
    )
    _default_features = int(
        merged_config.get("thermostat_supported_features", 2)  # TARGET_TEMP_RANGE
    )
    attrs = {
        "fan_mode": "auto",
        # Issue #968/#1556: the same scenario vocabulary as build_engine.py (it was hardcoded here before, so a
        # coordinator scenario could never exercise a vendor fan vocabulary).
        "fan_modes": scenario_fan_modes(merged_config),
        "hvac_modes": _default_hvac_modes,
        "supported_features": _default_features,
    }
    if climate_attributes:
        attrs.update(climate_attributes)
    fake_hass.states.set(climate_entity, FakeState(state=climate_state, attributes=attrs))
    seed_schedule_helpers(fake_hass, merged_config.pop("sim_schedules", None))
    # Owner decision 2026-11-13 ("Sims report hvac_action", #1537/#1539): the thermostat reports hvac_action from its
    # own loop before Climate Advisor first reads it; config "thermostat_reports_hvac_action": false opts out.
    configure_thermostat_action(fake_hass, climate_entity, merged_config)

    # 6. Event log — shared list the engine's callback appends to (same shape
    #    as build_headless_engine's event_log).
    event_log: list[tuple[str, dict, datetime | None]] = []

    def _emit_event(event_type: str, payload: dict) -> None:
        ts: datetime | None = None
        with contextlib.suppress(Exception):
            ts = scheduler.now()
        event_log.append((event_type, payload, ts))

    # 7. Construct the real coordinator. __init__ never touches async_track_*/
    #    hass.bus (confirmed: already exercised against a bare MagicMock hass
    #    in test_occupancy.py, test_weather_bias.py, test_learning_toggle.py)
    #    — only hass.config.config_dir, set above.
    coordinator = ClimateAdvisorCoordinator(fake_hass, merged_config)

    # 7b. Issue #481 / Issue #666: coordinator-originated events (e.g.
    #     _emit_incident()'s incident_detected, occupancy_transition/
    #     rapid_override_after_automation from _detect_and_emit_incidents()) call
    #     self._emit_event() DIRECTLY — a bound coordinator method — while
    #     engine-originated events reach the identical coordinator._emit_event()
    #     only via automation_engine._emit_event_callback. In real production both
    #     paths funnel into the same method (coordinator.py wires
    #     automation_engine._emit_event_callback = self._emit_event), which is also
    #     where the coordinator's event-driven side effects (event log, promise
    #     journal, incident hooks) run. (It once also fed the shadow FSM trackers
    #     via _feed_lifecycle_fsms_from_event(), deleted in Issue #1152.)
    #
    #     Issue #666: this used to point automation_engine._emit_event_callback at
    #     a bare local function that only appended to the flat scenario event_log,
    #     bypassing coordinator._emit_event (and therefore its
    #     event-driven side effects, then including the FSM feed) entirely for every engine-originated
    #     event. The accompanying comment claimed this was "purely additive" and
    #     "does not change what any existing event type is captured as" — false:
    #     it silently dropped the FSM-feed side effect for the whole coordinator-
    #     level Tier A suite, which is exactly why #647 (a real fix to this event-
    #     feed wiring) could ship with green tests and still leave the live bug
    #     class (#613/#633/#637/#647) unresolved — no test in this harness could
    #     ever have caught a regression there. Fix: wrap the REAL
    #     coordinator._emit_event once, point automation_engine._emit_event_callback
    #     at the wrapped version (mirroring production's own wiring exactly), and
    #     have the wrapper append to the flat event_log as an additional step, not
    #     a replacement one.
    _coordinator_emit_event = coordinator._emit_event

    def _emit_event_and_capture(event_type: str, data: dict) -> None:
        _coordinator_emit_event(event_type, data)
        _emit_event(event_type, data)

    coordinator._emit_event = _emit_event_and_capture
    coordinator.automation_engine._emit_event_callback = _emit_event_and_capture

    # 8. Replicate __init__.py's exact startup sequence (__init__.py:396-405):
    #      coordinator = ClimateAdvisorCoordinator(hass, dict(entry.data))
    #      await coordinator.async_restore_state()
    #      await coordinator.async_setup()
    #      await coordinator.async_config_entry_first_refresh()
    #
    #    Critical: async_setup() calls async_track_time_change/_state_change_event/
    #    _time_interval/_point_in_time and async_call_later directly — these
    #    resolve to coordinator.py's *module-level* names, which are plain
    #    MagicMock attributes (from ha_stubs.py's mocked homeassistant.helpers.event
    #    module) unless scheduler.installed()'s patches are active. Registering
    #    listeners against an unpatched MagicMock would silently no-op — the
    #    listener would never reach FakeHass's registry, and dispatch fidelity
    #    (the entire point of this harness) would be lost. So the startup
    #    sequence must run inside its own installed() context. Event dispatch
    #    after construction (scenario events, scheduler.advance_to) needs its
    #    own separate `with scheduler.installed():` block from the caller —
    #    same two-phase pattern run_production.py already uses for the engine.
    with scheduler.installed():
        run_coro(coordinator.async_restore_state())
        run_coro(coordinator.async_setup())
        run_coro(coordinator.async_config_entry_first_refresh())
        # Issue #1389: real HA fires EVENT_HOMEASSISTANT_STARTED once bootstrap finishes, after the integrations
        # set up; the coordinator starts the unreadable-door/window-sensor grace there. Scenario entities are
        # readable from t0, so bootstrap finishes at t0 (the grace runs from setup, as before this issue).
        # FakeHass.is_running stays False: setup-time readers take it as "set up during bootstrap".
        fake_hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        # Settle any fire-and-forget hass.async_create_task() calls AND any
        # heap entries (async_call_later) they schedule, before leaving the
        # patched context — see run_production.py's matching fix for why a
        # bare _drain_tasks() call is insufficient (Issue #476).
        scheduler.advance_to(scheduler.now())

    if skip_startup_coalesce:
        coordinator._startup_coalesce_active = False
    else:
        # Issue #1297: the window this start-up opened must also END at +300 s, as in production
        # (the same helper simulate_restart uses, Issue #1291). Before, nothing ended it unless a
        # scenario dispatched an explicit startup_coalesce event, so every later occupant
        # thermostat change was ignored as start-up noise for the whole run.
        arm_startup_coalesce_end(coordinator, scheduler)

    return coordinator, fake_hass, scheduler, event_log


def seed_schedule_helpers(fake_hass: FakeHass, plans: dict[str, dict[str, list[dict[str, str]]]] | None) -> None:
    """Issues #2004 / #2008: Home Assistant schedule helpers a scenario defines (config ``sim_schedules``).

    ``{"schedule.office": {"tuesday": [{"from": "09:00:00", "to": "12:00:00"}]}}`` answers ``schedule.get_schedule``
    with that week, as Home Assistant does. The helper starts "off"; the scenario turns it on and off itself with
    ``external_entity_state_change`` events at the same times.
    """
    if not plans:
        return
    for entity_id in plans:
        fake_hass.states.set(entity_id, FakeState(state="off", attributes={}))

    def _get_schedule(call: Any) -> dict[str, Any]:
        asked = call.data["entity_id"]
        return {e: plans[e] for e in ([asked] if isinstance(asked, str) else asked) if e in plans}

    fake_hass.services.async_register("schedule", "get_schedule", _get_schedule)


def arm_startup_coalesce_end(coordinator: Any, scheduler: FakeScheduler) -> None:
    """Arm the end of a start-up coalescing window (Issue #1291 restart, Issue #1297 initial start).

    Production (``coordinator.async_setup``) sets ``_startup_coalesce_expiry`` to now + 300 s and
    arms ``async_call_later(300)``. That timer sets ``_startup_timer_fired`` and requests a
    refresh; the refresh runs ``_do_startup_coalesce()`` when
    ``_startup_timer_fired and _startup_coalesce_active and _current_classification``, and that
    method clears ``_startup_coalesce_active`` ("Startup coalescing complete"). It also
    re-applies the plan, so a thermostat change made inside the window is overwritten (owner
    decision #1235). The harness has no weather forecast, and before Issue #1337 that gate sat inside the
    refresh's ``if forecast:`` block, so a harness refresh never reached it (production's no-forecast
    refresh now runs it too, so production's own timer is cancelled below and this helper owns the end). The timer
    callback below does what the timer does, then evaluates the same gate and calls the REAL
    ``_do_startup_coalesce()``. If no classification exists yet, production waits for the
    next periodic refresh (every 30 min, ``update_interval``) and so does this: it re-checks
    1800 s later.

    Coalescing runs at most once per window, as in production. A scenario's explicit
    ``startup_coalesce`` event that already ended the window makes the gate false, and once
    this timer has run it, ``_sim_startup_coalesce_done_by_timer`` makes the explicit event a
    no-op (``run_production._dispatch_event``). That covers the tie: an explicit event at
    exactly +300 s is dispatched after the scheduler fired every timer due by then, so the
    timer's coalesce is the one that runs, and the event is the same production refresh.

    Used for the coordinator's initial start (``build_headless_coordinator`` with
    ``skip_startup_coalesce=False``) and for every ``simulate_restart``. A second start cancels
    the previous start's pending timer, as unloading the old instance does in production
    (Issue #1102).
    """
    from datetime import timedelta  # noqa: PLC0415

    from custom_components.climate_advisor.const import STARTUP_COALESCE_SECONDS  # noqa: PLC0415

    previous = getattr(coordinator, "_sim_restart_coalesce_cancel", None)
    if previous is not None:
        previous()
    # Issue #1337: production's own +300 s timer (async_setup) now coalesces through its refresh even without a
    # forecast, which the harness never has. This helper owns the window's end, so that timer is cancelled: at a
    # simulated restart it belongs to the old instance (production cancels it on unload), and at the initial start it
    # would only repeat the coalesce below.
    production_timer = getattr(coordinator, "_startup_coalesce_timer_cancel", None)
    if production_timer is not None:
        production_timer()
        coordinator._startup_coalesce_timer_cancel = None
    # Real __init__ defaults for a fresh instance, then async_setup's expiry stamp.
    coordinator._startup_timer_fired = False
    coordinator._sim_startup_coalesce_done_by_timer = False
    coordinator._startup_coalesce_expiry = (scheduler.now() + timedelta(seconds=STARTUP_COALESCE_SECONDS)).isoformat()

    async def _refresh_cycle_gate() -> None:
        if getattr(coordinator, "_shut_down", False) is True:
            return  # Issue #1317: an unloaded instance never coalesces (production cancels its timer on unload)
        if not coordinator._startup_coalesce_active:
            return
        if coordinator._current_classification:
            coordinator._sim_startup_coalesce_done_by_timer = True
            await coordinator._do_startup_coalesce()
            return
        coordinator._sim_restart_coalesce_cancel = scheduler._schedule(1800, _on_refresh_cycle)

    def _on_refresh_cycle(_now: Any) -> Any:
        return _refresh_cycle_gate()

    def _on_startup_coalesce_timer(_now: Any) -> Any:
        coordinator._startup_timer_fired = True
        return _refresh_cycle_gate()

    coordinator._sim_restart_coalesce_cancel = scheduler._schedule(STARTUP_COALESCE_SECONDS, _on_startup_coalesce_timer)


def build_headless_multi_zone(
    zone_count: int = 2,
    *,
    configs: list[dict[str, Any]] | None = None,
    start_time: datetime | None = None,
    config_dir: str | None = None,
) -> tuple[dict[str, Any], FakeHass, FakeScheduler]:
    """Build ``zone_count`` real config entries against ONE shared FakeHass.

    Issue #796 (docs/multi-zone-spec.md, "Testing Without Multi-Zone
    Hardware"): unlike ``build_headless_coordinator()`` above, which
    constructs ``ClimateAdvisorCoordinator`` directly and never touches
    ``async_setup_entry()``/``async_unload_entry()`` at all, this function
    drives the REAL ``custom_components.climate_advisor.async_setup_entry()``
    once per zone against a shared ``hass`` — exercising service
    registration, panel registration, and ``entry.runtime_data`` population
    exactly as production does. This is the only harness path that can
    regression-test Gaps 5/6/8/9 (all of which live inside
    ``async_setup_entry()``/``async_unload_entry()``, code the single-zone
    harness never executes). ``build_headless_coordinator()`` itself is left
    untouched — single-zone tests keep the fast, direct-construction path.

    Args:
        zone_count: Number of zones (config entries) to set up. Ignored if
            ``configs`` is given (its length wins).
        configs: Optional list of per-zone config overrides, one dict per
            zone, each merged over ``_DEFAULT_CONFIG`` the same way
            ``build_headless_coordinator`` does. Each dict may set
            ``climate_entity``, ``zone_title``, and any other runtime config
            key. When omitted, ``zone_count`` zones are generated with
            distinct synthetic entity ids (``climate.zone_a_thermostat``,
            ``climate.zone_b_thermostat``, ...) and titles ("Zone A", "Zone
            B", ...).
        start_time: Shared virtual clock start time for all zones.
        config_dir: Shared StatePersistence/ChartStateLog/LearningEngine
            directory. Defaults to a fresh ``tempfile.mkdtemp()`` (removed again, Issue #1518) — **shared
            across zones on purpose**, since each zone's persistence
            filenames are expected to be entry-scoped in production (that
            expectation is exactly what a ``teardown_cleanup``/
            ``cross_zone_isolation`` scenario would catch if violated); pass
            distinct directories explicitly if a scenario wants to rule out
            file-path collision as a variable.

    Returns:
        ``(zones, fake_hass, scheduler)`` where ``zones`` is
        ``{zone_label: {"coordinator": ..., "entry": ConfigEntry, "climate_entity": str}}``
        in setup order. Each coordinator's own ``coordinator._event_log`` is
        the per-zone event log (Issue #236 single-engine doctrine — read it
        directly, there is no separate flat log for this harness function).
    """
    install_ha_stubs()

    from custom_components.climate_advisor.coordinator import (  # noqa: PLC0415
        ClimateAdvisorCoordinator,
    )
    from tools.sim_harness.ha_stubs import ConfigEntry, _MockDataUpdateCoordinator  # noqa: PLC0415

    # Same __bases__ guard as build_headless_coordinator() — see that
    # function's comment for the full explanation (Issue #497 follow-up).
    if not issubclass(ClimateAdvisorCoordinator, _MockDataUpdateCoordinator):
        ClimateAdvisorCoordinator.__bases__ = (_MockDataUpdateCoordinator,)

    if configs is None:
        _labels = [chr(ord("a") + i) for i in range(zone_count)]
        configs = [
            {
                "climate_entity": f"climate.zone_{label}_thermostat",
                "zone_title": f"Zone {label.upper()}",
            }
            for label in _labels
        ]

    if start_time is None:
        start_time = datetime(2024, 1, 15, 8, 0, 0, tzinfo=UTC)
    scheduler = FakeScheduler(start=start_time)
    fake_hass = FakeHass(clock_fn=scheduler.now)
    fake_hass.set_scheduler(scheduler)
    fake_hass.config.config_dir = config_dir or _owned_sim_dir("ca_sim_multi_zone_", fake_hass)  # Issue #1518

    zones: dict[str, Any] = {}

    with scheduler.installed():
        for index, zone_config in enumerate(configs):
            zone_config = dict(zone_config)
            climate_entity = zone_config.pop("climate_entity", f"climate.zone_{index}_thermostat")
            zone_title = zone_config.pop("zone_title", f"Zone {index}")
            zone_label = zone_config.pop("zone_label", None) or f"zone_{index}"

            merged_config: dict[str, Any] = {**_DEFAULT_CONFIG, **zone_config}
            merged_config["climate_entity"] = climate_entity

            # Seed this zone's thermostat state on the SHARED fake_hass —
            # mirrors build_headless_coordinator's defaults (dual-setpoint,
            # the most capable real-world unit).
            _default_hvac_modes = merged_config.get(
                "thermostat_hvac_modes",
                ["off", "heat", "cool", "heat_cool"],
            )
            _default_features = int(merged_config.get("thermostat_supported_features", 2))
            fake_hass.states.set(
                climate_entity,
                FakeState(
                    state="off",
                    attributes={
                        "fan_mode": "auto",
                        "hvac_modes": _default_hvac_modes,
                        "supported_features": _default_features,
                    },
                ),
            )
            # Issue #1539 (mirror of #1537, owner decision 2026-11-13 "Sims report hvac_action"): each zone's
            # thermostat reports hvac_action from its own loop, with the same opt-out as FakeHassSession.
            configure_thermostat_action(fake_hass, climate_entity, merged_config)

            entry = ConfigEntry(entry_id=f"{zone_label}_entry", data=merged_config, title=zone_title)
            # Real HA registers the entry in its config-entries registry
            # BEFORE calling async_setup_entry() — mirror that ordering so
            # async_entries(DOMAIN) (read by repairs.py and diagnostics.py's
            # entry_setup_order field) sees every already-set-up zone plus
            # itself, matching production's actual sequencing.
            fake_hass.config_entries.register_entry(entry)

            coordinator = setup_entry_like_ha(fake_hass, scheduler, entry)
            zones[zone_label] = {
                "coordinator": coordinator,
                "entry": entry,
                "climate_entity": climate_entity,
            }

    return zones, fake_hass, scheduler


def setup_entry_like_ha(fake_hass: FakeHass, scheduler: FakeScheduler, entry: Any) -> Any:
    """Run the REAL async_setup_entry() for ``entry`` as HA does; return its coordinator.

    Must be called inside ``scheduler.installed()``. Issue #1102: real HA's
    ConfigEntry.async_setup sets the current_entry ContextVar around
    async_setup_entry(); the coordinator reads it and registers async_shutdown on
    the entry's on_unload list. Also used to set an entry up again after an unload
    (a reload), against the same FakeHass and config_dir.
    """
    from custom_components.climate_advisor import async_setup, async_setup_entry  # noqa: PLC0415
    from tools.sim_harness.ha_stubs import ConfigEntryState, _current_entry  # noqa: PLC0415

    # Issue #1637: real HA runs the integration's async_setup() once, before its first entry sets up (it registers
    # the five services, for the life of HA). Mirror that once per FakeHass, so a reload does not re-run it.
    if not fake_hass.data.get("_ca_component_setup"):
        run_coro(async_setup(fake_hass, {}))
        fake_hass.data["_ca_component_setup"] = True

    # Issue #1639: HA's ConfigEntry.async_setup moves the entry to SETUP_IN_PROGRESS, then LOADED on success (only a
    # LOADED entry is a zone to zone_registry) or SETUP_ERROR when setup raised.
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    token = _current_entry.set(entry)
    try:
        run_coro(async_setup_entry(fake_hass, entry))
    except BaseException:
        entry.state = ConfigEntryState.SETUP_ERROR
        raise
    finally:
        _current_entry.reset(token)
    entry.state = ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    # Issue #1317: the start-up window this set-up opened must also END at +300 s, as in production
    # (the multi-zone/reload mirror of #1291/#1297/#1309). The real 300 s timer fired, but before #1337 its refresh
    # found no forecast, so the gate inside ``if forecast:`` was never reached and every later occupant
    # thermostat change in this zone was ignored as start-up noise. Its cancel joins the instance's own
    # _unsub_listeners, where production keeps its 300 s timer handle, so shutdown/unload releases both
    # (Issue #1102).
    arm_startup_coalesce_end(coordinator, scheduler)
    coordinator._unsub_listeners.append(lambda: _cancel_startup_coalesce_end(coordinator))
    # Settle any fire-and-forget hass.async_create_task() calls / scheduled callbacks
    # queued during setup — same reasoning as build_headless_coordinator's
    # post-startup scheduler.advance_to.
    scheduler.advance_to(scheduler.now())
    return coordinator


def _cancel_startup_coalesce_end(coordinator: Any) -> None:
    """Cancel a pending ``arm_startup_coalesce_end`` timer (entry unload, Issue #1317)."""
    cancel = getattr(coordinator, "_sim_restart_coalesce_cancel", None)
    if cancel is not None:
        cancel()
        coordinator._sim_restart_coalesce_cancel = None


async def async_unload_entry_like_ha(fake_hass: FakeHass, entry: Any) -> bool:
    """Unload ``entry`` the way HA's ConfigEntry.async_unload does (Issue #1102).

    HA calls the integration's ``async_unload_entry()`` and, if it returns True, runs
    the entry's on_unload callbacks LIFO — including the coordinator's own
    ``async_shutdown`` (registered by DataUpdateCoordinator), i.e. a SECOND shutdown.
    Calling ``async_unload_entry()`` alone (the older harness path) skips that second
    call, so a bug that only shows on it (N4: the lost fan-off grace) could not be seen.
    """
    from custom_components.climate_advisor import async_unload_entry  # noqa: PLC0415
    from tools.sim_harness.ha_stubs import ConfigEntryState  # noqa: PLC0415

    # Issue #1639: HA's state moves and its runtime_data drop, so an unloaded zone is gone from zone_registry and no
    # stale coordinator is left on the entry (homeassistant/config_entries.py ConfigEntry.async_unload).
    entry.state = ConfigEntryState.UNLOAD_IN_PROGRESS
    ok = await async_unload_entry(fake_hass, entry)
    if ok:
        await entry.async_process_on_unload(fake_hass)
        if hasattr(entry, "runtime_data"):
            del entry.runtime_data
        entry.state = ConfigEntryState.NOT_LOADED
    else:
        entry.state = ConfigEntryState.FAILED_UNLOAD
    return ok
