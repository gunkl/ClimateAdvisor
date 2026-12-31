"""Tests for Issue #403/#413: restart-cause diagnostics.

Covers:
- _persist_shutdown_diagnostics() (shared helper) persists clean_shutdown/
  last_shutdown_version/user_initiated_restart via learning.save_state(), called from
  both async_shutdown() and the EVENT_HOMEASSISTANT_STOP listener.
- async_restore_state() logs version, classifies restart cause
  (version_changed / user_restart / unknown), emits the cause on the
  system_restarted event (plus old/new version for version_changed), and
  resets clean_shutdown in memory afterward.
- The EVENT_CALL_SERVICE listener sets _user_initiated_shutdown only for
  homeassistant.restart/stop service calls.
- The EVENT_HOMEASSISTANT_STOP listener persists shutdown diagnostics even when
  async_unload_entry()/async_shutdown() never runs (Issue #413 regression — a real HA
  restart/deploy does NOT call async_unload_entry, so relying solely on async_shutdown()
  left every real restart classified as "unknown").
- LearningState persists and defensively validates the three new fields.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import types
from unittest.mock import AsyncMock, MagicMock

# ── HA module stubs (must happen before importing climate_advisor) ──
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.climate_advisor.automation import _refuse_if_shut_down  # noqa: E402
from custom_components.climate_advisor.chart_live import ChartLive
from custom_components.climate_advisor.const import VERSION  # noqa: E402
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: E402
from custom_components.climate_advisor.learning import LearningEngine, LearningState  # noqa: E402
from custom_components.climate_advisor.predictions_live import PredictionsLive

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_coord_stub():
    """Build a minimal coordinator-like object with real async_shutdown/async_restore_state bound."""
    coord = MagicMock()
    coord.hass = MagicMock()
    coord.hass.services = MagicMock()
    coord.hass.services.async_call = AsyncMock()

    def _consume_coroutine(coro):
        coro.close()

    coord.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
    coord.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    # Issue #812: async_restore_state()/_persist_shutdown_diagnostics() route
    # executor offload through coordinator._executor_job() (zone-tags the
    # target callable before handing it to hass.async_add_executor_job()).
    # `coord` here is a bare MagicMock, not a real coordinator instance, so
    # this needs its own explicit stub matching the hass-level one above.
    coord._executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    coord.async_load_investigation_reports = AsyncMock()  # Issue #1415: restore awaits the per-zone loader

    coord.config = {"climate_entity": "climate.thermostat"}
    coord._unsub_listeners = []
    coord._door_open_timers = {}
    coord._door_open_timer_expiry = {}
    coord._user_initiated_shutdown = False

    coord.learning = MagicMock()
    coord.learning._state = LearningState()
    coord.learning.save_state = MagicMock()
    coord.learning.load_state = MagicMock()

    coord.automation_engine = MagicMock()
    coord.automation_engine._natural_vent_active = False
    coord.automation_engine._fan_override_active = False
    coord.automation_engine.cleanup = MagicMock()

    coord.day_record.flush_hvac_runtime = MagicMock()
    coord._cancel_occupancy_away_timer = MagicMock()
    coord._unsubscribe_door_window_listeners = MagicMock()
    coord._async_save_state = AsyncMock()
    coord._flush_prediction_files = AsyncMock()  # Issue #1230 R1: the v4 shadow flush is awaited at unload
    coord._release_command_adjustments = AsyncMock()  # review FINAL-B F1: the unload's plain-setpoint release
    coord.cycles.async_load = AsyncMock()  # Issue #1512: the stored heat/cool cycles
    coord.v4.async_load = AsyncMock()  # Issue #1230: the v4 archive and model
    coord.emitter.async_load = AsyncMock()  # Issue #1775: the radiator / underfloor files
    coord.predictions = PredictionsLive(coord)  # no files: nothing to read
    coord.weather.async_load = AsyncMock()  # Issue #1230: the forecast archive
    coord.cycles.persist = AsyncMock()  # Issue #1512: the open heat/cool cycle is closed and saved at unload

    coord.observations._rejection_log = {}
    coord._state_persistence = MagicMock()
    # Minimal same-day persisted state so async_restore_state() reaches the
    # restart-cause classification block (it returns early on falsy/other-day state).
    today_str = dt_util.now().strftime("%Y-%m-%d")
    coord._state_persistence.load = MagicMock(
        return_value={
            "date": today_str,
            "last_saved": today_str,
            "classification": None,
            "temp_history": {"outdoor": [], "indoor": []},
            "today_record": None,
            "briefing_state": {},
            "automation_state": {},
            "automation_enabled": True,
            "occupancy_mode": "home",
            "occupancy_away_since": None,
            "ai_stats": {},
            "pred_archive": {},
            "event_log": [],
        }
    )
    coord._event_log = []
    coord._emit_event = MagicMock()
    coord.ai_client = None

    # Issue #1102: async_shutdown() now calls super().async_shutdown() (HA's base gate),
    # which needs isinstance(coord, ClimateAdvisorCoordinator); Mock honours __class__.
    coord.__class__ = ClimateAdvisorCoordinator
    coord.async_shutdown = types.MethodType(ClimateAdvisorCoordinator.async_shutdown, coord)
    coord.async_restore_state = types.MethodType(ClimateAdvisorCoordinator.async_restore_state, coord)
    coord._persist_shutdown_diagnostics = types.MethodType(
        ClimateAdvisorCoordinator._persist_shutdown_diagnostics, coord
    )
    # Issue #1357: the restart-cause logic moved out of async_restore_state() into this helper (it also runs on the
    # no-state and other-day paths). The old stub relied on the logic being inline, so the helper must be bound.
    coord._classify_restart_and_mark = types.MethodType(ClimateAdvisorCoordinator._classify_restart_and_mark, coord)
    # Issue #1434/#1438: the STOP write task saves what async_shutdown saves; both share these helpers.
    coord.day_record.flush_runtime = MagicMock()
    coord.day_record._session_mode = None
    coord.chart = ChartLive(coord)
    coord.chart.log = MagicMock()
    for name in ("_persist_on_ha_stop", "_persist_runtime_and_state"):
        setattr(coord, name, types.MethodType(getattr(ClimateAdvisorCoordinator, name), coord))

    return coord


# ---------------------------------------------------------------------------
# async_shutdown() persistence
# ---------------------------------------------------------------------------


class TestShutdownPersistsRestartCauseFields:
    def test_shutdown_sets_clean_shutdown_and_version(self):
        coord = _make_coord_stub()
        asyncio.run(coord.async_shutdown())

        assert coord.learning._state.clean_shutdown is True
        assert coord.learning._state.last_shutdown_version == VERSION
        coord.learning.save_state.assert_called_once()

    def test_shutdown_persists_user_initiated_flag_true(self):
        coord = _make_coord_stub()
        coord._user_initiated_shutdown = True
        asyncio.run(coord.async_shutdown())

        assert coord.learning._state.user_initiated_restart is True

    def test_shutdown_persists_user_initiated_flag_false(self):
        coord = _make_coord_stub()
        coord._user_initiated_shutdown = False
        asyncio.run(coord.async_shutdown())

        assert coord.learning._state.user_initiated_restart is False

    def test_shutdown_does_not_duplicate_save_state_call(self):
        """Only one _async_save_state() call — no second/duplicate save added."""
        coord = _make_coord_stub()
        asyncio.run(coord.async_shutdown())

        coord._async_save_state.assert_called_once()


# ---------------------------------------------------------------------------
# async_restore_state() cause classification
# ---------------------------------------------------------------------------


class TestRestoreStateClassifiesCause:
    def test_user_restart_cause_when_clean_shutdown_and_same_version(self):
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = VERSION
        coord.learning._state.user_initiated_restart = True

        asyncio.run(coord.async_restore_state())

        calls = coord._emit_event.call_args_list
        restarted_calls = [c for c in calls if c[0][0] == "system_restarted"]
        assert len(restarted_calls) == 1
        payload = restarted_calls[0][0][1]
        assert payload["cause"] == "user_restart"

    def test_version_changed_cause_and_separate_event(self):
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = "0.4.59"

        asyncio.run(coord.async_restore_state())

        calls = coord._emit_event.call_args_list
        event_types = [c[0][0] for c in calls]
        assert "version_changed" in event_types
        assert "system_restarted" in event_types

        vc_payload = next(c[0][1] for c in calls if c[0][0] == "version_changed")
        assert vc_payload == {"old_version": "0.4.59", "new_version": VERSION}

        restarted_payload = next(c[0][1] for c in calls if c[0][0] == "system_restarted")
        assert restarted_payload["cause"] == "version_changed"
        assert restarted_payload["old_version"] == "0.4.59"
        assert restarted_payload["new_version"] == VERSION

    def test_unknown_cause_when_no_clean_shutdown_ever_recorded(self):
        """Fresh LearningState defaults (never shut down cleanly) → unknown (crash residual)."""
        coord = _make_coord_stub()
        # LearningState() defaults: clean_shutdown=False, last_shutdown_version=None

        asyncio.run(coord.async_restore_state())

        calls = coord._emit_event.call_args_list
        restarted_calls = [c for c in calls if c[0][0] == "system_restarted"]
        payload = restarted_calls[0][0][1]
        assert payload["cause"] == "unknown"
        assert "old_version" not in payload
        assert "new_version" not in payload

    def test_clean_shutdown_reset_in_memory_after_classification(self):
        """clean_shutdown must be reset to False in memory so a subsequent crash reads unknown."""
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = VERSION

        asyncio.run(coord.async_restore_state())

        assert coord.learning._state.clean_shutdown is False


# ---------------------------------------------------------------------------
# EVENT_CALL_SERVICE listener behavior
# ---------------------------------------------------------------------------


class TestUserInitiatedRestartDetection:
    """Verify the EVENT_CALL_SERVICE handler logic registered in async_setup()."""

    def _make_handler(self, coord):
        """Extract the handler by replicating the closure logic in async_setup()."""

        def _async_call_service_event(event):
            if event.data.get("domain") == "homeassistant" and event.data.get("service") in (
                "restart",
                "stop",
            ):
                coord._user_initiated_shutdown = True

        return _async_call_service_event

    def test_restart_service_sets_flag(self):
        coord = _make_coord_stub()
        handler = self._make_handler(coord)
        event = MagicMock()
        event.data = {"domain": "homeassistant", "service": "restart"}

        handler(event)

        assert coord._user_initiated_shutdown is True

    def test_stop_service_sets_flag(self):
        coord = _make_coord_stub()
        handler = self._make_handler(coord)
        event = MagicMock()
        event.data = {"domain": "homeassistant", "service": "stop"}

        handler(event)

        assert coord._user_initiated_shutdown is True

    def test_other_homeassistant_service_does_not_set_flag(self):
        coord = _make_coord_stub()
        handler = self._make_handler(coord)
        event = MagicMock()
        event.data = {"domain": "homeassistant", "service": "check_config"}

        handler(event)

        assert coord._user_initiated_shutdown is False

    def test_other_domain_does_not_set_flag(self):
        coord = _make_coord_stub()
        handler = self._make_handler(coord)
        event = MagicMock()
        event.data = {"domain": "climate", "service": "restart"}

        handler(event)

        assert coord._user_initiated_shutdown is False


# ---------------------------------------------------------------------------
# EVENT_HOMEASSISTANT_STOP listener behavior (Issue #413)
# ---------------------------------------------------------------------------


class TestHomeAssistantStopPersistsShutdownDiagnostics:
    """Verify the EVENT_HOMEASSISTANT_STOP handler logic registered in async_setup().

    A real HA restart (user-clicked "Restart Home Assistant", `ha core restart`, or a
    HACS-deploy-triggered restart) fires EVENT_HOMEASSISTANT_STOP and then the process
    exits — it does NOT call async_unload_entry()/async_shutdown(). Before this fix, the
    three shutdown-diagnostics fields were only ever written inside async_shutdown(), so
    every real restart fell through to "unknown" in async_restore_state().
    """

    def _make_handler(self, coord):
        """The real STOP listener async_setup() registers (Issue #1183: a method, not a test-side copy)."""
        return types.MethodType(ClimateAdvisorCoordinator._async_homeassistant_stop, coord)

    def test_stop_event_schedules_persist_diagnostics_task(self):
        coord = _make_coord_stub()
        scheduled = []
        coord.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))
        handler = self._make_handler(coord)

        handler(MagicMock())

        assert len(scheduled) == 1
        asyncio.run(scheduled[0])
        assert coord.learning._state.clean_shutdown is True
        assert coord.learning._state.last_shutdown_version == VERSION
        coord.learning.save_state.assert_called_once()

    def test_stop_event_persists_user_initiated_flag(self):
        coord = _make_coord_stub()
        coord._user_initiated_shutdown = True
        scheduled = []
        coord.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))
        handler = self._make_handler(coord)

        handler(MagicMock())
        asyncio.run(scheduled[0])

        assert coord.learning._state.user_initiated_restart is True

    def test_stop_event_alone_without_unload_produces_user_restart_not_unknown(self):
        """Regression for #413: previously, if async_unload_entry() never ran (the normal
        case for a real HA restart), clean_shutdown/last_shutdown_version were never
        persisted and the classifier fell through to "unknown" even for a graceful
        restart. Now the EVENT_HOMEASSISTANT_STOP listener alone — WITHOUT
        async_shutdown() ever running — is sufficient to persist them correctly.
        """
        coord = _make_coord_stub()
        scheduled = []
        coord.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))
        handler = self._make_handler(coord)

        handler(MagicMock())  # STOP fires — async_unload_entry/async_shutdown NEVER called
        asyncio.run(scheduled[0])  # the scheduled persist task runs to completion

        asyncio.run(coord.async_restore_state())

        calls = coord._emit_event.call_args_list
        restarted_payload = next(c[0][1] for c in calls if c[0][0] == "system_restarted")
        assert restarted_payload["cause"] == "user_restart"

    def test_no_stop_event_and_no_unload_still_classifies_unknown(self):
        """A true crash/container kill fires neither EVENT_HOMEASSISTANT_STOP nor
        async_unload_entry — the classifier must still correctly report "unknown" for
        this case (not a regression to fix)."""
        coord = _make_coord_stub()
        # Neither the STOP listener nor async_shutdown() ran — fresh LearningState defaults.

        asyncio.run(coord.async_restore_state())

        calls = coord._emit_event.call_args_list
        restarted_payload = next(c[0][1] for c in calls if c[0][0] == "system_restarted")
        assert restarted_payload["cause"] == "unknown"


class TestHomeAssistantStopEndsCommands:
    """Issue #1183: once Home Assistant begins stopping, Climate Advisor stops acting.

    Occupant view: during a restart the fan and its RF remote go unavailable as HA unloads them. Before the
    fix that kicked off a full update cycle, which emailed "2 entities aren't responding" and sent a
    thermostat command that failed with "Connection lost". A restart never unloads the config entry, so the
    #1102 shut-down latch never engaged; the STOP listener now sets a separate one-way stopping flag that the
    same refusal check honours.
    """

    def _stop(self, coord):
        types.MethodType(ClimateAdvisorCoordinator._async_homeassistant_stop, coord)(MagicMock())

    def test_stop_marks_coordinator_and_engine_stopping(self):
        coord = _make_coord_stub()
        self._stop(coord)

        assert coord._ha_stopping is True
        coord.automation_engine.mark_ha_stopping.assert_called_once_with()  # Issue #1443: the engine latches itself

    def test_stopping_refuses_the_update_cycle(self):
        coord = _make_coord_stub()
        coord.data = {"sentinel": 1}
        coord._async_update_data_impl = AsyncMock()
        update = types.MethodType(ClimateAdvisorCoordinator._async_update_data, coord)
        self._stop(coord)

        assert asyncio.run(update()) == {"sentinel": 1}
        coord._async_update_data_impl.assert_not_called()

    def test_stopping_refusal_is_info_not_the_reload_leak_warning(self, caplog):
        """A refusal while HA stops is expected; the #1102 WARNING ("stale after reload/unload") is a leak tripwire."""
        engine = types.SimpleNamespace(_ha_stopping=True, climate_entity="climate.thermostat")

        with caplog.at_level(logging.DEBUG, logger="custom_components.climate_advisor.automation"):
            assert _refuse_if_shut_down(engine, "send notification 'x'") is True

        refusals = [r for r in caplog.records if "send notification" in r.getMessage()]
        assert [r.levelno for r in refusals] == [logging.INFO]
        assert "stopping" in refusals[0].getMessage()

    def test_unload_after_stop_still_saves_and_releases(self):
        """The stopping flag must not short-circuit async_shutdown(): an unload after a stop still saves state,
        writes its own diagnostics and cleans up the engine (the #1102 idempotency gate reads _shut_down only)."""
        coord = _make_coord_stub()
        scheduled = []
        coord.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))
        self._stop(coord)
        asyncio.run(scheduled[0])
        assert coord._async_save_state.call_count == 1  # Issue #1434: the STOP task saves the state file too

        asyncio.run(coord.async_shutdown())

        assert coord._async_save_state.call_count == 2, "the unload after the stop still saves state itself"
        coord.automation_engine.cleanup.assert_called_once()
        assert coord.learning._state.last_shutdown_kind == "unload"


# ---------------------------------------------------------------------------
# LearningState persistence — new fields
# ---------------------------------------------------------------------------


class TestLearningStateRestartFields:
    def test_defaults(self):
        state = LearningState()
        assert state.last_shutdown_version is None
        assert state.clean_shutdown is False
        assert state.user_initiated_restart is False

    def test_save_and_load_round_trip(self, tmp_path):
        engine = LearningEngine(tmp_path)
        engine._state.last_shutdown_version = "0.4.60"
        engine._state.clean_shutdown = True
        engine._state.user_initiated_restart = True
        engine.save_state()

        engine2 = LearningEngine(tmp_path)
        engine2.load_state()

        assert engine2._state.last_shutdown_version == "0.4.60"
        assert engine2._state.clean_shutdown is True
        assert engine2._state.user_initiated_restart is True

    def test_load_state_defensive_type_check_bad_types(self, tmp_path):
        """Corrupted JSON with wrong types resets fields to safe defaults."""
        import json

        db_path = tmp_path / "climate_advisor_learning.json"
        db_path.write_text(
            json.dumps(
                {
                    "last_shutdown_version": 123,  # wrong type — should become None
                    "clean_shutdown": "yes",  # wrong type — should become False
                    "user_initiated_restart": "no",  # wrong type — should become False
                }
            )
        )

        engine = LearningEngine(tmp_path)
        engine.load_state()

        assert engine._state.last_shutdown_version is None
        assert engine._state.clean_shutdown is False
        assert engine._state.user_initiated_restart is False


# ---------------------------------------------------------------------------
# ai_skills_activity rendering
# ---------------------------------------------------------------------------


class TestRenderSystemRestarted:
    def test_render_version_changed(self):
        from custom_components.climate_advisor.ai_skills_context import (
            _render_system_restarted,
        )

        label, _ = _render_system_restarted(
            {"recovered_events": 5, "cause": "version_changed", "old_version": "0.4.59", "new_version": "0.4.60"},
            "fahrenheit",
        )
        assert "version_changed" in label
        assert "0.4.59->0.4.60" in label
        assert "5 prior events recovered" in label

    def test_render_user_restart(self):
        from custom_components.climate_advisor.ai_skills_context import (
            _render_system_restarted,
        )

        label, _ = _render_system_restarted({"recovered_events": 2, "cause": "user_restart"}, "fahrenheit")
        assert "user_restart" in label
        assert "2 prior events recovered" in label

    def test_render_unknown_cause(self):
        from custom_components.climate_advisor.ai_skills_context import (
            _render_system_restarted,
        )

        label, _ = _render_system_restarted({"recovered_events": 0, "cause": "unknown"}, "fahrenheit")
        assert "unknown" in label

    def test_render_missing_cause_defaults_to_unknown(self):
        """Backward compat: old persisted events without a cause key render as unknown."""
        from custom_components.climate_advisor.ai_skills_context import (
            _render_system_restarted,
        )

        label, _ = _render_system_restarted({"recovered_events": 3}, "fahrenheit")
        assert "unknown" in label
        assert "3 prior events recovered" in label


# ---------------------------------------------------------------------------
# Issue #1110: a zone reload (config-entry unload) is not an HA restart
# ---------------------------------------------------------------------------


def _restart_cause(coord) -> str:
    calls = coord._emit_event.call_args_list
    return next(c[0][1] for c in calls if c[0][0] == "system_restarted")["cause"]


class TestReloadCause:
    """After a settings reload / repair / weather auto-resolve, the occupant must read
    "zone reloaded", never "HA restarted" (Issue #1110)."""

    def test_unload_records_kind_unload(self):
        coord = _make_coord_stub()
        asyncio.run(coord.async_shutdown())
        assert coord.learning._state.last_shutdown_kind == "unload"

    def test_stop_listener_records_kind_ha_stop(self):
        coord = _make_coord_stub()
        asyncio.run(coord._persist_shutdown_diagnostics(kind="ha_stop"))
        assert coord.learning._state.last_shutdown_kind == "ha_stop"

    def test_unload_then_restore_classifies_reload(self):
        coord = _make_coord_stub()
        asyncio.run(coord.async_shutdown())  # reload = unload, then a fresh setup
        asyncio.run(coord.async_restore_state())
        assert _restart_cause(coord) == "reload"

    def test_ha_stop_then_restore_stays_user_restart(self):
        coord = _make_coord_stub()
        asyncio.run(coord._persist_shutdown_diagnostics(kind="ha_stop"))
        asyncio.run(coord.async_restore_state())
        assert _restart_cause(coord) == "user_restart"

    def test_version_change_wins_over_reload(self):
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = "0.4.59"
        coord.learning._state.last_shutdown_kind = "unload"
        asyncio.run(coord.async_restore_state())
        assert _restart_cause(coord) == "version_changed"

    def test_unclean_exit_after_unload_kind_is_unknown(self):
        """A crash leaves clean_shutdown False; a stale kind must not turn it into reload."""
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = False
        coord.learning._state.last_shutdown_version = VERSION
        coord.learning._state.last_shutdown_kind = "unload"
        asyncio.run(coord.async_restore_state())
        assert _restart_cause(coord) == "unknown"

    def test_legacy_state_without_kind_falls_back_to_hass_is_running_true(self):
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = VERSION
        coord.learning._state.last_shutdown_kind = None
        coord.hass.is_running = True
        asyncio.run(coord.async_restore_state())
        assert _restart_cause(coord) == "reload"

    def test_legacy_state_without_kind_at_boot_is_user_restart(self):
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = VERSION
        coord.learning._state.last_shutdown_kind = None
        coord.hass.is_running = False
        asyncio.run(coord.async_restore_state())
        assert _restart_cause(coord) == "user_restart"

    def test_known_kind_overrides_hass_is_running(self):
        """The persisted kind is authoritative: an HA stop whose setup outlasted bootstrap
        (is_running already True) is still a restart."""
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = VERSION
        coord.learning._state.last_shutdown_kind = "ha_stop"
        coord.hass.is_running = True
        asyncio.run(coord.async_restore_state())
        assert _restart_cause(coord) == "user_restart"

    def test_kind_reset_in_memory_after_classification(self):
        coord = _make_coord_stub()
        coord.learning._state.clean_shutdown = True
        coord.learning._state.last_shutdown_version = VERSION
        coord.learning._state.last_shutdown_kind = "unload"
        asyncio.run(coord.async_restore_state())
        assert coord.learning._state.last_shutdown_kind is None

    def test_learning_state_kind_default_round_trip_and_defensive(self, tmp_path):
        import json

        assert LearningState().last_shutdown_kind is None
        engine = LearningEngine(tmp_path)
        engine._state.last_shutdown_kind = "unload"
        engine.save_state()
        engine2 = LearningEngine(tmp_path)
        engine2.load_state()
        assert engine2._state.last_shutdown_kind == "unload"

        for bad in (123, "bogus", ["unload"]):
            (tmp_path / "climate_advisor_learning.json").write_text(json.dumps({"last_shutdown_kind": bad}))
            engine3 = LearningEngine(tmp_path)
            engine3.load_state()
            assert engine3._state.last_shutdown_kind is None

    def test_render_reload_never_says_ha_restart(self):
        from custom_components.climate_advisor.ai_skills_context import _render_system_restarted

        label, _ = _render_system_restarted({"recovered_events": 4, "cause": "reload"}, "fahrenheit")
        assert "Climate Advisor zone reloaded (settings applied / repair)" in label
        assert "HA restart" not in label
        assert "4 prior events recovered" in label

    def test_investigator_prompt_lists_reload_as_benign(self):
        from custom_components.climate_advisor.ai_skills_investigator import _SYSTEM_PROMPT

        assert "cause=user_restart/version_changed/reload (benign, expected)" in _SYSTEM_PROMPT

    def test_production_stop_listener_passes_ha_stop_kind(self):
        """The real STOP handler persists kind="ha_stop"; async_shutdown() passes "unload"."""
        import inspect

        coord = _make_coord_stub()
        scheduled = []
        coord.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))
        types.MethodType(ClimateAdvisorCoordinator._async_homeassistant_stop, coord)(MagicMock())
        asyncio.run(scheduled[0])
        assert coord.learning._state.last_shutdown_kind == "ha_stop"
        shutdown_src = inspect.getsource(ClimateAdvisorCoordinator.async_shutdown)
        assert "self._persist_shutdown_diagnostics(kind=SHUTDOWN_KIND_UNLOAD)" in shutdown_src
