"""Coverage for coordinator.py paths that the rest of the suite leaves unexercised (Silver test-coverage, #1644).

Each test drives the real coordinator method (``object.__new__`` partial instantiation, claude.md "Coordinator
methods") and checks what the person at home would see from it: a restored setting, a cleared override, a safe
fallback value on a display surface, or a log/event that tells them what happened.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import (  # noqa: E402
    briefing,
    i18n,
    prediction_engines,
    status_live,  # noqa: E402
    v4_live,
    whf_safety_live,
)
from custom_components.climate_advisor import coordinator as coord_mod  # noqa: E402
from custom_components.climate_advisor.briefing_live import BriefingLive
from custom_components.climate_advisor.const import DROPPED_CHANGE_RECHECK_MAX_ATTEMPTS  # noqa: E402
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: E402
from custom_components.climate_advisor.day_record_live import DayRecordLive  # noqa: E402
from custom_components.climate_advisor.history_fits import ventilation_row_states  # noqa: E402
from custom_components.climate_advisor.learning import DailyRecord, LearningState  # noqa: E402
from custom_components.climate_advisor.observations_live import run_extremum  # noqa: E402
from custom_components.climate_advisor.occupancy_live import OccupancyLive
from custom_components.climate_advisor.predictions_live import PredictionsLive
from custom_components.climate_advisor.scheduler import TOUPhase  # noqa: E402
from custom_components.climate_advisor.status_text import CodedText, fan_status_compound  # noqa: E402
from custom_components.climate_advisor.time_of_use_live import TimeOfUseLive  # noqa: E402
from tests.test_tou_away_vacation_coordinator import _build_coordinator as _build_tou_coordinator  # noqa: E402

_MOD = "custom_components.climate_advisor.coordinator"
_NOW = datetime(2026, 7, 11, 14, 0, 0, tzinfo=UTC)


def _consume_coroutine(coro):
    coro.close()


def _engine() -> MagicMock:
    ae = MagicMock()
    ae._natural_vent_active = False
    ae.fan_owner.active = False
    ae.fan_owner.override_active = False
    ae._manual_override_active = False
    ae._grace_active = False
    ae._grace_end_time = None
    ae.fan_owner.command_pending = False
    return ae


def _coord(**attrs) -> ClimateAdvisorCoordinator:
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.hass = MagicMock()
    coord.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
    coord.config = {"climate_entity": "climate.thermostat", "weather_entity": "weather.home"}
    coord.automation_engine = _engine()
    coord._event_log = []
    coord._emit_event = MagicMock()
    for k, v in attrs.items():
        setattr(coord, k, v)
    return coord


# ---------------------------------------------------------------------------------------------- module helpers
class TestModuleHelpers:
    def test_run_extremum_keeps_current_when_reading_missing(self):
        assert run_extremum("hvac_cool", 71.0, None) == 71.0

    def test_label_text_plain_string_becomes_timeline_step(self):
        out = status_live._label_text("Open windows at 7 PM")
        assert out.code == "timeline_step"
        assert str(out) == "Open windows at 7 PM"

    def test_fan_status_compound_none_is_none(self):
        assert fan_status_compound(None) is None

    def test_fan_status_compound_unknown_token_appends_english_notes(self):
        base = CodedText("mystery", None, text="Mystery")
        out = fan_status_compound(base, rate=i18n.Msg("status.thermostat_notice.use_learned"))
        assert out.code == "mystery"
        assert str(out).startswith("Mystery")
        assert len(str(out)) > len("Mystery")

    def test_ventilation_row_states_naive_and_bad_timestamps(self):
        rows = ventilation_row_states(
            [
                {"ts": "2026-07-11T10:00:00", "windows_open": True, "fan_running": False},
                {"ts": "not-a-time", "windows_open": False, "fan_running": False},
            ]
        )
        assert len(rows) == 2
        assert all(isinstance(r, dict) for r in rows)

    def test_whf_request_check_without_requester_is_noop(self):
        whf_safety_live.after_thermostat_event(SimpleNamespace(), SimpleNamespace(data={}))  # no part: must not raise

    def test_whf_after_sensor_event_unavailable_without_arm_still_requests(self):
        requested = []
        safety = whf_safety_live.WhfSafetyLive(SimpleNamespace())
        safety.request_check = requested.append
        safety.arm_unreadable_sensor_check = lambda: None
        target = SimpleNamespace(host=SimpleNamespace(whf_safety=safety))
        event = SimpleNamespace(data={"new_state": SimpleNamespace(state="unavailable")})
        whf_safety_live.after_sensor_event(target, event)
        assert requested == ["sensor_changed"]

    def test_tou_av_split_delta_none_and_fallback(self):
        assert TimeOfUseLive._split_delta(None) is None
        res = SimpleNamespace(split_key=None, target=None, expansion_f=1.5)
        assert TimeOfUseLive._split_delta(res) == 3.0


# ---------------------------------------------------------------------------------------------- restore state
def _restore_stub(persisted_state, **attrs):
    coord = MagicMock()
    coord.hass = MagicMock()
    coord._executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    coord.async_load_investigation_reports = AsyncMock()
    coord.chart.async_load = AsyncMock()  # the chart log file
    coord.cycles.async_load = AsyncMock()  # Issue #1512: the stored heat/cool cycles
    coord.v4.async_load = AsyncMock()  # Issue #1230: the v4 archive and model
    coord.emitter.async_load = AsyncMock()  # Issue #1775: the radiator / underfloor files
    coord.predictions = PredictionsLive(coord)  # no files: nothing to read
    coord.weather.async_load = AsyncMock()  # Issue #1230: the forecast archive
    coord.briefing = BriefingLive(coord)
    coord.day_record = DayRecordLive(coord)
    coord.occupancy = OccupancyLive(coord)
    coord.config = {"climate_entity": "climate.thermostat"}
    coord.learning = MagicMock()
    coord.learning._state = LearningState()
    coord.ai_client = None
    coord.observations._rejection_log = {}
    coord._state_persistence = MagicMock()
    coord._state_persistence.load = MagicMock(return_value=persisted_state)
    coord._event_log = []
    coord._emit_event = MagicMock()
    for k, v in attrs.items():
        setattr(coord, k, v)
    coord.async_restore_state = lambda: ClimateAdvisorCoordinator.async_restore_state(coord)
    return coord


def _same_day_state(**extra):
    base = {
        "date": _NOW.strftime("%Y-%m-%d"),
        "last_saved": _NOW.isoformat(),
        "temp_history": {"outdoor": [], "indoor": []},
        "briefing_state": {},
        "automation_enabled": True,
        "occupancy_mode": "home",
    }
    base.update(extra)
    return base


class TestRestoreState:
    def test_no_state_file_loads_reports_and_classifies_restart(self):
        """A first start (no state file) with AI configured still loads the zone's investigation history and
        records the restart; a malformed rejection log restores as empty."""
        coord = _restore_stub(None, ai_client=MagicMock())
        coord.learning._state.rejection_log = None
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        coord.async_load_investigation_reports.assert_awaited_once()
        coord._classify_restart_and_mark.assert_called_once()
        assert coord.observations._rejection_log == {}

    def test_today_record_suggestion_sent_none_and_str_normalised(self):
        for sent, expected in ((None, []), ("windows_open", ["windows_open"])):
            rec = {"date": "2026-07-11", "day_type": "warm", "trend_direction": "stable", "suggestion_sent": sent}
            coord = _restore_stub(_same_day_state(today_record=rec))
            with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
                asyncio.run(coord.async_restore_state())
            assert coord.day_record.record.suggestion_sent == expected

    @pytest.mark.parametrize("adaptive", [True, False, None])
    def test_today_record_saved_before_2058_keeps_its_day(self, adaptive):
        """Issue #2058: the record of a day under way still holds the removed ``setback_was_adaptive`` on the first
        start after the update. The day's runtime and night setback come back; the record is not dropped."""
        rec = {
            "date": "2026-07-11",
            "day_type": "cool",
            "trend_direction": "stable",
            "suggestion_sent": None,
            "hvac_runtime_minutes": 42.0,
            "setback_depth_f": 6.0,
            "setback_was_adaptive": adaptive,
        }
        saved = dict(rec)
        coord = _restore_stub(_same_day_state(today_record=rec))
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        record = coord.day_record.record
        assert isinstance(record, DailyRecord)
        assert (record.hvac_runtime_minutes, record.setback_depth_f, record.suggestion_sent) == (42.0, 6.0, [])
        assert "setback_was_adaptive" not in asdict(record)
        assert rec == saved  # the loaded state itself is not rewritten

    def test_briefing_saved_before_2058_shows_words_not_a_key(self):
        """Issue #2058: a cold-day briefing saved with the removed "conservative setback" sentence still reads as
        text in a home that does not run in English, after the restart that installs the update."""
        old = i18n.Msg(
            "briefing.cold.plan",
            lead=i18n.Msg("briefing.cold.lead"),
            has_colder="no",
            colder="",
            has_bedtime="yes",
            bedtime=i18n.Msg(
                "briefing.cold.bedtime_conservative",
                target=i18n.Temp(55.0, "fahrenheit"),
                usual=i18n.Temp(58.0, "fahrenheit"),
            ),
        )
        state = {"last_text": "stored English", "last_msg": json.loads(json.dumps(old.to_wire()))}
        coord = _restore_stub(_same_day_state(briefing_state=state))
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        briefing.ensure_catalogs()
        assert coord.briefing._full == "stored English"
        assert "At bedtime I'll set back to 55°F." in i18n.render(coord.briefing._full.msg, "en")
        for lang in i18n.LANGUAGES:
            assert "briefing.cold" not in coord.briefing._full.rendered(lang), lang

    def test_bad_today_record_and_bad_times_are_dropped(self, caplog):
        """A hand-edited or corrupt state file never stops the restore: the bad parts are dropped."""
        state = _same_day_state(
            today_record={"date": "2026-07-11", "bogus_field": 1},
            briefing_state={"briefing_nat_vent_cutoff": "not-a-time", "briefing_evening_open_time": "nope"},
            occupancy_away_since="garbage",
            kept_forecast={"daily": "x", "hourly": None},
        )
        coord = _restore_stub(state)
        with caplog.at_level(logging.WARNING), patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        assert "Failed to restore today's record" in caplog.text
        assert coord.briefing._nat_vent_cutoff is None
        assert coord.briefing._evening_open_time is None
        assert coord.occupancy.away_since is None

    def test_bad_classification_is_dropped(self, caplog):
        coord = _restore_stub(_same_day_state(classification={"day_type": "warm"}))
        with caplog.at_level(logging.WARNING), patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        assert "Failed to restore classification" in caplog.text


# ---------------------------------------------------------------------------------------------- TOU away/vacation
class TestTouAwayVacationCycleSummary:
    def test_window_end_emits_runtime_summary(self):
        """After an away TOU window ends, the Activity log says how long the AC and the fan ran during it."""
        coord = _build_tou_coordinator("away")
        coord.day_record.record = SimpleNamespace(hvac_runtime_minutes=10.0)
        coord.automation_engine.fan_owner.get_fan_runtime_minutes = MagicMock(return_value=2.0)
        coord._emit_event = MagicMock()
        with patch(f"{_MOD}.dt_util.now", return_value=datetime(2026, 1, 5, 17, 0)):
            coord.tou.resolve()
        assert coord.tou._away_was_active is True
        coord.day_record.record.hvac_runtime_minutes = 55.0
        coord.automation_engine.fan_owner.get_fan_runtime_minutes.return_value = 12.0
        with patch(f"{_MOD}.dt_util.now", return_value=datetime(2026, 1, 5, 20, 30)):
            coord.tou.resolve()
        summary = [c for c in coord._emit_event.call_args_list if c.args[0] == "tou_precondition_cycle_summary"]
        assert len(summary) == 1
        payload = summary[0].args[1]
        assert payload["precool_runtime_minutes"] == 45.0
        assert payload["whf_runtime_minutes"] == 10.0
        assert payload["hvac_ran_during_window"] is True
        assert payload["schedule_id"] == "s1"
        assert coord.tou._away_hvac_start is None

    def test_no_engine_skips_engine_push(self):
        coord = _build_tou_coordinator("home")
        coord.automation_engine = None
        with patch(f"{_MOD}.dt_util.now", return_value=datetime(2026, 1, 5, 21, 0)):
            coord.tou._sync_away()
        assert coord.tou._away_was_active is False

    def test_fire_window_start_vacation_and_no_engine(self):
        coord = _build_tou_coordinator("vacation")
        coord.automation_engine.handle_occupancy_vacation = AsyncMock()
        coord.status.refresh_plan_cards = MagicMock()
        with patch(f"{_MOD}.dt_util.now", return_value=datetime(2026, 1, 5, 16, 0)):
            asyncio.run(coord.tou._fire_away_start("vacation"))
        coord.automation_engine.handle_occupancy_vacation.assert_awaited_once()
        coord.automation_engine = None
        asyncio.run(coord.tou._fire_away_start("away"))  # no engine: returns quietly
        assert coord.status.refresh_plan_cards.call_count == 1

    def test_window_in_progress_naive_vs_aware_is_false(self):
        coord = _coord()
        res = SimpleNamespace(schedule_start=datetime(2026, 1, 5, 16, 0), window_end=datetime(2026, 1, 5, 20, 0))
        assert coord.tou._in_progress(res, datetime(2026, 1, 5, 17, 0, tzinfo=UTC)) is False


# ---------------------------------------------------------------------------------------------- overrides and timers
class TestStuckGraceAndTimers:
    def test_stuck_grace_is_force_cleared(self, caplog):
        """An override whose grace already ended with no timer left is cleared, so automation resumes."""
        coord = _coord()
        ae = coord.automation_engine
        ae._manual_override_active = True
        ae._grace_end_time = (_NOW - timedelta(minutes=5)).isoformat()
        ae._manual_override_mode = "cool"
        ae._manual_override_time = "2026-07-11T12:00:00+00:00"
        with caplog.at_level(logging.ERROR), patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            coord.manual_changes.check_stuck_grace()
        ae.clear_manual_override.assert_called_once_with(reason="stuck_grace_recovery")
        assert coord._emit_event.call_args.args[0] == "stuck_grace_recovered"
        assert coord._emit_event.call_args.args[1]["stale_mode"] == "cool"
        assert "Stuck grace detected" in caplog.text

    def test_grace_end_in_future_is_left_alone(self):
        coord = _coord()
        ae = coord.automation_engine
        ae._manual_override_active = True
        ae._grace_end_time = (_NOW + timedelta(minutes=5)).isoformat()
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            coord.manual_changes.check_stuck_grace()
        ae.clear_manual_override.assert_not_called()

    def test_cancel_all_debounce_timers(self):
        cancels = [MagicMock(), MagicMock()]
        coord = _coord()
        coord.openings.open_timers = {"binary_sensor.a": cancels[0], "binary_sensor.b": cancels[1]}
        coord.openings.timer_expiry = {"binary_sensor.a": _NOW, "binary_sensor.b": _NOW}
        coord.openings.cancel_delays()
        assert all(c.call_count == 1 for c in cancels)
        assert coord.openings.open_timers == {} and coord.openings.timer_expiry == {}

    def test_arm_whf_unknown_sensor_check_cancels_previous(self):
        prev = MagicMock()
        coord = _coord()
        coord.whf_safety._unreadable_sensor_cancel = prev
        with patch(f"{_MOD}.async_call_later", return_value=MagicMock()):
            coord.whf_safety.arm_unreadable_sensor_check()
        prev.assert_called_once()

    def test_request_whf_safety_check_failures_never_raise(self, caplog):
        coord = _coord()
        coord.whf_safety._overlap_for_s = MagicMock(side_effect=RuntimeError("boom"))
        coord.automation_engine.request_whf_safety_check = MagicMock(side_effect=RuntimeError("boom"))
        with caplog.at_level(logging.WARNING):
            coord.whf_safety.request_check("fan_entity")
        assert "WHF safety check request failed" in caplog.text
        coord.automation_engine = None
        coord.whf_safety.request_check("fan_entity")  # no engine: quiet no-op

    def test_unsubscribe_tou_condition_listeners(self):
        unsub = MagicMock()
        coord = _coord()
        coord.tou._unsub_conditions = [unsub]
        coord.tou._unwatch_conditions()
        unsub.assert_called_once()
        assert coord.tou._unsub_conditions == []


# ---------------------------------------------------------------------------------------------- investigation reports
class TestInvestigationReports:
    def _coord(self, tmp_path, entry_id=None):
        coord = _coord(_entry_id=entry_id, _investigation_report_history=[])
        coord.hass.config.config_dir = str(tmp_path)
        return coord

    def test_store_caps_history(self, tmp_path):
        coord = self._coord(tmp_path)
        coord._investigation_report_history = [{"n": i} for i in range(coord_mod.INVESTIGATION_REPORT_HISTORY_CAP)]
        coord._executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_store_investigation_report({"summary": "ok"}))
        assert len(coord._investigation_report_history) == coord_mod.INVESTIGATION_REPORT_HISTORY_CAP
        assert coord._investigation_report_history[-1]["result"] == {"summary": "ok"}
        saved = json.loads(coord._investigation_reports_path().read_text())
        assert saved[-1]["result"] == {"summary": "ok"}

    def test_save_failure_logged_and_no_tmp_left(self, tmp_path, caplog):
        coord = self._coord(tmp_path / "missing_dir")
        coord._investigation_report_history = [{"a": 1}]
        with caplog.at_level(logging.ERROR):
            coord._save_investigation_reports()
        assert "Failed to save investigation reports" in caplog.text
        assert not (tmp_path / "missing_dir").exists()

    def test_load_unexpected_format_starts_fresh(self, tmp_path, caplog):
        coord = self._coord(tmp_path)
        coord._investigation_reports_path().write_text(json.dumps({"not": "a list"}))
        coord._investigation_report_history = [{"stale": True}]
        with caplog.at_level(logging.WARNING):
            coord._load_investigation_reports()
        assert coord._investigation_report_history == []
        assert "unexpected format" in caplog.text

    def test_load_corrupt_file_starts_fresh(self, tmp_path, caplog):
        coord = self._coord(tmp_path)
        coord._investigation_reports_path().write_text("{corrupt")
        with caplog.at_level(logging.ERROR):
            coord._load_investigation_reports()
        assert coord._investigation_report_history == []
        assert "Failed to load investigation reports" in caplog.text

    def test_split_failure_still_loads_own_file(self, tmp_path, caplog):
        coord = self._coord(tmp_path, entry_id="entry1")
        recent = datetime.now(UTC).isoformat()
        coord._investigation_reports_path().write_text(json.dumps([{"timestamp": recent, "result": {}}]))
        with caplog.at_level(logging.ERROR), patch(f"{_MOD}.split_shared_list_file", side_effect=OSError("disk")):
            coord._load_investigation_reports(["entry1"], True)
        assert "Failed to split" in caplog.text
        assert len(coord._investigation_report_history) == 1


class TestRestoreYesterdayRecord:
    def _yesterday_state(self, rec):
        return {"date": (_NOW - timedelta(days=1)).strftime("%Y-%m-%d"), "today_record": rec}

    def test_yesterday_record_recovered_with_legacy_suggestion(self):
        """Yesterday's day (restored after an overnight restart) still reaches learning, old string format and all."""
        rec = {"date": "2026-07-10", "day_type": "warm", "trend_direction": "stable", "suggestion_sent": "x"}
        coord = _restore_stub(self._yesterday_state(rec))
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        recovered = coord.learning.record_day.call_args.args[0]
        assert recovered.suggestion_sent == ["x"]
        coord.learning.save_state.assert_called_once()

    @pytest.mark.parametrize("adaptive", [True, False, None])
    def test_yesterday_record_saved_before_2058_still_reaches_learning(self, adaptive):
        """Issue #2058: updating overnight does not lose yesterday (its record holds a field that no longer exists)."""
        rec = {
            "date": "2026-07-10",
            "day_type": "warm",
            "trend_direction": "stable",
            "hvac_runtime_minutes": 31.0,
            "setback_depth_f": 3.0,
            "setback_was_adaptive": adaptive,
        }
        coord = _restore_stub(self._yesterday_state(rec))
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        recovered = coord.learning.record_day.call_args.args[0]
        assert (recovered.hvac_runtime_minutes, recovered.setback_depth_f) == (31.0, 3.0)
        assert "setback_was_adaptive" not in asdict(recovered)

    def test_bad_yesterday_record_is_logged_not_raised(self, caplog):
        coord = _restore_stub(self._yesterday_state({"date": "2026-07-10", "nope": 1}))
        with caplog.at_level(logging.WARNING), patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            asyncio.run(coord.async_restore_state())
        assert "Failed to recover yesterday's record" in caplog.text
        coord.learning.record_day.assert_not_called()


# ---------------------------------------------------------------------------------------------- display fallbacks
_BOOM = RuntimeError("boom")


class TestDisplaySurfacesNeverRaise:
    """A failing display/diagnostic layer answers a documented fallback; the house is never affected."""

    def test_engine_id_fallbacks(self):
        coord = _coord()
        with (
            patch.object(prediction_engines, "primary_id", side_effect=_BOOM),
            patch.object(prediction_engines, "shadow_id", side_effect=_BOOM),
        ):
            assert coord.predictions.primary_engine_id() == "v4"
            assert coord.predictions.shadow_engine_id() == "none"

    def test_prediction_engines_payload_fallbacks(self):
        coord = _coord()
        with patch.object(prediction_engines, "engine_state", side_effect=_BOOM):
            out = coord.predictions.prediction_engines_payload()
        assert out["engines"] == [] and out["fallback"] is False
        coord.learning = SimpleNamespace()  # no _state: the cycle-model block falls back
        with patch.object(prediction_engines, "engine_state", return_value={"fallback": False, "primary": "v4"}):
            out = coord.predictions.prediction_engines_payload()
        assert out["cycle_model"] == {"source": "cycle", "heat": None, "cool": None}

    def test_prediction_refit_note_fallback(self):
        coord = _coord()
        coord.predictions.prediction_engines_payload = MagicMock(side_effect=_BOOM)
        assert coord.predictions.prediction_refit_note() == ""

    def test_control_thermal_model_fallback_uses_blank_model(self):
        coord = _coord()
        with patch.object(prediction_engines, "control_model", side_effect=_BOOM):
            out = coord.predictions.control_thermal_model({"k_passive": -0.1})
        assert out["k_passive"] == prediction_engines.CONTROL_BLANK_MODEL.get("k_passive", -0.1)
        for k, v in prediction_engines.CONTROL_BLANK_MODEL.items():
            assert out[k] == v

    def test_decision_rates_summary_fallback(self):
        coord = _coord()
        coord.predictions.control_thermal_model = MagicMock(side_effect=_BOOM)
        assert coord.debug.decision_rates() == []

    def test_night_strategy_payload_error(self):
        coord = _coord()
        coord.timeline._night = {"strategy": object()}
        with patch("custom_components.climate_advisor.night_strategy.api_payload", side_effect=_BOOM):
            assert coord.timeline.night_payload() == (None, "error")

    def test_surface_timeline_error_is_none(self):
        latch = MagicMock()
        type(latch).timeline = property(lambda self: (_ for _ in ()).throw(RuntimeError("x")))
        coord = _coord(_shut_down=False, _current_classification=object())
        coord.timeline.latch = latch
        assert coord.timeline.shown() is None

    def test_timeline_debug_error(self):
        latch = SimpleNamespace(timeline=object())
        coord = _coord()
        coord.timeline.latch, coord.timeline.last_run = latch, {}
        with patch("custom_components.climate_advisor.timeline_live.timeline_to_dict", side_effect=_BOOM):
            assert coord.timeline.debug() == {"shadow": True, "error": True}

    def test_v4_chart_series_error_reports_reason(self):
        coord = _coord(_entry_id="e1")
        coord.v4.store, coord.v4.archive = SimpleNamespace(v4_model=None), object()
        coord.predictions.engine_running = MagicMock(return_value=True)
        with patch("custom_components.climate_advisor.v4_live.load_backtest", side_effect=_BOOM):
            out = coord.v4.chart_series(
                now=_NOW,
                start=0.0,
                end=1.0,
                range_str="24h",
                unit="fahrenheit",
                historical=False,
                sensor_ids=[],
                raw_log=[],
            )
        assert out["ready"] is False and out["reason"] == "error"

    def test_indoor_friendly_name(self):
        coord = _coord()
        assert coord._indoor_friendly_name(None) == "unknown"
        coord.hass.states.get = MagicMock(return_value=None)
        assert coord._indoor_friendly_name("sensor.bedroom") == "sensor.bedroom"

    def test_indoor_zone_title_falls_back_to_log_id(self):
        coord = _coord(_entry_id="e1")
        coord._zone_log_id = MagicMock(return_value="zone-e1")
        with patch("custom_components.climate_advisor.zone_registry.resolve_zone_display_name", side_effect=_BOOM):
            assert coord._indoor_zone_title() == "zone-e1"

    def test_indoor_snapshot_failure_is_empty(self):
        coord = _coord()
        with patch("custom_components.climate_advisor.sensor_health_live.read_indoor_sensors_f", side_effect=_BOOM):
            assert coord.sensor_health._indoor_readings() == {}

    def test_thermostat_target_temp_step_unreadable(self):
        coord = _coord()
        coord.hass.states.get = MagicMock(side_effect=_BOOM)
        assert coord.readings.thermostat_step() is None

    def test_read_chart_hold_bad_values(self):
        coord = _coord()
        coord.target_band.edges_now = MagicMock(return_value=(70.0, 76.0))
        coord.chart._hold_now = MagicMock(return_value=("x", "y"))
        assert coord.chart._row_hold() == {}

    def test_chart_away_pending_band_failure_keeps_schedule(self):
        band = [{"ts": _NOW.isoformat(), "lower": 60.0, "upper": 80.0}]
        coord = _coord(_occupancy_mode="away")
        coord.occupancy.away_timer = MagicMock()
        coord.target_band.build = MagicMock(side_effect=_BOOM)
        assert coord.chart._away_pending_band(_NOW, None, None, band) is band

    def test_chart_widened_band_bad_ts_keeps_band(self):
        res = SimpleNamespace(expansion_f=3.0, schedule_start=_NOW, window_end=_NOW + timedelta(hours=4))
        band = [{"ts": "garbage", "lower": 60.0, "upper": 80.0}]
        coord = _coord(
            _current_classification=SimpleNamespace(hvac_mode="cool"),
            _occupancy_mode="away",
        )
        coord.tou._phase = res
        assert coord.chart._widened_band(band, _NOW) is band

    def test_chart_bank_band_guards(self):
        band = [{"ts": _NOW.isoformat(), "lower": 70.0, "upper": 76.0}]
        coord = _coord()
        coord.tou.bank_window = MagicMock(return_value=(None, None, 72.0, "cool"))
        assert coord.chart._bank_band(_NOW, None, None, band) is band
        coord.tou.bank_window = MagicMock(return_value=(_NOW, _NOW + timedelta(hours=1), 72.0, "cool"))
        coord.target_band.build = MagicMock(return_value=[{"ts": "bad", "lower": 70.0, "upper": 76.0}])
        coord.target_band.current_hold = MagicMock(return_value=None)
        assert coord.chart._bank_band(_NOW, None, None, [{"ts": "bad", "lower": 70.0}]) == [
            {"ts": "bad", "lower": 70.0}
        ]

    def test_chart_bank_band_hour_without_base_is_kept(self):
        coord = _coord()
        coord.tou.bank_window = MagicMock(return_value=(_NOW, _NOW + timedelta(hours=1), 72.0, "cool"))
        coord.target_band.build = MagicMock(return_value=[])
        coord.target_band.current_hold = MagicMock(return_value=None)
        band = [{"ts": _NOW.isoformat(), "lower": 70.0, "upper": 76.0}]
        assert coord.chart._bank_band(_NOW, None, None, band) == band


class TestTouNaiveAwareGuards:
    """A naive/aware clock mix (hand-edited schedule, odd provider) never raises out of the time-of-use code."""

    def test_freeze_split_not_frozen_on_clock_mix(self):
        coord = _coord()
        coord.tou._away_frozen = "old"
        res = SimpleNamespace(
            split_key=(1, 2, 3, 4, 5, 6),
            precondition_start=datetime(2026, 1, 5, 15, 0),
            window_end=datetime(2026, 1, 5, 20, 0),
            frozen=False,
        )
        coord.tou._freeze_split(res, datetime(2026, 1, 5, 16, 0, tzinfo=UTC))
        assert coord.tou._away_frozen is None

    def test_bank_in_force_clock_mix_is_none(self):
        res = SimpleNamespace(
            phase=TOUPhase.PRECONDITIONING,
            target=72.0,
            mode="cool",
            schedule_start=datetime(2026, 1, 5, 16, 0),
            precondition_start=datetime(2026, 1, 5, 14, 0),
        )
        coord = _coord()
        coord.tou._phase = res
        assert coord.tou.bank_in_force(datetime(2026, 1, 5, 15, 0, tzinfo=UTC)) is None

    def test_thermostat_holds_bank_unreadable(self):
        coord = _coord()
        coord.hass.states.get = MagicMock(return_value=None)
        assert coord.tou._holds_bank(SimpleNamespace(target=72.0)) is False


class TestCardPushes:
    def test_tou_bank_card_refresh_failure_does_not_notify(self):
        coord = _coord(data={"x": 1}, _current_classification=None)
        coord.status.automation_status = MagicMock(side_effect=_BOOM)
        coord.async_update_listeners = MagicMock()
        coord.status.refresh_plan_cards()
        coord.async_update_listeners.assert_not_called()

    def test_override_card_push_without_data_is_noop(self):
        coord = _coord(data=None)
        coord.status.automation_status = MagicMock()
        coord.status.refresh_after_override()
        coord.status.automation_status.assert_not_called()

    def test_planned_window_exit_failure_is_logged(self, caplog):
        coord = _coord()
        coord.automation_engine.async_sync_after_planned_window_exit = AsyncMock(side_effect=_BOOM)
        with caplog.at_level(logging.WARNING):
            asyncio.run(coord.openings._async_planned_window_exit_sync())
        assert "Planned-window exit reconcile failed" in caplog.text

    def test_current_hvac_mode(self):
        coord = _coord()
        coord.automation_engine.climate_entity = "climate.thermostat"
        coord.hass.states.get = MagicMock(return_value=SimpleNamespace(state="cool"))
        assert coord._current_hvac_mode() == "cool"
        coord.hass.states.get = MagicMock(return_value=None)
        assert coord._current_hvac_mode() is None

    def test_occupant_fan_stamp_needs_engine(self):
        coord = _coord()
        coord.automation_engine = None
        assert coord.whf_safety._occupant_fan_on_at(True, 30.0) is None


class TestForecastFetch:
    def test_missing_weather_entity_returns_empty(self):
        coord = _coord()
        coord.hass.states.get = MagicMock(return_value=None)
        assert asyncio.run(coord.weather._fetch_daily()) == []

    def test_weather_entity_gone_after_failed_service_call(self):
        coord = _coord()
        coord.hass.states.get = MagicMock(side_effect=[SimpleNamespace(attributes={}), None])
        coord.hass.services.async_call = AsyncMock(side_effect=_BOOM)
        assert asyncio.run(coord.weather._fetch_daily()) == []

    def test_hourly_non_dict_entries_pass_through(self):
        coord = _coord()
        coord.hass.states.get = MagicMock(return_value=SimpleNamespace(attributes={}))
        coord.hass.services.async_call = AsyncMock(
            return_value={"weather.home": {"forecast": ["odd", {"datetime": "2026-07-11T15:00:00", "temperature": 80}]}}
        )
        out = asyncio.run(coord.weather._fetch_hourly())
        assert out[0] == "odd"
        assert out[1]["temperature"] == 80.0


class TestForecastSnapshotBias:
    def _coord(self, bias, history=()):
        coord = _coord(_outdoor_temp_history=list(history))
        coord.config.update({"temp_unit": "fahrenheit", "learning_enabled": True})
        coord.readings.indoor_temp = MagicMock(return_value=72.0)
        coord.learning = MagicMock()
        coord.learning.get_weather_bias.return_value = bias
        return coord

    def _forecast(self):
        return [
            {"datetime": "garbage"},
            {"datetime": "2026-07-11T00:00:00+00:00", "temperature": 90, "templow": 65},
            {"datetime": "2026-07-12T00:00:00+00:00", "temperature": 88, "templow": 64},
        ]

    def test_learned_bias_moves_only_the_significant_edge(self):
        """The learned forecast bias corrects tomorrow's high (2 F off) but ignores a negligible low bias."""
        bias = {"confidence": "medium", "high_bias": 2.0, "low_bias": 0.01}
        coord = self._coord(bias)
        with patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            snap = coord.weather._build_snapshot(self._forecast(), 80.0, {}, from_kept_forecast=False)
        assert snap.tomorrow_high == 90.0
        assert snap.tomorrow_low == 64.0

    def test_observed_extreme_warned_once_per_sample(self, caplog):
        history = [(_NOW.isoformat(), 120.0)]
        coord = self._coord({"confidence": "none"}, history)
        with caplog.at_level(logging.WARNING), patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            coord.weather._build_snapshot(self._forecast(), 80.0, {}, from_kept_forecast=False)
            caplog.clear()
            snap = coord.weather._build_snapshot(self._forecast(), 80.0, {}, from_kept_forecast=False)
        assert "Observed outdoor extreme" not in caplog.text
        assert snap.today_high == 120.0


class TestDroppedChangeRecheck:
    def _state(self, state="cool", **attrs):
        return SimpleNamespace(state=state, attributes=attrs)

    def test_too_many_attempts_gives_up(self, caplog):
        coord = _coord()
        event = SimpleNamespace(recheck_attempt=DROPPED_CHANGE_RECHECK_MAX_ATTEMPTS, context=None)
        with caplog.at_level(logging.WARNING):
            coord.manual_changes._note_dropped_change(event, self._state("heat"), self._state("cool"), ["state"])
        assert coord.manual_changes._dropped_change is None
        assert "not re-checked" in caplog.text

    def test_scheduling_failure_leaves_no_timer(self):
        coord = _coord()
        event = SimpleNamespace(recheck_attempt=0, context=None)
        with patch(f"{_MOD}._call_later", side_effect=_BOOM):
            coord.manual_changes._note_dropped_change(event, self._state("heat"), self._state("cool"), ["state"])
        assert coord.manual_changes._recheck_cancel is None
        assert coord.manual_changes._dropped_change["after"] == {"state": "cool"}

    def test_recheck_without_drop_or_live_state_is_noop(self):
        coord = _coord(_shut_down=False)
        asyncio.run(coord.manual_changes._async_recheck_dropped_change())
        coord.hass.states.get.assert_not_called()
        coord.manual_changes._dropped_change = {"before": {"state": "heat"}, "after": {"state": "cool"}}
        coord.hass.states.get = MagicMock(return_value=None)
        asyncio.run(coord.manual_changes._async_recheck_dropped_change())
        assert coord.manual_changes._dropped_change is None
        coord.hass.states.get.assert_called_once()


class TestBlowerLeadIn:
    def _run_later(self, coord):
        captured = {}

        def _fake_call_later(obj, delay, fn):
            captured["fn"] = fn
            return MagicMock()

        with patch(f"{_MOD}._call_later", side_effect=_fake_call_later):
            coord.fan.defer_blower_reconcile(1000.0)
        return captured["fn"]

    def test_lead_in_recheck_skips_when_shut_down_or_no_state(self):
        coord = _coord(_shut_down=False)
        coord.fan.async_reconcile_blower = AsyncMock()
        later = self._run_later(coord)
        coord.hass.states.get = MagicMock(return_value=None)
        asyncio.run(later(None))
        coord._shut_down = True
        asyncio.run(later.__wrapped__(None))  # the inner check (the zone wrapper would refuse first)
        coord.fan.async_reconcile_blower.assert_not_awaited()

    def test_scheduling_failure_is_swallowed(self):
        coord = _coord()
        with patch(f"{_MOD}._call_later", side_effect=_BOOM):
            coord.fan.defer_blower_reconcile(1000.0)
        assert coord.fan._lead_in_cancel is None


class TestLiveDirectionVeto:
    def test_no_classification_returns_plan(self):
        coord = _coord(_current_classification=None)
        tl = object()
        assert coord.timeline._apply_direction_veto(tl) is tl

    def test_failure_returns_plan_as_latched(self):
        coord = _coord(_current_classification=object(), _last_outdoor_temp=70.0, _occupancy_mode="home")
        coord.readings.indoor_temp = MagicMock(return_value=72.0)
        coord.automation_engine = None
        tl = object()
        with patch("custom_components.climate_advisor.signals_live.resolve_active_band", side_effect=_BOOM) as rab:
            assert coord.timeline._apply_direction_veto(tl) is tl
        rab.assert_called_once()


class TestV4Guards:
    def test_display_fit_without_model_is_noop(self):
        coord = _coord()
        coord.v4.store = SimpleNamespace(v4_model={"confidence": "none"})
        coord._executor_job = AsyncMock()
        asyncio.run(coord.v4._run_display_fit(_NOW, "p", [], (), None))
        coord._executor_job.assert_not_awaited()

    def test_control_cycle_without_model_leaves_future_unset(self):
        coord = _coord()
        coord.v4.store, coord.v4.control_future = SimpleNamespace(v4_model=None), "old"
        asyncio.run(coord.v4.control_cycle())
        assert coord.v4.control_future is None

    def test_shadow_cycle_after_shutdown_is_noop(self):
        coord = _coord(_shut_down=True)
        coord._executor_job = AsyncMock()
        asyncio.run(coord.v4._shadow_cycle_impl())
        coord._executor_job.assert_not_awaited()

    def test_night_replay_spawn_failure_resets_flag(self):
        coord = _coord(_shut_down=False)
        coord.predictions.engine_running = MagicMock(return_value=True)
        coord._spawn = MagicMock(side_effect=_BOOM)
        with patch.object(v4_live.v4_shadow, "predictor_available", return_value=True), pytest.raises(RuntimeError):
            coord.v4._start_night_replay("upgrade")
        assert coord.v4._night_replay_running is False


class TestSmallPaths:
    def test_save_learning_state_runs_in_executor(self):
        coord = _coord()
        coord.learning = MagicMock()
        coord._executor_job = AsyncMock()
        asyncio.run(coord._save_learning_state())
        coord._executor_job.assert_awaited_once_with(coord.learning.save_state)

    def test_pre_cool_trigger_already_passed_is_not_scheduled(self, caplog):
        coord = _coord()
        coord.pre_cool.trigger_time = MagicMock(return_value=_NOW - timedelta(minutes=10))
        coord.pre_cool.modifier_for_night = MagicMock()
        with caplog.at_level(logging.INFO), patch(f"{_MOD}.dt_util.now", return_value=_NOW):
            coord.pre_cool.schedule()
        assert "already passed" in caplog.text
        assert coord.pre_cool.scheduled is False
        coord.pre_cool.modifier_for_night.assert_not_called()

    def test_pre_cool_reschedule_without_classification(self):
        coord = _coord(_current_classification=None)
        coord.pre_cool.trigger_time = MagicMock()
        coord.pre_cool.after_natural_vent()
        coord.pre_cool.trigger_time.assert_not_called()


class TestRecordOnlyPaths:
    def test_v3_archive_skips_bad_points_and_never_raises(self, caplog):
        archive = MagicMock()
        archive.record = MagicMock(side_effect=_BOOM)
        coord = _coord()
        coord.predictions.v3_archive = archive
        coord.predictions.last_predicted_indoor = [
            {"ts": "bad", "temp": 70.0},
            {"ts": _NOW.isoformat(), "temp": 71.0},
        ]
        with caplog.at_level(logging.WARNING):
            asyncio.run(coord.predictions._record_v3_archive(_NOW))
        curve = archive.record.call_args.args[1]["_ca"]
        assert curve == [(_NOW, 71.0)]
        assert "v3 archive: could not record" in caplog.text

    def test_occupancy_chart_row_without_chart_log(self):
        coord = _coord()
        coord.chart.log = None
        coord.chart.indoor_sensors = MagicMock()
        coord.chart.add_occupancy_row("occupancy_away")
        coord.chart.indoor_sensors.assert_not_called()

    def test_self_heal_keeps_ownership_when_thermostat_unreadable(self):
        coord = _coord()
        coord.automation_engine.fan_owner.active = True
        coord.automation_engine.fan_owner.min_runtime_active = False
        coord.fan.is_recent_command = MagicMock(return_value=False)
        coord.config[coord_mod.CONF_FAN_MODE] = coord_mod.FAN_MODE_BOTH
        coord.hass.states.get = MagicMock(return_value=None)
        coord.fan.self_heal_ownership()
        coord.automation_engine.fan_owner.clear_stale_fan_ownership.assert_not_called()
        coord._emit_event.assert_not_called()


# ---------------------------------------------------------------------------------------------- Status: stuck / resumed


def _status_coordinator():
    from tools.sim_harness.build_coordinator import build_headless_coordinator  # noqa: PLC0415

    coord, _hass, scheduler, _ = build_headless_coordinator(
        config={"fan_mode": "disabled"},
        climate_entity="climate.thermostat",
        start_time=_NOW,
        skip_startup_coalesce=True,
    )
    return coord, scheduler


def test_status_names_an_override_whose_grace_ended_without_being_cleared():
    coord, scheduler = _status_coordinator()
    ae = coord.automation_engine
    ae._manual_override_active = True
    ae._grace_active = False
    with scheduler.installed():
        ae._grace_end_time = (scheduler.now() - timedelta(minutes=5)).isoformat()
        assert coord.status.automation_status().code == "override_stuck"
        ae._grace_end_time = (scheduler.now() + timedelta(minutes=5)).isoformat()  # not over yet: not stuck
        assert coord.status.automation_status().code != "override_stuck"


def test_status_after_a_door_resume_leaves_the_timing_to_the_fan_card_while_a_remote_timer_runs():
    coord, scheduler = _status_coordinator()
    ae = coord.automation_engine
    ae._grace_active = True
    ae._resumed_from_pause = True
    ae.fan_owner.remote_timer_hours = None
    with scheduler.installed():
        ae._grace_end_time = (scheduler.now() + timedelta(minutes=90)).isoformat()
        ae._grace_duration_seconds = 5400
        own = coord.status.automation_status()
        ae.fan_owner.remote_timer_hours = 2.0
        status = coord.status.automation_status()
    assert own.code == status.code == "resumed_door_window"
    assert str(own).startswith(str(status)) and len(str(own)) > len(str(status))  # the Fan card shows the timing
