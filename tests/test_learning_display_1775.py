"""Issue #1775: what the learning display and the stored rejection log say.

Occupant view: the Analysis card said "Passive windows: 5 kept, 100 skipped · last: Measurement interrupted" and the
Debug tab "skipped passive_decay: 100 or more". Almost all of those were normal ends of a passive or ventilation stretch
that the chart-log fit had already learned from; the 100 is the rolling buffer's size, not a lifetime count. Now:

- a stretch end is stored with the code ``stretch_ended`` and the free-text ``reason`` (additive key; old entries load
  without it);
- a deliberate re-open (``max_window_exceeded`` on a vent stretch that is still going) is not logged at all;
- ``observations.learning_health`` reports ``ended`` apart from the rejections and drops the ventilation-fan rows when
  no fan is configured;
- the end-of-day "no learning" warning names the reasons of the day's excluded heating/cooling cycles and points at the
  log line that cycle path really writes ("Thermal HVAC cycle excluded");
- the investigator context calls a stretch end an end, not a rejection.

The dashboard half (units, legacy line, "ended" wording): ``tests/learning_display_1775.mjs`` (run here when Node exists
and by CI's i18n step).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import ai_skills_context as asc
from custom_components.climate_advisor.const import (
    OBS_TYPE_HVAC_HEAT,
    OBS_TYPE_PASSIVE_DECAY,
    OBS_TYPE_VENT_FAN_DECAY,
    OBS_TYPE_VENT_WINDOW_DECAY,
    REJECT_ABANDONED,
    REJECT_STRETCH_ENDED,
)
from custom_components.climate_advisor.cycle_recording_live import CycleRecordingLive
from custom_components.climate_advisor.day_record_live import DayRecordLive
from custom_components.climate_advisor.observations_live import ObservationsLive  # noqa: E402
from tests.test_thermal_rejection import _get_coordinator_class, _make_coordinator_stub_for_rejection

ROOT = Path(__file__).resolve().parent.parent


def _seed(coord, obs_type: str) -> None:
    coord.observations._pending[obs_type] = {
        "obs_type": obs_type,
        "status": "monitoring",
        "samples": [
            {"indoor_temp_f": 70.0 + i * 0.1, "outdoor_temp_f": 50.0, "elapsed_minutes": i * 5.0} for i in range(3)
        ],
    }


class TestStoredReason:
    def test_every_new_event_stores_its_reason(self):
        coord = _make_coordinator_stub_for_rejection()
        _seed(coord, OBS_TYPE_PASSIVE_DECAY)
        coord.observations.abandon(OBS_TYPE_PASSIVE_DECAY, "hvac_started")
        ev = coord.observations._rejection_log[OBS_TYPE_PASSIVE_DECAY][-1]
        assert ev["reason"] == "hvac_started"
        assert ev["reason_code"] == REJECT_ABANDONED  # an unclassified end keeps the old code

    def test_a_new_abandoned_event_is_a_skip_but_an_old_one_reads_as_an_end(self):
        """HVAC starting with too few samples ends a passive stretch with NO chart-log fit: that is a skip, not an
        'ended normally'. Only an old ``abandoned`` entry (no ``reason`` key) on a stretch type reads as an end."""
        _get_coordinator_class()
        coord = _make_coordinator_stub_for_rejection()
        _seed(coord, OBS_TYPE_PASSIVE_DECAY)
        coord.observations._commit_if_sufficient(OBS_TYPE_PASSIVE_DECAY, "hvac_started")
        new = coord.observations._rejection_log[OBS_TYPE_PASSIVE_DECAY][-1]
        assert new["reason"] == "hvac_started" and new["reason_code"] == REJECT_ABANDONED
        assert not ObservationsLive._is_stretch_end(OBS_TYPE_PASSIVE_DECAY, new)
        assert ObservationsLive._is_stretch_end(
            OBS_TYPE_PASSIVE_DECAY, {"reason_code": REJECT_ABANDONED}
        )  # stored by <= 0.9.105
        assert not ObservationsLive._is_stretch_end(OBS_TYPE_HVAC_HEAT, {"reason_code": REJECT_ABANDONED})
        assert ObservationsLive._is_stretch_end(
            OBS_TYPE_VENT_FAN_DECAY, {"reason_code": REJECT_STRETCH_ENDED, "reason": "x"}
        )

    def test_record_false_leaves_no_event_but_still_drops_the_observation(self):
        coord = _make_coordinator_stub_for_rejection()
        _seed(coord, OBS_TYPE_VENT_WINDOW_DECAY)
        coord.observations.abandon(OBS_TYPE_VENT_WINDOW_DECAY, "max_window_exceeded", record=False)
        assert coord.observations._rejection_log == {}
        assert OBS_TYPE_VENT_WINDOW_DECAY not in coord.observations._pending
        coord.learning.save_state.assert_not_called()


def _vent_coord():
    _get_coordinator_class()
    coord = _make_coordinator_stub_for_rejection()
    coord.history_fits.fit_windows = MagicMock()
    coord.history_fits.fit_fan = MagicMock()
    coord.observations._elapsed_minutes = lambda obs, now: 5.0
    return coord


def _evaluate(coord, obs_type, **kw):
    args = {"fan_running": False, "vent_paused": False, "sensor_open": True, "hvac": False}
    args.update(kw)
    obs = coord.observations._pending[obs_type]
    coord.observations._evaluate_vent_split(
        obs_type, obs, obs["samples"], datetime(2026, 11, 30, 12, 0), 70.0,
        args["fan_running"], args["vent_paused"], args["sensor_open"], args["hvac"], args["hvac"],
    )  # fmt: skip


class TestStretchEnds:
    @pytest.mark.parametrize(
        "kw", [{"sensor_open": False}, {"hvac": True}, {"fan_running": True}, {"vent_paused": True}]
    )
    def test_a_vent_stretch_end_after_the_fit_is_a_stretch_end(self, kw):
        coord = _vent_coord()
        _seed(coord, OBS_TYPE_VENT_WINDOW_DECAY)
        _evaluate(coord, OBS_TYPE_VENT_WINDOW_DECAY, **kw)
        coord.history_fits.fit_windows.assert_called_once()
        ev = coord.observations._rejection_log[OBS_TYPE_VENT_WINDOW_DECAY][-1]
        assert ev["reason_code"] == REJECT_STRETCH_ENDED
        assert ev["reason"]

    def test_the_deliberate_reopen_is_not_logged(self):
        coord = _vent_coord()
        _seed(coord, OBS_TYPE_VENT_WINDOW_DECAY)
        coord.observations._elapsed_minutes = lambda obs, now: 10_000.0
        _evaluate(coord, OBS_TYPE_VENT_WINDOW_DECAY)
        coord.history_fits.fit_windows.assert_not_called()
        assert coord.observations._rejection_log == {}
        assert OBS_TYPE_VENT_WINDOW_DECAY not in coord.observations._pending


def _learning_health(*args, for_display=False, **kwargs):
    return _health_coord(*args, **kwargs).observations.learning_health(for_display=for_display)


def _health_coord(log, config=None, committed=()):
    cls = _get_coordinator_class()
    coord = object.__new__(cls)
    coord.observations._rejection_log = log
    coord.learning = MagicMock()
    coord.learning._state.thermal_observations = [{"hvac_mode": m} for m in committed]
    coord.learning._state.thermal_model_cache = {}
    if config is not None:
        coord.config = config
    return coord


class TestLearningHealth:
    def test_stretch_ends_are_counted_apart_from_rejections(self):
        log = {OBS_TYPE_PASSIVE_DECAY: [{"reason_code": REJECT_STRETCH_ENDED}] * 3 + [{"reason_code": "ols_bad_fit"}]}
        h = _health_coord(log, committed=["passive"]).observations.learning_health(for_display=True)[
            OBS_TYPE_PASSIVE_DECAY
        ]
        assert h["ended"] == 3
        assert h["attempts"] == 2  # 1 committed + 1 real rejection; the ends are not attempts that failed
        assert h["rejections"][REJECT_STRETCH_ENDED] == 3

    def test_old_abandoned_entries_on_a_stretch_type_count_as_ends_only_there(self):
        log = {
            OBS_TYPE_PASSIVE_DECAY: [{"reason_code": REJECT_ABANDONED}] * 4  # stored before 0.9.106, no "reason" key
            + [{"reason_code": REJECT_ABANDONED, "reason": "hvac_started"}],  # new: cut short before any fit
            OBS_TYPE_HVAC_HEAT: [{"reason_code": REJECT_ABANDONED}] * 2,
        }
        h = _health_coord(log).observations.learning_health(for_display=True)
        assert h[OBS_TYPE_PASSIVE_DECAY]["ended"] == 4  # the new abandoned (it has a reason) is not an end
        assert h[OBS_TYPE_HVAC_HEAT]["ended"] == 0
        assert h[OBS_TYPE_HVAC_HEAT]["attempts"] == 2

    def test_the_sensor_attribute_shape_is_unchanged(self):
        """The default call (the sensor attribute that automations may read) keeps its shape."""
        log = {
            OBS_TYPE_PASSIVE_DECAY: [
                {"reason_code": REJECT_STRETCH_ENDED, "reason": "x"},
                {"reason_code": "ols_bad_fit"},
            ],
            OBS_TYPE_VENT_FAN_DECAY: [],
        }
        h = _health_coord(log, {"fan_mode": "disabled"}, committed=["passive"]).observations.learning_health()
        assert "ended" not in h[OBS_TYPE_PASSIVE_DECAY]
        assert REJECT_STRETCH_ENDED not in h[OBS_TYPE_PASSIVE_DECAY]["rejections"]
        assert (
            h[OBS_TYPE_PASSIVE_DECAY]["attempts"] == 2
        )  # 1 committed + 1 rejection; the stretch_ended event is not a known code there
        assert OBS_TYPE_VENT_FAN_DECAY in h

    def test_no_fan_rows_when_fan_mode_is_disabled(self):
        log = {OBS_TYPE_VENT_FAN_DECAY: [{"reason_code": REJECT_STRETCH_ENDED}]}
        assert OBS_TYPE_VENT_FAN_DECAY not in _health_coord(log, {"fan_mode": "disabled"}).observations.learning_health(
            for_display=True
        )
        assert OBS_TYPE_VENT_FAN_DECAY in _health_coord(
            log, {"fan_mode": "whole_house_fan"}
        ).observations.learning_health(for_display=True)

    def test_the_pipeline_summary_counts_ends_apart_and_drops_the_fan_row(self):
        _get_coordinator_class()
        coord = _health_coord(
            {
                OBS_TYPE_PASSIVE_DECAY: [{"reason_code": REJECT_STRETCH_ENDED}] * 2 + [{"reason_code": "ols_bad_fit"}],
                OBS_TYPE_VENT_FAN_DECAY: [{"reason_code": REJECT_STRETCH_ENDED}],
            },
            {"fan_mode": "disabled"},
        )
        coord.observations._pending = {}
        s = coord.observations.pipeline_summary()
        assert s["rejection_log_counts"] == {OBS_TYPE_PASSIVE_DECAY: 3}
        assert s["rejection_log_ended"] == {OBS_TYPE_PASSIVE_DECAY: 2}


def _end_of_day_coord(log, day="2026-04-05", runtime=45.0):
    from custom_components.climate_advisor.learning import DailyRecord

    cls = _get_coordinator_class()
    coord = MagicMock()
    coord.config = {}
    coord.day_record = DayRecordLive(coord)
    coord.day_record.record = DailyRecord(
        date=day, day_type="cold", trend_direction="stable", hvac_runtime_minutes=runtime, thermal_session_count=0
    )
    coord.day_record._session_mode = None
    coord.day_record._hvac_on_since = None
    coord.day_record._thermostat_fan_only_on_since = None
    coord.comfort_score._last_check = None
    coord._outdoor_temp_history = []
    coord._indoor_temp_history = []
    coord.weather.hourly = []
    coord.observations = ObservationsLive(coord)
    coord.observations._rejection_log = log
    coord.day_record._structural_warned = False
    coord._emit_event = MagicMock()
    coord._executor_job = AsyncMock()
    coord.weather.async_refresh_hourly = AsyncMock()
    coord._async_save_state = AsyncMock()
    coord.cycles = CycleRecordingLive(coord)
    coord._async_end_of_day = types.MethodType(cls._async_end_of_day, coord)
    return coord


def _cycle_ev(code, ts):
    return {"reason_code": code, "timestamp": ts}


class TestEndOfDayWarning:
    LOG = {
        OBS_TYPE_HVAC_HEAT: [
            _cycle_ev("cycle_too_short", "2026-04-05T07:00:00+00:00"),
            _cycle_ev("cycle_too_short", "2026-04-05T08:00:00+00:00"),
            _cycle_ev("cycle_setpoint_change", "2026-04-05T09:00:00+00:00"),
            _cycle_ev("cycle_too_short", "2026-04-04T09:00:00+00:00"),  # another day
            {"reason_code": "abandoned", "timestamp": "2026-04-05T10:00:00+00:00"},  # not a cycle
        ]
    }

    def test_exclusions_for_the_day_are_counted_by_reason(self):
        coord = _end_of_day_coord(self.LOG)
        got = coord.cycles.exclusions_for_day("2026-04-05")
        assert got == {"cycle_too_short": 2, "cycle_setpoint_change": 1}

    def test_the_warning_names_the_reasons_and_the_real_log_line(self, caplog):
        coord = _end_of_day_coord(self.LOG)
        with caplog.at_level(logging.WARNING):
            asyncio.run(coord._async_end_of_day(MagicMock()))
        msg = next(r.getMessage() for r in caplog.records if "Thermal learning watchdog" in r.getMessage())
        assert "cycle_too_short x2" in msg and "cycle_setpoint_change x1" in msg
        assert "Thermal HVAC cycle excluded" in msg
        assert "Thermal obs abandoned" not in msg
        payload = coord._emit_event.call_args_list[0].args[1]
        assert payload["cycle_exclusions"] == {"cycle_too_short": 2, "cycle_setpoint_change": 1}

    def test_no_recorded_exclusions_is_said_plainly(self, caplog):
        coord = _end_of_day_coord({})
        with caplog.at_level(logging.WARNING):
            asyncio.run(coord._async_end_of_day(MagicMock()))
        msg = next(r.getMessage() for r in caplog.records if "Thermal learning watchdog" in r.getMessage())
        assert "none recorded" in msg
        assert coord._emit_event.call_args_list[0].args[1]["cycle_exclusions"] == {}

    STRUCTURAL = {
        OBS_TYPE_HVAC_HEAT: [
            _cycle_ev("cycle_too_short", "2026-04-05T07:00:00+00:00"),
            _cycle_ev("cycle_signal_below_resolution", "2026-04-05T08:00:00+00:00"),
        ]
    }

    def _watchdog(self, coord, caplog):
        from custom_components.climate_advisor.learning import DailyRecord

        caplog.clear()
        coord.day_record.record = DailyRecord(
            date="2026-04-05",
            day_type="cold",
            trend_direction="stable",
            hvac_runtime_minutes=45.0,
            thermal_session_count=0,
        )
        with caplog.at_level(logging.INFO):
            asyncio.run(coord._async_end_of_day(MagicMock()))
        return [r for r in caplog.records if "Thermal learning watchdog" in r.getMessage()]

    def test_structural_only_warns_once_then_info_and_says_not_a_fault(self, caplog):
        """Issue #1532: only too-short / below-resolution cycles: WARNING the first day, INFO after, never 'fault'."""
        coord = _end_of_day_coord(self.STRUCTURAL)
        first = self._watchdog(coord, caplog)
        assert [r.levelno for r in first] == [logging.WARNING]
        assert "not a fault" in first[0].getMessage() and "cycle_too_short x1" in first[0].getMessage()
        second = self._watchdog(coord, caplog)
        assert [r.levelno for r in second] == [logging.INFO]
        assert "not a fault" in second[0].getMessage()
        # the event still goes out every night
        assert coord._emit_event.call_count == 2

    def test_one_fault_like_reason_keeps_the_warning_every_night(self, caplog):
        coord = _end_of_day_coord(self.LOG)  # includes cycle_setpoint_change
        assert [r.levelno for r in self._watchdog(coord, caplog)] == [logging.WARNING]
        assert [r.levelno for r in self._watchdog(coord, caplog)] == [logging.WARNING]

    def test_nothing_recorded_is_not_called_structural(self, caplog):
        coord = _end_of_day_coord({})
        got = self._watchdog(coord, caplog)
        assert [r.levelno for r in got] == [logging.WARNING]
        assert "not a fault" not in got[0].getMessage()

    def test_the_activity_row_lists_the_reasons(self):
        _label, settings = asc.EVENT_RENDERERS["thermal_learning_no_observations"](
            {"hvac_runtime_minutes": 45.0, "cycle_exclusions": {"cycle_setpoint_change": 1, "cycle_too_short": 2}},
            "fahrenheit",
        )
        assert "cycles excluded today: Heating or cooling cycle was too short to measure (×2)" in settings

    def test_an_old_event_without_the_key_still_renders(self):
        _label, settings = asc.EVENT_RENDERERS["thermal_learning_no_observations"](
            {"hvac_runtime_minutes": 45.0}, "fahrenheit"
        )
        assert "cycles excluded" not in settings


class TestInvestigatorContext:
    def _ctx(self, health):
        coord = MagicMock()
        coord.observations.learning_health.return_value = health
        coord.learning.get_thermal_model.return_value = {"k_active_heat": 1.0, "k_active_cool": 1.0}
        coord.observations.pipeline_summary.return_value = {"pending": [], "rejection_log_counts": {}}
        coord.predictions.decision_rates_summary.return_value = []
        return asyncio.run(asc.build_thermal_pipeline_context(MagicMock(), coord))

    def test_stretch_ends_are_not_rejections_or_failures(self):
        health = {
            OBS_TYPE_PASSIVE_DECAY: {
                "committed": 5,
                "ended": 100,
                "rejections": {REJECT_STRETCH_ENDED: 100},
                "skips": {},
                "skipped": 0,
            }
        }
        ctx = self._ctx(health)
        assert "passive_decay: 5 committed, 0 rejected" in ctx
        assert "stretches that ended normally (fitted from the chart log, not rejections): 100" in ctx
        assert "quality failures" not in ctx.split("passive_decay:")[1].split("solar_gain")[0]

    def test_a_real_rejection_still_counts_beside_the_ends(self):
        health = {
            OBS_TYPE_PASSIVE_DECAY: {
                "committed": 1,
                "ended": 2,
                "rejections": {REJECT_STRETCH_ENDED: 2, "ols_bad_fit": 3},
                "skips": {"ols_bad_fit": 3},
                "skipped": 3,
            }
        }
        ctx = self._ctx(health)
        assert "1 committed, 3 rejected" in ctx
        assert "quality failures: 3 (ols_bad_fit x3)" in ctx


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_dashboard_display_checks_pass():
    r = subprocess.run(
        ["node", str(ROOT / "tests" / "learning_display_1775.mjs")], capture_output=True, text=True, timeout=120
    )  # noqa: S603, S607
    assert r.returncode == 0, r.stderr + r.stdout
