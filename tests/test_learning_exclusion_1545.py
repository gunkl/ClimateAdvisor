"""Issue #1545: the per-zone "Thermal learning" switch and the one learning-exclusion mask.

Occupant story: a household heats with two Daikin heat pumps for a week instead of the pellet boiler. The furnace's
thermal models (v3, v4, the cycle model, the emitter model) would learn the heat pumps' heat as the house's own, and
the owner saw v4's heat-loss coefficient and heating rate drift in a few nights. They switch "Thermal learning" off
(an automation does it while the pumps run): the models keep every value and keep predicting, nothing is learned, the
chart rows written meanwhile are marked so no later refit learns from that stretch either, and after the switch is
turned back on the stretch is extended by an hour (the pumps' heat lingers). The "Enable Learning" option off now
stops the same paths (v4 included). Everything here goes through ONE resolver, ``learning_exclusion()``.

Each behaviour test fails with the corresponding gate reverted (see the PR report for the revert-proof runs).
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import cycle_model as cm  # noqa: E402
from custom_components.climate_advisor import i18n  # noqa: E402
from custom_components.climate_advisor import learning_exclusion as lx  # noqa: E402
from custom_components.climate_advisor.ai_skills_context import _NO_DEDUP, EVENT_RENDERERS  # noqa: E402
from custom_components.climate_advisor.chart_live import ChartLive
from custom_components.climate_advisor.chart_log import ChartStateLog  # noqa: E402
from custom_components.climate_advisor.const import CYCLE_FLAG_EXCLUDED  # noqa: E402
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: E402
from custom_components.climate_advisor.cycle_recorder import CycleRecorder  # noqa: E402
from custom_components.climate_advisor.history_fits_live import HistoryFitsLive  # noqa: E402
from custom_components.climate_advisor.predictor_v4 import _row_learn_excluded, samples_from_chart_log  # noqa: E402

COORD = "custom_components.climate_advisor.coordinator"
PAUSE = "custom_components.climate_advisor.learning_pause_live"
FITS = "custom_components.climate_advisor.history_fits_live"
T0 = _dt.datetime(2026, 12, 6, 12, 0, tzinfo=_dt.UTC)


def _at(minutes: float) -> _dt.datetime:
    return T0 + _dt.timedelta(minutes=minutes)


# --------------------------------------------------------------------------------------------- the pure resolver


def _resolve(pause=None, now=T0, *, learning=True, recal=False):
    return lx.resolve(pause, now, learning_enabled=learning, recal_active=recal)


def test_nothing_excluded_by_default():
    assert _resolve() == frozenset()
    assert _resolve(lx.ThermalLearningPause()) == frozenset()


def test_resolver_reason_matrix():
    off = lx.ThermalLearningPause()
    off.turn_off(T0)
    assert _resolve(off) == {"paused"}
    assert _resolve(lx.ThermalLearningPause(), learning=False) == {"learning_off"}
    assert _resolve(lx.ThermalLearningPause(), recal=True) == {"recal"}
    assert _resolve(off, learning=False, recal=True) == {"paused", "learning_off", "recal"}
    assert _resolve(off, learning=False) == {"paused", "learning_off"}
    assert lx.row_field(frozenset({"recal", "paused"})) == ["paused", "recal"]
    assert lx.row_field(frozenset()) is None


def test_after_heat_tail_keeps_paused_for_an_hour_after_the_switch_is_turned_on():
    pause = lx.ThermalLearningPause()
    assert pause.turn_off(T0) and not pause.turn_off(_at(5))  # a repeat changes nothing
    assert _resolve(pause, _at(120)) == {"paused"}
    assert pause.turn_on(_at(120)) and not pause.turn_on(_at(121))
    assert pause.tail_until == _at(120) + _dt.timedelta(seconds=lx.PAUSE_TAIL_S)
    assert lx.PAUSE_TAIL_S == 3600
    assert _resolve(pause, _at(120 + 59)) == {"paused"}  # still in the tail
    assert pause.in_tail(_at(120 + 59)) and not pause.tail_ended(_at(120 + 59))
    assert _resolve(pause, _at(120 + 60)) == frozenset()  # tail over
    assert pause.tail_ended(_at(120 + 60))
    pause.clear_tail()
    assert not pause.tail_ended(_at(500)) and pause.tail_until is None


def test_switching_off_inside_the_tail_restarts_it_from_the_next_turn_on():
    pause = lx.ThermalLearningPause()
    pause.turn_off(T0)
    pause.turn_on(_at(10))
    pause.turn_off(_at(20))
    assert pause.tail_until is None and pause.off_since == _at(20)
    pause.turn_on(_at(30))
    assert pause.tail_until == _at(90)


def test_restart_restores_the_pause_and_the_tail():
    pause = lx.ThermalLearningPause()
    pause.turn_off(T0)
    restored = lx.ThermalLearningPause.from_state(pause.to_state())
    assert restored.enabled is False and restored.off_since == T0 and _resolve(restored, _at(1000)) == {"paused"}
    pause.turn_on(_at(30))
    restored = lx.ThermalLearningPause.from_state(pause.to_state())
    assert restored.enabled is True and restored.tail_until == _at(90)
    assert _resolve(restored, _at(60)) == {"paused"} and _resolve(restored, _at(91)) == frozenset()


@pytest.mark.parametrize(
    "raw",
    [None, "x", 5, {}, {"enabled": True, "off_since": "garbage", "tail_until": "2026-12-06T12:00:00"}],
)
def test_malformed_or_missing_state_reads_as_learning_on(raw):
    pause = lx.ThermalLearningPause.from_state(raw)
    assert pause.enabled is True and pause.off_since is None and pause.tail_until is None  # naive stamp ignored


def test_reminder_clock_counts_only_while_off():
    pause = lx.ThermalLearningPause()
    assert not pause.off_longer_than(T0, 10)
    pause.turn_off(T0)
    assert not pause.off_longer_than(_at(60 * 24 * 7), lx.PAUSE_REMINDER_AFTER_S)  # exactly 7 days: not yet
    assert pause.off_longer_than(_at(60 * 24 * 7 + 1), lx.PAUSE_REMINDER_AFTER_S)
    stamp_less = lx.ThermalLearningPause(enabled=False)
    assert not stamp_less.off_longer_than(_at(10**6), 1)


def test_row_reader_tolerates_absence_unknown_reasons_and_the_legacy_recal_field():
    assert lx.reasons_from_row({}) == frozenset()
    assert lx.reasons_from_row({"learn_excl": ["paused", "heat_source:fireplace", "", 7]}) == {
        "paused",
        "heat_source:fireplace",
    }
    assert lx.reasons_from_row({"learn_excl": "paused"}) == frozenset()  # not a list
    assert lx.reasons_from_row({"recal_false": ["climate.x"]}) == {"recal"}  # before learn_excl existed (#1676)
    assert lx.reasons_from_row({"recal_false": []}) == frozenset()
    assert lx.row_is_excluded({"learn_excl": ["second_source"]}) is True
    assert lx.row_is_excluded({"recal_false": ["climate.x"]}) is False  # legacy rows keep their per-sensor handling
    assert lx.row_is_excluded({"learn_excl": []}) is False and lx.row_is_excluded({}) is False


@pytest.mark.parametrize(
    "row",
    [
        {},
        {"learn_excl": []},
        {"learn_excl": ["paused"]},
        {"learn_excl": ["x_future"]},
        {"learn_excl": "paused"},
        {"learn_excl": [1]},
    ],
)
def test_v4_and_the_resolver_module_agree_on_what_a_marked_row_is(row):
    assert _row_learn_excluded(row) == lx.row_is_excluded(row)


def test_blocks_fits_only_for_paused_and_learning_off():
    assert lx.blocks_fits(frozenset({"paused"})) and lx.blocks_fits(frozenset({"learning_off", "recal"}))
    assert not lx.blocks_fits(frozenset({"recal"})) and not lx.blocks_fits(frozenset())


# --------------------------------------------------------------------------------------------- the coordinator


class Env:
    """A bare coordinator (``__new__``) with just the attributes the learning paths read."""

    def __init__(self, *, learning=True, recal=False, paused=False, now=T0):
        coord = object.__new__(ClimateAdvisorCoordinator)
        self.now = now
        coord.hass = MagicMock()
        coord.config = {"learning_enabled": learning, "temp_unit": "fahrenheit", "climate_entity": "climate.t"}
        coord._entry_id = "01ABC"
        coord.learning_pause._pause = lx.ThermalLearningPause()
        coord.learning_pause._reminded = False
        coord.recalibration.watch.active = recal
        coord.swing._coasts = {"heat": {"off_dt": T0}}
        coord.swing._cycles = {"heat": {"ts": T0.isoformat()}}
        coord.observations._pending = {"hvac_heat": {"obs_id": "a"}}
        coord.cycles.gap = MagicMock()
        coord._spawn = MagicMock()
        coord._async_save_state = MagicMock(return_value="save-coro")
        coord._shut_down = False
        coord._ha_stopping = False
        coord._indoor_zone_title = lambda: "Zone 1"  # type: ignore[method-assign]
        coord._zone_log_id = lambda: "Zone 1"  # type: ignore[method-assign]
        coord.async_update_listeners = MagicMock()
        self.emitted: list[tuple[str, dict]] = []
        coord._emit_event = lambda kind, data: self.emitted.append((kind, data))  # type: ignore[method-assign]
        self.ir = MagicMock()
        self.coord = coord
        if paused:
            coord.learning_pause._pause.turn_off(now)

    def patches(self):
        return (
            patch(f"{COORD}.dt_util.now", side_effect=lambda: self.now),
            patch(f"{PAUSE}.ir", self.ir),
        )

    def run(self, coro):
        with self.patches()[0], self.patches()[1]:
            return asyncio.run(coro)

    def kinds(self):
        return [k for k, _ in self.emitted]


def test_resolver_on_the_coordinator_asks_one_place():
    with patch(f"{COORD}.dt_util.now", return_value=T0):
        assert Env().coord.learning_pause.exclusion() == frozenset()
        assert Env(paused=True).coord.learning_pause.exclusion() == {"paused"}
        assert Env(learning=False).coord.learning_pause.exclusion() == {"learning_off"}
        assert Env(recal=True).coord.learning_pause.exclusion() == {"recal"}
        assert Env(paused=True, learning=False, recal=True).coord.learning_pause.exclusion() == {
            "paused",
            "learning_off",
            "recal",
        }
        assert Env().coord.chart.learn_excl() is None
        assert Env(paused=True, recal=True).coord.chart.learn_excl() == ["paused", "recal"]
        # only paused and learning_off stop the refits; a recalibration only withholds its own readings
        assert Env(recal=True).coord.learning_pause.fits_blocked() is False
        assert Env(paused=True).coord.learning_pause.fits_blocked() is True
        assert Env(learning=False).coord.learning_pause.fits_blocked() is True


def test_resolver_never_raises_and_reads_a_bare_coordinator_as_learning_on():
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.config = {}
    with patch(f"{COORD}.dt_util.now", return_value=T0):
        assert coord.learning_pause.exclusion() == frozenset()  # no pause object, no recal state
    coord.config = None  # broken config: the failure is swallowed
    with patch(f"{COORD}.dt_util.now", return_value=T0):
        assert coord.learning_pause.exclusion() == frozenset()


def test_learning_inputs_read_nothing_while_excluded():
    env = Env(paused=True)
    reading = SimpleNamespace(primary_value=68.0, companion_entity=None)
    env.coord.readings.indoor_reading = lambda: reading  # type: ignore[method-assign]
    with patch(f"{COORD}.dt_util.now", return_value=T0):
        assert env.coord.learning_pause.indoor_f() is None
        assert env.coord.cycles.indoor_f() == 68.0  # the recorder still sees the real reading, flagged excluded
        env.coord.learning_pause._pause.turn_on(T0)
        assert env.coord.learning_pause.indoor_f() is None  # the tail
    with patch(f"{COORD}.dt_util.now", return_value=_at(61)):
        assert env.coord.learning_pause.indoor_f() == 68.0
    recal = Env(recal=True)
    recal.coord.readings.indoor_reading = lambda: reading  # type: ignore[method-assign]
    with patch(f"{COORD}.dt_util.now", return_value=T0):
        assert recal.coord.learning_pause.indoor_f() is None and recal.coord.cycles.indoor_f() is None


def test_switch_off_pauses_closes_windows_announces_and_saves():
    env = Env()
    env.coord.chart.add_occupancy_row = MagicMock()  # type: ignore[method-assign]
    env.run(env.coord.learning_pause.async_set(False))
    assert env.coord.learning_pause.enabled is False
    assert env.kinds() == ["thermal_learning_paused"]
    assert env.coord.swing._coasts == {} and env.coord.swing._cycles == {} and env.coord.observations._pending == {}
    # a distinct cut reason: the recorder must not claim the thermostat went unavailable
    env.coord.cycles.gap.assert_called_once_with("learning_excluded")
    env.coord.chart.add_occupancy_row.assert_called_once_with(None)  # a marked row at the moment of the pause
    env.coord._spawn.assert_called_once_with("save-coro")
    env.run(env.coord.learning_pause.async_set(False))  # a repeat does nothing
    assert env.kinds() == ["thermal_learning_paused"]
    status = env.coord.learning_pause.status(T0)
    assert status == {
        "switch_on": False,
        "excluded": True,
        "reasons": ["paused"],
        "paused_since": T0.isoformat(),
        "tail_until": None,
    }


def test_switch_on_starts_the_tail_and_the_tick_announces_its_end_once():
    env = Env(paused=True)
    env.run(env.coord.learning_pause.async_set(True))
    assert env.kinds() == ["thermal_learning_resumed"]
    assert env.emitted[0][1]["tail_s"] == lx.PAUSE_TAIL_S
    status = env.coord.learning_pause.status(T0)
    assert status["switch_on"] is True and status["excluded"] is True and status["reasons"] == ["paused"]
    assert status["tail_until"] == _at(60).isoformat()
    env.coord.learning_pause.tick(_at(30))
    assert env.kinds() == ["thermal_learning_resumed"]
    env.coord.learning_pause.tick(_at(61))
    env.coord.learning_pause.tick(_at(66))
    assert env.kinds() == ["thermal_learning_resumed", "thermal_learning_pause_ended"]
    assert env.coord.learning_pause._pause.tail_until is None
    env.coord.async_update_listeners.assert_called()
    assert env.coord.learning_pause.status(_at(70))["excluded"] is False


def test_seven_day_reminder_is_raised_once_and_cleared_when_the_switch_is_turned_on():
    env = Env(paused=True)
    env.run(env.coord.learning_pause.async_set(True)) if False else None
    with patch(f"{PAUSE}.ir", env.ir), patch(f"{COORD}.dt_util.as_local", side_effect=lambda d: d):
        env.coord.learning_pause.tick(_at(60 * 24 * 7 - 1))
        env.ir.async_create_issue.assert_not_called()  # not yet a week
        env.coord.learning_pause.tick(_at(60 * 24 * 7 + 5))
        env.coord.learning_pause.tick(_at(60 * 24 * 7 + 10))
        assert env.ir.async_create_issue.call_count == 1  # once
        args, kwargs = env.ir.async_create_issue.call_args
        assert args[2] == "thermal_learning_paused_01ABC"
        assert kwargs["translation_key"] == "thermal_learning_paused" and kwargs["is_fixable"] is False
        assert kwargs["is_persistent"] is True and kwargs["translation_placeholders"]["zone"] == "Zone 1"
        assert kwargs["translation_placeholders"]["date"]
        env.run(env.coord.learning_pause.async_set(True))
    env.ir.async_delete_issue.assert_called_with(env.coord.hass, "climate_advisor", "thermal_learning_paused_01ABC")
    assert env.coord.learning_pause._reminded is False


def test_reminder_failures_never_raise():
    env = Env(paused=True)
    env.ir.async_create_issue.side_effect = RuntimeError("registry down")
    env.ir.async_delete_issue.side_effect = RuntimeError("registry down")
    with patch(f"{PAUSE}.ir", env.ir):
        env.coord.learning_pause.tick(_at(60 * 24 * 8))
        env.coord.learning_pause._clear_reminder()


def test_per_zone_isolation():
    a, b = Env(paused=True), Env()
    with patch(f"{COORD}.dt_util.now", return_value=T0):
        assert a.coord.learning_pause.exclusion() == {"paused"} and b.coord.learning_pause.exclusion() == frozenset()
        assert a.coord.learning_pause.fits_blocked() and not b.coord.learning_pause.fits_blocked()


# --------------------------------------------------------------------------------------------- learning paths gated


def test_hvac_observation_does_not_start_while_excluded():
    for env in (Env(paused=True), Env(learning=False), Env(recal=True)):
        env.coord.learning = MagicMock()
        env.coord.observations._pending = {}
        env.run(env.coord.observations.start_hvac("heat"))
        assert env.coord.observations._pending == {}
        assert env.coord.learning.mock_calls == []


def test_observation_sampling_stops_while_excluded():
    env = Env(paused=True)
    env.coord.learning = MagicMock()
    env.coord.automation_engine = MagicMock()
    env.coord._last_outdoor_temp = 40.0
    with env.patches()[0]:
        env.coord.observations.sample()
    env.coord.hass.states.get.assert_not_called()  # it returned before reading anything


def test_commit_drops_the_observation_instead_of_fitting_it_while_blocked():
    env = Env(paused=True)
    env.coord.observations._pending = {"hvac_heat": {"obs_id": "a"}}
    env.coord.learning = MagicMock()
    env.coord._executor_job = AsyncMock()
    env.run(env.coord.observations._commit("hvac_heat"))
    assert env.coord.observations._pending == {}
    env.coord.learning._commit_event_from_dict.assert_not_called()


def _thermostat(action, setpoint=70.0):
    return SimpleNamespace(
        state="heat", attributes={"hvac_action": action, "temperature": setpoint, "current_temperature": 68.0}
    )


def _swing_env(**kw):
    env = Env(**kw)
    c = env.coord
    c.swing._cycles = {}
    c.swing._coasts = {}
    c.swing._last_off_ts = {}
    c.swing._last_setpoint_change_ts = None
    c.readings.indoor_reading = lambda: SimpleNamespace(primary_value=68.0, companion_entity=None)  # type: ignore[method-assign]
    c.readings.primary_indoor_entity = lambda: "sensor.x"  # type: ignore[method-assign]
    c._executor_job = AsyncMock()
    c.learning = MagicMock()
    return env


def test_swing_and_coast_windows_do_not_open_while_excluded_and_open_when_not():
    free = _swing_env()
    free.run(free.coord.swing.async_note_edges(_thermostat("idle"), _thermostat("heating")))
    assert "heat" in free.coord.swing._cycles  # control: the same edge opens a candidate when learning is on
    for env in (_swing_env(paused=True), _swing_env(learning=False)):
        env.coord.swing._cycles = {"heat": {"stale": 1}}
        env.coord.swing._coasts = {"heat": {"stale": 1}}
        env.run(env.coord.swing.async_note_edges(_thermostat("idle"), _thermostat("heating")))
        assert env.coord.swing._cycles == {} and env.coord.swing._coasts == {}


def test_swing_cycle_closing_while_excluded_records_nothing():
    env = _swing_env(paused=True)
    env.coord.swing._cycles = {"heat": {"ts": T0.isoformat(), "setpoint_f": 70.0}}
    env.run(env.coord.swing._close_cycle("heat", _thermostat("idle"), T0))
    assert env.coord.swing._cycles == {}
    env.coord.learning.record_swing_audit.assert_not_called()
    env.coord.learning.record_swing_sample.assert_not_called()


def test_coast_feed_drops_open_windows_while_excluded():
    env = _swing_env(paused=True)
    env.coord.swing._coasts = {"heat": {"x": 1}}
    with env.patches()[0]:
        assert env.coord.swing.feed_coast(T0) is False
    assert env.coord.swing._coasts == {}
    free = _swing_env()
    free.coord.swing._coasts = {"heat": {"x": 1}}
    with patch("custom_components.climate_advisor.swing_live.coast_feed", return_value=[]) as feed, free.patches()[0]:
        free.coord.swing.feed_coast(T0)
    feed.assert_called_once()  # control: with learning on the windows are fed


def test_cycle_recorder_stamps_the_excluded_flag_only_for_pause_and_learning_off():
    for kw, want in ((dict(paused=True), True), (dict(learning=False), True), (dict(recal=True), False), ({}, False)):
        env = Env(**kw)
        env.coord.cycles.recorder = MagicMock()
        env.coord.cycles.enabled = lambda: True  # type: ignore[method-assign]
        env.coord.cycles._flag_state = lambda: (False, False, False)  # type: ignore[method-assign]
        env.coord.cycles._collect = MagicMock()
        with env.patches()[0]:
            env.coord.cycles.flags()
        assert env.coord.cycles.recorder.flags.call_args.kwargs == {"excluded": want}, kw


def test_cycle_refits_wait_while_blocked_and_run_when_not():
    for env, due in ((Env(), ["heat"]), (Env(paused=True), []), (Env(learning=False), [])):
        env.coord.cycles._pending = {"heat": {"n": 3, "eligible": 3}}
        env.coord.cycles._last_refit = {}
        env.coord.learning = SimpleNamespace(_state=SimpleNamespace(thermal_model_cache={}))
        with env.patches()[0]:
            assert env.coord.cycles._refit_due_modes(T0.timestamp()) == due


def test_cycle_startup_refit_is_skipped_while_paused():
    for env, ran in ((Env(), True), (Env(paused=True), False)):
        c = env.coord
        c.cycles._lock = lambda: asyncio.Lock()  # type: ignore[method-assign]
        c.cycles.store = MagicMock()
        c.cycles.store.has_cycles.return_value = True
        c.cycles._pending, c.cycles._last_refit = {}, {}
        c.cycles._refit = AsyncMock()
        c.cycles._save_due = lambda ts: False  # type: ignore[method-assign]
        c._executor_job = AsyncMock()
        c.learning = SimpleNamespace(_state=SimpleNamespace(thermal_model_cache={}))
        env.run(c.cycles._process([], startup=True))
        assert c.cycles._refit.await_count == (2 if ran else 0)


def _v4_env(**kw):
    env = Env(**kw)
    c = env.coord
    c.v4.fit_running = False
    c.v4._night_replay_running = False
    c.v4._last_fit_attempt = None
    c.predictions.engine_running = lambda engine: True  # type: ignore[method-assign]
    c.v4._stamp_attempt = MagicMock()
    c.v4._run_fit = MagicMock(return_value=SimpleNamespace(close=MagicMock()))
    c.v4._night_replay_task = MagicMock(return_value=SimpleNamespace(close=MagicMock()))
    c._spawn = MagicMock(return_value="task")
    c.emitter.active = lambda: True  # type: ignore[method-assign]
    c.emitter.store = MagicMock()
    c.emitter.fit_running = False
    c.emitter._fit_pending = None
    c.emitter._run_fit = MagicMock(return_value=SimpleNamespace(close=MagicMock()))
    return env


@pytest.mark.parametrize("kw", [dict(paused=True), dict(learning=False)])
def test_no_v4_refit_of_any_kind_while_paused_or_learning_is_off(kw):
    env = _v4_env(**kw)
    c = env.coord
    with patch("custom_components.climate_advisor.v4_shadow.predictor_available", return_value=True), env.patches()[0]:
        for reason in (
            "nightly",
            "first",
            "retry",
            "v4_display",
        ):  # the nightly timer, first fit, retry and display fit
            assert c.v4.start_fit(reason) is False
        assert c.v4._start_night_replay("night_replay") is False
        assert c.emitter.start_fit("nightly") is False
    c._spawn.assert_not_called()
    assert c.v4._last_fit_attempt is None  # nothing stamped: the first fit after the pause is prompt
    c.v4._stamp_attempt.assert_not_called()


def test_the_same_v4_and_emitter_fits_run_when_learning_is_on():
    env = _v4_env()
    c = env.coord
    with patch("custom_components.climate_advisor.v4_shadow.predictor_available", return_value=True), env.patches()[0]:
        assert c.v4.start_fit("nightly") is True
        c.v4.fit_running = False
        assert c.v4._start_night_replay("night_replay") is True
        c.v4._night_replay_running = False
        assert c.emitter.start_fit("nightly") is True


def test_the_nightly_timer_skips_both_fits_while_paused():
    env = _v4_env(paused=True)
    c = env.coord
    c.emitter.start_fit = MagicMock(wraps=c.emitter.start_fit)
    with patch("custom_components.climate_advisor.v4_shadow.predictor_available", return_value=True), env.patches()[0]:
        env.run(c.v4._nightly_fit())
    c._spawn.assert_not_called()


def test_predictions_keep_running_while_paused():
    """Stored models keep predicting: the model cache the decisions and the chart read is still refreshed."""
    env = Env(paused=True)
    c = env.coord
    c.automation_engine = SimpleNamespace(thermal_model=None)
    c.learning = MagicMock()
    c.learning.get_thermal_model.return_value = {"heating_rate_f_per_hour": 2.5, "confidence": "high"}
    c._last_outdoor_temp = 40.0
    c.predictions.solar_phase_offset = None
    with env.patches()[0]:
        c.predictions.refresh_thermal_model()
    c.learning.get_thermal_model.assert_called_once()
    assert c.predictions.thermal_model["heating_rate_f_per_hour"] == 2.5


# --------------------------------------------------------------------------------------------- chart rows


def test_chart_row_carries_learn_excl_only_when_given_and_old_rows_still_load(tmp_path):
    log = ChartStateLog(tmp_path)
    log.append(hvac="idle", fan=False, indoor=70.0, outdoor=50.0, learn_excl=["paused"], ts=_at(0).isoformat())
    log.append(hvac="idle", fan=False, indoor=70.0, outdoor=50.0, ts=_at(5).isoformat())
    log.append(hvac="idle", fan=False, indoor=70.0, outdoor=50.0, learn_excl=[], ts=_at(10).isoformat())
    rows = log._entries
    assert rows[0]["learn_excl"] == ["paused"] and "learn_excl" not in rows[1] and "learn_excl" not in rows[2]


def test_every_chart_row_site_writes_the_mask():
    """The five chart_log write sites all pass ``learn_excl`` (a new site that forgets it would leak a period)."""
    import inspect
    import re

    src = inspect.getsource(sys.modules[ChartLive.__module__])
    sites = re.findall(
        r"recal_false=self\.host\.recalibration\.false_entities\(\),\s*learn_excl=self\.learn_excl\(\),", src
    )
    assert len(sites) == src.count("recal_false=self.host.recalibration.false_entities()") == 5


def _clean_row(minute, indoor=68.0, **extra):
    row = {
        "ts": _at(minute).isoformat(),
        "hvac": "idle",
        "indoor": indoor,
        "outdoor": 40.0,
        "pred_outdoor": 40.0,
        "indoor_sensors": {"sensor.x": indoor},
        "lower": 68.0,
        "upper": 74.0,
        "setpoint": 68.0,
    }
    row.update(extra)
    return row


def _samples(rows):
    return samples_from_chart_log(rows, tz=_dt.UTC, primary="sensor.x")


def test_v4_samples_hard_break_at_a_marked_row():
    rows = [_clean_row(m, 68.0 + m * 0.01) for m in range(0, 180, 5)]
    for r in rows:
        if 60 <= (_dt.datetime.fromisoformat(r["ts"]) - T0).total_seconds() / 60 < 90:
            r["learn_excl"] = ["paused"]
    clean = _samples([r for r in rows if "learn_excl" not in r])
    samples = _samples(rows)
    stamps = [s.ts for s in samples]
    # no sample inside the marked stretch, and the step after it is dropped too (a hard break, not a join)
    assert not [s for s in stamps if _at(60) <= s < _at(90)]
    assert _at(90) not in stamps and _at(105) in stamps
    for s, nxt in zip(samples, samples[1:], strict=False):
        if s.ts < _at(60) <= nxt.ts:
            assert nxt.ts - s.ts > _dt.timedelta(minutes=15)  # consumers check consecutive 15-minute steps
    assert len(samples) < len(clean) + 3


def test_a_marked_row_forgets_the_held_readings_so_nothing_is_carried_across_it():
    """The carry-forward defect: a masked row used to leave the last good readings standing for up to 2 hours, so the
    fit saw values from before the mark presented as readings after it."""
    rows = [
        _clean_row(0),
        _clean_row(10),
        _clean_row(20, 80.0, learn_excl=["paused"]),
        _clean_row(25, 80.0, learn_excl=["paused"]),
    ]
    # the first row after the mark is sparse: it carries an indoor reading and an hvac action, no outdoor, no sensors
    rows += [{"ts": _at(m).isoformat(), "hvac": "idle", "indoor": 70.0} for m in range(40, 100, 5)]
    after = [s for s in _samples(rows) if s.ts >= _at(40)]
    assert after, "a step after the mark must still be emitted"
    for s in after:
        assert s.outdoor_f is None  # not the 40 F held from before the mark
        assert s.readings.get("sensor.x") != 68.0  # not the 68 F sensor value held from before the mark
        assert s.readings["_ca"] == 70.0  # the post-mark row's own reading is used


def test_legacy_recal_false_rows_keep_their_per_sensor_handling():
    """Rows written before learn_excl existed (recal_false only) are read as before: not rewritten, not hard-broken."""
    rows = [
        _clean_row(-25),
        _clean_row(5, 75.0, recal_false=["sensor.x"]),
        _clean_row(25, 75.0, recal_false=["sensor.x"]),
    ]
    late = [s for s in _samples(rows) if s.ts >= _at(15)]
    assert late and all(s.readings["sensor.x"] == 68.0 for s in late)  # the #1676 behaviour (pinned by its own tests)


def test_unmarked_rows_and_unknown_reasons_are_read_as_documented():
    rows = [_clean_row(m) for m in range(0, 90, 5)]
    clean = [s.ts for s in _samples(rows)]
    assert _at(30) in clean and _at(45) in clean  # old rows without the field load and make samples (real grid points)
    rows[6]["learn_excl"] = ["heat_source:fireplace"]  # a reason a later version writes: still a hard mask
    marked = [s.ts for s in _samples(rows)]
    assert _at(30) not in marked and _at(45) not in marked  # the marked step and the one after it
    assert _at(15) in marked and _at(60) in marked


def _recal_rows(*, new_style: bool):
    """Clean rows, then rows 20..40 min while the thermostat (sensor.x) reads falsely high and sensor.y stays good."""
    rows = []
    for m in range(0, 20, 5):
        rows.append(_clean_row(m, indoor_sensors={"sensor.x": 68.0, "sensor.y": 69.0}))
    for m in range(20, 45, 5):
        extra = {"recal_false": ["sensor.x"], "learn_excl": ["recal"]} if new_style else {"recal_false": ["sensor.x"]}
        rows.append(_clean_row(m, 75.0, indoor_sensors={"sensor.x": 75.0, "sensor.y": 69.5}, **extra))
    for m in range(45, 90, 5):
        rows.append(_clean_row(m, indoor_sensors={"sensor.x": 68.5, "sensor.y": 69.0}))
    return rows


def test_a_recal_only_row_keeps_the_good_sensors_and_does_not_hold_the_thermostat_node():
    """Issue #1676 kept the non-thermostat sensors during a recalibration: a ``recal``-only mask must not hard-break the
    row. The thermostat's node must not be carried across the masked span at its pre-recal value either."""
    samples = _samples(_recal_rows(new_style=True))
    inside = [s for s in samples if _at(25) <= s.ts <= _at(40)]
    assert inside, "a recal row is not a hard break: the span still makes samples"
    for s in inside:
        assert s.readings.get("sensor.y") == 69.5  # the good sensor is kept
        assert s.readings.get("sensor.x") is None  # not the 68 F held from before the recal, nor the false 75 F
        assert s.readings.get("_ca") is None  # the comfort reading was the thermostat's own


def test_legacy_recal_rows_still_hold_the_pre_recal_value():
    """Unchanged legacy path (owner decision pending): rows with ``recal_false`` only keep #1676's held reading."""
    inside = [s for s in _samples(_recal_rows(new_style=False)) if _at(25) <= s.ts <= _at(40)]
    assert inside and all(s.readings.get("sensor.x") == 68.0 for s in inside)


def test_a_paused_reason_next_to_recal_is_still_a_hard_break():
    rows = _recal_rows(new_style=True)
    for r in rows:
        if "learn_excl" in r:
            r["learn_excl"] = ["paused", "recal"]
    samples = _samples(rows)
    assert not [s for s in samples if _at(20) <= s.ts <= _at(45)]


# --------------------------------------------------------------------------------------------- v3 chart-log fits


def test_v3_chart_log_fits_end_their_windows_at_marked_rows():
    env = Env()
    c = env.coord
    rows = []
    for m in range(0, 300, 10):
        row = {"ts": _at(m - 600).isoformat(), "hvac": "idle", "indoor": 70.0 - m * 0.01, "outdoor": 40.0, "fan": False}
        rows.append(row)
    rows[15]["learn_excl"] = ["paused"]  # one marked row in the middle
    c.chart.log = SimpleNamespace(_entries=rows)
    seen = c.history_fits._learning_rows()
    assert seen[15]["indoor"] is None and seen[15]["outdoor"] is None and rows[15]["indoor"] is not None  # a copy
    assert all(seen[i] is rows[i] for i in range(len(rows)) if i != 15)
    with (
        patch(f"{COORD}.dt_util.now", return_value=_at(0)),
        patch.object(HistoryFitsLive, "_is_solar_hour", staticmethod(lambda ts: False)),
        patch(f"{FITS}.THERMAL_CHART_LOG_PASSIVE_MIN_MINUTES", 60),
    ):
        windows = c.history_fits._extract_passive_windows(seen, 5)
        unmarked = c.history_fits._extract_passive_windows(rows[:15] + rows[16:], 5)
    stamps = {w["ts"] for win in windows for w in win}
    assert rows[15]["ts"] not in stamps
    assert all(not (win[0]["ts"] < rows[15]["ts"] < win[-1]["ts"]) for win in windows)  # no window spans the mark
    assert len(unmarked) >= 1


def test_ac_duty_solar_phase_counts_no_day_with_a_marked_row():
    env = Env()
    c = env.coord
    day = _dt.datetime(2026, 12, 3, 0, 0, tzinfo=_dt.UTC)
    rows = [
        {"ts": (day + _dt.timedelta(minutes=10 * i)).isoformat(), "hvac": "cooling", "indoor": 75, "outdoor": 90}
        for i in range(144)
    ]
    rows[40]["learn_excl"] = ["paused"]
    c.chart.log = SimpleNamespace(
        _entries=rows + [{"ts": _at(0).isoformat(), "hvac": "idle", "indoor": 70, "outdoor": 40}]
    )
    c.learning = MagicMock()
    c.learning._state.thermal_model_cache = {}
    c.history_fits._solar_phase_ac_backfill = False
    with env.patches()[0], patch(f"{FITS}.is_ac_duty_solar_day", return_value=(True, "")) as ok:
        c.history_fits.fit_solar_phase_ac()
    ok.assert_not_called()  # the only past day is marked: skipped before the quality filter
    c.learning.update_ac_duty_solar_phase_offset.assert_not_called()


# --------------------------------------------------------------------------------------------- cycle model


def _cycle(flags_extra=0):
    samples = [[0.0, 68.0, 1], [60.0, 68.2, 1], [120.0, 68.5, 1], [180.0, 68.9, 1], [240.0, 69.2, 1], [300.0, 69.4, 1]]
    samples[2][2] |= flags_extra
    return {
        "id": "heat-1",
        "mode": "heat",
        "t_on": 0.0,
        "t_off": 300.0,
        "cut": None,
        "res": 0.1,
        "samples": samples + [[420.0, 69.5, 0], [900.0, 69.0, 0]],
        "outdoor": [[0.0, 40.0]],
        "setpoint_f": 70.0,
        "entity": "sensor.x",
    }


def test_cycle_flag_bit_is_stored_and_excludes_the_cycle_from_the_fit():
    assert cm.FLAG_EXCLUDED == CYCLE_FLAG_EXCLUDED == 64 and cm._EXCLUDE_FLAGS & cm.FLAG_EXCLUDED
    prior = cm.prior_from_cache({}, "heat", 0.0)
    ok = cm.fit_cycles([_cycle()], "heat", prior, now_ts=1000.0)
    assert cm.REASON_EXCLUDED_LEARNING not in (ok.get("reasons") or {})
    bad = cm.fit_cycles([_cycle(cm.FLAG_EXCLUDED)], "heat", prior, now_ts=1000.0)
    assert bad["reasons"] == {cm.REASON_EXCLUDED_LEARNING: 1} and bad["ne"] == 0
    assert cm.REASON_EXCLUDED_LEARNING == "cycle_excluded_learning"
    # the flags an old cycles.json carries (no bit 6) keep their meaning: a fan flag is still the window / fan code
    assert cm.fit_cycles([_cycle(cm.FLAG_FAN)], "heat", prior, now_ts=1000.0)["reasons"].get(cm.REASON_WINDOW_FAN)


def test_recorder_stamps_the_excluded_bit_on_open_cycles_and_old_callers_still_work():
    rec = CycleRecorder()
    rec.on_edge(0.0, "heat", 68.0, 40.0, 70.0)
    rec.flags(10.0, False, False, False)  # the old four-argument call
    rec.reading(20.0, 68.2, "sensor.x")
    rec.flags(30.0, False, False, False, excluded=True)
    rec.reading(40.0, 68.4, "sensor.x")
    rec.flags(50.0, False, False, False, excluded=False)
    rec.reading(60.0, 68.6, "sensor.x")
    closed = rec.gap(70.0, "unavailable")
    flags = [s[2] & CYCLE_FLAG_EXCLUDED for s in closed[0]["samples"]]
    assert any(flags) and not all(flags)


# --------------------------------------------------------------------------------------------- surfaces


def test_switch_entity_follows_the_coordinator_and_exposes_the_reasons():
    from custom_components.climate_advisor import switch as switch_platform

    coord = MagicMock()
    coord.learning_pause.enabled = True
    coord.learning_pause.async_set = AsyncMock()
    coord.learning_pause.status.return_value = {
        "excluded": True,
        "reasons": ["paused"],
        "paused_since": None,
        "tail_until": "x",
    }
    entry = MagicMock(entry_id="z1", title="Living")
    entry.runtime_data = coord
    added: list = []
    asyncio.run(switch_platform.async_setup_entry(MagicMock(), entry, added.extend))
    sw = added[1]
    sw.async_write_ha_state = MagicMock()
    assert sw._attr_unique_id == "z1_thermal_learning" and sw._attr_translation_key == "thermal_learning"
    assert sw.is_on is True and sw.available is True
    assert sw.extra_state_attributes == {
        "excluded": True,
        "reasons": ["paused"],
        "paused_since": None,
        "tail_until": "x",
    }
    asyncio.run(sw.async_turn_off())
    coord.learning_pause.async_set.assert_awaited_with(False)
    asyncio.run(sw.async_turn_on())
    coord.learning_pause.async_set.assert_awaited_with(True)
    assert sw.async_write_ha_state.call_count == 2
    coord.learning_pause.enabled = False
    assert sw.is_on is False


def test_activity_rows_and_every_language_render():
    label, _ = EVENT_RENDERERS["thermal_learning_paused"]({"zone": "Z"}, "fahrenheit")
    assert label == "Thermal learning paused: the models keep what they know and learn nothing new"
    label, _ = EVENT_RENDERERS["thermal_learning_resumed"]({"tail_s": 3600}, "fahrenheit")
    assert "resumes after 60 min" in label
    label, _ = EVENT_RENDERERS["thermal_learning_resumed"]({}, "fahrenheit")
    assert "60 min" in label
    label, _ = EVENT_RENDERERS["thermal_learning_pause_ended"]({}, "fahrenheit")
    assert label == "Thermal learning resumed"
    assert {"thermal_learning_paused", "thermal_learning_resumed", "thermal_learning_pause_ended"} <= _NO_DEDUP
    for lang in ("fr", "de", "ja", "ar", "zh-Hant", "ru", "pl"):
        for key, params in (
            ("activity.thermal_learning_paused", {}),
            ("activity.thermal_learning_resumed", {"minutes": 60}),
            ("activity.thermal_learning_pause_ended", {}),
        ):
            text = i18n.render(i18n.Msg(key, **params), lang)
            assert text and "{" not in text and key not in text, (lang, key)


def test_ai_context_line_reports_the_resolver_state():
    from custom_components.climate_advisor.ai_skills_context import _thermal_learning_line

    coord = SimpleNamespace(
        learning_pause=SimpleNamespace(
            status=lambda: {
                "excluded": True,
                "reasons": ["learning_off", "paused"],
                "paused_since": "2026-12-01T10:00:00+00:00",
                "tail_until": None,
            }
        )
    )
    line = _thermal_learning_line(coord)
    assert "excluded" in line and "learning_off, paused" in line and "switch off since 2026-12-01" in line
    clear = SimpleNamespace(
        learning_pause=SimpleNamespace(
            status=lambda: {"excluded": False, "reasons": [], "paused_since": None, "tail_until": "t"}
        )
    )
    assert "learning (reasons: none)" in _thermal_learning_line(
        clear
    ) and "after-heat tail until t" in _thermal_learning_line(clear)
    assert "unavailable" in _thermal_learning_line(SimpleNamespace())


def test_state_file_carries_the_pause_under_one_additive_key():
    assert lx.STATE_KEY == "thermal_learning"
    pause = lx.ThermalLearningPause()
    pause.turn_off(T0)
    state = {"automation_enabled": True, lx.STATE_KEY: pause.to_state()}
    assert lx.ThermalLearningPause.from_state(state.get(lx.STATE_KEY)).enabled is False
    assert lx.ThermalLearningPause.from_state({}.get(lx.STATE_KEY)).enabled is True  # an older state file: learning on


def test_an_unparseable_stored_timestamp_reads_as_absent():
    pause = lx.ThermalLearningPause.from_state(
        {"enabled": False, "off_since": "not-a-date", "tail_until": "2026-01-01T00:00:00"}
    )
    assert pause.enabled is False
    assert pause.off_since is None  # unparseable
    assert pause.tail_until is None  # naive (no zone): not trusted


# ------------------------------------------------------------------------------------------ review fixes (#1545)


def test_the_pause_writes_a_marked_chart_row_at_once(tmp_path):
    """A pause starting between two 30-minute polls must not leave the steps up to the next poll unmarked."""
    from custom_components.climate_advisor.chart_log import ChartStateLog

    env = Env()
    c = env.coord
    c.chart.log = ChartStateLog(tmp_path)
    appended = []
    real = c.chart.log.append
    c.chart.log.append = lambda **kw: (appended.append(kw), real(**kw))[1]  # type: ignore[method-assign]
    c._resolve_target_band_schedule = MagicMock()  # type: ignore[method-assign]
    c.readings.weather_attrs_and_down = lambda: ({}, False)  # type: ignore[method-assign]
    c.fan.status = lambda: "disabled"  # type: ignore[method-assign]
    c.automation_engine = None
    c.target_band.edges_now = lambda: (68.0, 74.0)  # type: ignore[method-assign]
    c._occupancy_mode = "home"
    c.readings.indoor_temp = lambda: 70.0  # type: ignore[method-assign]
    c.readings.outdoor_temp = lambda *a, **k: 40.0  # type: ignore[method-assign]
    c.openings.any_open = lambda: False  # type: ignore[method-assign]
    c._current_classification = None
    c.chart.hvac_action = lambda fs: "idle"  # type: ignore[method-assign]
    c.fan.is_running = lambda fs: False  # type: ignore[method-assign]
    c.fan.physically_running = lambda fs: False  # type: ignore[method-assign]
    c.chart.setpoint = lambda: 68.0  # type: ignore[method-assign]
    c.chart.comfort_target = lambda: None  # type: ignore[method-assign]
    c.target_band.nat_vent_target_now = lambda: None  # type: ignore[method-assign]
    c.chart.indoor_sensors = lambda: None  # type: ignore[method-assign]
    c.chart.room_temps = lambda: None  # type: ignore[method-assign]
    c.chart.row_context = lambda **kw: {}  # type: ignore[method-assign]
    env.run(c.learning_pause.async_set(False))
    assert appended and appended[-1]["learn_excl"] == ["paused"]  # written right after the switch went off
    assert appended[-1]["event"] is None
    # control: turning it back on writes no row (the tail keeps the next ones marked on their own)
    appended.clear()
    env.run(c.learning_pause.async_set(True))
    assert appended == []


def test_a_learning_cut_is_not_an_unavailable_gap():
    rec = CycleRecorder()
    # nothing open: no stray gap bits on the next cycle's first sample
    assert rec.gap(100.0, "learning_excluded") == []
    assert rec._gap_bits == 0
    rec.on_edge(100.0, "heat", 68.0, 40.0, 70.0)
    closed = rec.gap(200.0, "learning_excluded")
    assert [c["cut"] for c in closed] == ["learning_excluded"]
    assert rec._gap_bits == cm.FLAG_GAP_BEFORE and not rec._gap_bits & cm.FLAG_UNAVAILABLE
    # the model reports it as the learning exclusion, not a thermostat outage; unknown cuts elsewhere are free strings
    assert cm._CUT_REASON["learning_excluded"] == cm.REASON_EXCLUDED_LEARNING
    # the old causes are unchanged
    rec2 = CycleRecorder()
    rec2.on_edge(100.0, "heat", 68.0, 40.0, 70.0)
    assert rec2.gap(200.0, "unavailable")[0]["cut"] == "unavailable"
    assert rec2._gap_bits & cm.FLAG_UNAVAILABLE


def test_the_swing_off_edge_is_stamped_even_while_learning_is_excluded():
    """#1676's short-restart guard needs the last real off time, also when the off edge fell inside the exclusion."""
    env = _swing_env(paused=True)
    env.run(env.coord.swing.async_note_edges(_thermostat("heating"), _thermostat("idle")))
    assert env.coord.swing._last_off_ts == {"heat": T0}
    env.coord.swing._last_off_ts = {}
    env.run(env.coord.swing.async_note_edges(_thermostat("idle"), _thermostat("heating")))  # an on edge stamps nothing
    assert not env.coord.swing._last_off_ts
    # control: with learning on the off edge is stamped as before
    free = _swing_env()
    free.run(free.coord.swing.async_note_edges(_thermostat("heating"), _thermostat("idle")))
    assert free.coord.swing._last_off_ts == {"heat": T0}


def test_the_first_start_after_resume_knows_how_long_ago_the_last_stop_was():
    env = _swing_env(paused=True)
    env.run(env.coord.swing.async_note_edges(_thermostat("heating"), _thermostat("idle")))
    env.coord.learning_pause._pause.turn_on(T0)
    env.now = _at(61)  # the after-heat tail is over
    env.run(env.coord.swing.async_note_edges(_thermostat("idle"), _thermostat("heating")))
    assert env.coord.swing._cycles["heat"]["seconds_since_previous_off"] == 61 * 60


# a gate test fails if the gate is removed: the periodic solar-phase fit and the first-start backfills


def _solar_env(**kw):
    env = Env(**kw)
    c = env.coord
    c.history_fits._solar_phase_backfill = True
    c.history_fits._last_solar_phase_fit_date = None
    c.history_fits.fit_solar_phase = MagicMock()  # type: ignore[method-assign]
    c.history_fits.fit_solar_phase_ac = MagicMock()  # type: ignore[method-assign]
    return env


@pytest.mark.parametrize("kw", [dict(paused=True), dict(learning=False)])
def test_the_daily_solar_phase_fit_waits_while_blocked(kw):
    env = _solar_env(**kw)
    with env.patches()[0]:
        env.coord.history_fits.daily_solar_fit()
    env.coord.history_fits.fit_solar_phase.assert_not_called()
    env.coord.history_fits.fit_solar_phase_ac.assert_not_called()
    assert env.coord.history_fits._last_solar_phase_fit_date is None  # not stamped: it runs when learning resumes


def test_the_daily_solar_phase_fit_runs_when_learning_is_on_and_while_only_recalibrating():
    for kw in ({}, dict(recal=True)):
        env = _solar_env(**kw)
        with env.patches()[0]:
            env.coord.history_fits.daily_solar_fit()
        env.coord.history_fits.fit_solar_phase.assert_called_once_with(backfill=False)
        env.coord.history_fits.fit_solar_phase_ac.assert_called_once()


_BACKFILL_FLAGS = (
    "_passive_k_backfilled",
    "_vent_window_k_backfilled",
    "_vent_fan_k_backfilled",
    "_passive_k_backfill_v2",
    "_vent_window_k_backfill_v2",
    "_vent_fan_k_backfill_v2",
    "_vent_k_relearn_1505",
    "_solar_phase_backfill",
    "_solar_phase_ac_backfill",
)


def _backfill_env(**kw):
    env = Env(**kw)
    c = env.coord
    for f in _BACKFILL_FLAGS:
        setattr(c.history_fits, f, False)
    for name in (
        "fit_passive",
        "fit_windows",
        "fit_fan",
        "fit_solar_phase",
        "fit_solar_phase_ac",
    ):
        setattr(c.history_fits, name, MagicMock())
    c.learning = MagicMock()
    c.learning.get_thermal_model.return_value = {}
    c.learning.reset_vent_rates.return_value = 0
    return env


@pytest.mark.parametrize("kw", [dict(paused=True), dict(learning=False)])
def test_the_first_start_backfills_wait_while_blocked_and_their_flags_stay_unset(kw):
    env = _backfill_env(**kw)
    with env.patches()[0]:
        env.coord.history_fits.run_backfills()
    c = env.coord
    for name in ("fit_passive", "fit_windows", "fit_fan"):
        getattr(c.history_fits, name).assert_not_called()
    c.history_fits.fit_solar_phase.assert_not_called()
    c.history_fits.fit_solar_phase_ac.assert_not_called()
    assert not any(getattr(c.history_fits, f) for f in _BACKFILL_FLAGS)


def test_the_first_start_backfills_run_when_learning_is_on():
    env = _backfill_env()
    with env.patches()[0]:
        env.coord.history_fits.run_backfills()
    c = env.coord
    assert c.history_fits.fit_passive.called and c.history_fits.fit_windows.called
    assert c.history_fits.fit_fan.called and c.history_fits.fit_solar_phase.called
    assert (
        c.history_fits._passive_k_backfilled
        and c.history_fits._vent_k_relearn_1505
        and c.history_fits._solar_phase_backfill
    )


def test_the_stale_repairs_notice_is_removed_whenever_the_switch_is_on():
    """A notice left by an earlier run (nothing in memory says it was raised) is deleted on the next tick."""
    env = Env()
    assert env.coord.learning_pause._reminded is False
    with patch(f"{PAUSE}.ir", env.ir):
        env.coord.learning_pause.tick(_at(5))
    env.ir.async_delete_issue.assert_called_with(env.coord.hass, "climate_advisor", "thermal_learning_paused_01ABC")
    # control: a switch that is off (and not yet a week) deletes nothing
    off = Env(paused=True)
    with patch(f"{PAUSE}.ir", off.ir):
        off.coord.learning_pause.tick(_at(5))
    off.ir.async_delete_issue.assert_not_called()


def test_the_end_of_the_tail_is_not_announced_when_it_ran_out_while_home_assistant_was_down():
    env = Env(paused=True)
    env.run(env.coord.learning_pause.async_set(True))
    env.emitted.clear()
    env.coord.learning_pause.tick(_at(60 + 300))  # the first tick after a restart, 5 h after the tail ended
    env.coord.learning_pause._pause.tail_until = _at(60)
    env.coord.learning_pause.tick(_at(60 + 300))
    assert env.kinds() == []  # nothing: the Activity row would carry the wrong time
    assert env.coord.learning_pause._pause.tail_until is None  # but the tail is closed and saved
    on_time = Env(paused=True)
    on_time.run(on_time.coord.learning_pause.async_set(True))
    on_time.emitted.clear()
    on_time.coord.learning_pause.tick(_at(63))
    assert on_time.kinds() == ["thermal_learning_pause_ended"]


def test_the_end_of_the_tail_does_not_claim_a_resume_while_learning_is_still_off():
    env = Env(paused=True, learning=False)
    env.run(env.coord.learning_pause.async_set(True))
    env.emitted.clear()
    env.coord.learning_pause.tick(_at(61))
    assert env.kinds() == []  # the Enable Learning option still excludes: "resumed" would be false
    assert env.coord.learning_pause.exclusion(_at(61)) == {"learning_off"}


class _FakeStatusCoord:
    def __init__(self, status):
        self.learning_pause = SimpleNamespace(status=lambda: status)


def test_status_payload_helper_reads_the_live_coordinator_and_never_raises():
    from custom_components.climate_advisor.api import _thermal_learning_payload

    live = {"switch_on": False, "excluded": True, "reasons": ["paused"], "paused_since": "x", "tail_until": None}
    assert _thermal_learning_payload(_FakeStatusCoord(live)) == live
    assert _thermal_learning_payload(object()) is None
    boom = MagicMock()
    boom.learning_pause.status.side_effect = RuntimeError("x")
    assert _thermal_learning_payload(boom) is None
    assert _thermal_learning_payload(_FakeStatusCoord("not a dict")) is None


def test_the_status_endpoint_carries_the_live_thermal_learning_state():
    from tests.test_api_status_zones import _get_status
    from tools.sim_harness.build_coordinator import build_headless_multi_zone

    zones, fake_hass, _scheduler = build_headless_multi_zone(zone_count=1)
    coord = zones["zone_0"]["coordinator"]
    body = _get_status(fake_hass)
    assert body["thermal_learning"]["switch_on"] is True and body["thermal_learning"]["reasons"] == []
    coord.learning_pause._pause.turn_off(dt_util_now())
    body = _get_status(fake_hass)
    assert body["thermal_learning"]["switch_on"] is False
    assert body["thermal_learning"]["excluded"] is True and body["thermal_learning"]["reasons"] == ["paused"]
    assert body["thermal_learning"]["paused_since"]


def dt_util_now():
    from homeassistant.util import dt as dt_util

    return dt_util.now()


def test_the_status_tab_reads_the_payload_key_the_endpoint_writes():
    from pathlib import Path

    fe = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor" / "frontend"
    js = (fe / "nd_status.js").read_text(encoding="utf-8")
    api = (fe.parent / "api.py").read_text(encoding="utf-8")
    assert "d.thermal_learning" in js and '"thermal_learning": _thermal_learning_payload(coordinator)' in api
    for token in ("tl.excluded", "tl.reasons", "tl.tail_until", "tl.paused_since", "status-thermal-learning"):
        assert token in js


def test_the_switch_has_an_icon():
    import json
    from pathlib import Path

    icons = json.loads(
        (Path(__file__).resolve().parent.parent / "custom_components/climate_advisor/icons.json").read_text()
    )
    spec = icons["entity"]["switch"]["thermal_learning"]
    assert spec["default"].startswith("mdi:") and spec["state"]["off"].startswith("mdi:")
