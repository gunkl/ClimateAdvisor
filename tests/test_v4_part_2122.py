"""Issue #2122: the Standard model's part keeps the house running when its own work fails or is stopped.

Occupant story: the forecast model learns at night and predicts every half hour. When a fit is cancelled, a file cannot
be written or a reading is odd, the last good model stays, the plan goes on and the Debug tab still opens.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.climate_advisor import v4_live, v4_shadow
from custom_components.climate_advisor.v4_live import V4Host, V4Live
from tests.test_v4_shadow_wiring import _build, _fake_model_dict, _seed_cycle_inputs, fake  # noqa: F401 - fixture
from tests.v4_fake_predictor import FakePredictor
from tools.sim_harness._loop import run_coro

_LOG = "custom_components.climate_advisor.v4_live"
SENSOR = "sensor.living_room"


def _broken(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("refused")


async def _cancelled(*_a: Any, **_k: Any) -> Any:
    raise asyncio.CancelledError


@pytest.fixture
def zone(fake: FakePredictor):  # noqa: F811
    coord, _hass, scheduler = _build()
    coord.v4.store.v4_model = _fake_model_dict(coord)
    _seed_cycle_inputs(coord, scheduler)
    with scheduler.installed():
        yield coord, scheduler


# ---- stopping: the task ends, nothing is swallowed and the stored model stays ----


@pytest.mark.parametrize(
    ("step", "blocked"),
    [
        (lambda v4, now: v4._run_fit("nightly"), "process_job"),
        (lambda v4, now: v4._run_display_fit(now, SENSOR, [SENSOR], (), None), "process_job"),
        (lambda v4, now: v4._persist_attempt(), "executor_job"),
        (lambda v4, now: v4.shadow_cycle(), "executor_job"),
        (lambda v4, now: v4.control_cycle(), "executor_job"),
    ],
    ids=["fit", "display fit", "attempt stamp", "display cycle", "decision cycle"],
)
def test_a_cancelled_step_ends_and_keeps_the_model(zone, monkeypatch: pytest.MonkeyPatch, step, blocked) -> None:
    coord, scheduler = zone
    model = coord.v4.store.v4_model
    monkeypatch.setattr(V4Host, blocked, _cancelled)
    with pytest.raises(asyncio.CancelledError):
        run_coro(step(coord.v4, scheduler.now()))
    assert coord.v4.store.v4_model is model
    assert coord.v4.fit_running is False


def test_unload_cancels_the_fit_the_replay_and_the_nightly_timer(zone) -> None:
    coord, _scheduler = zone
    cancelled: list[str] = []
    coord.v4._fit_task = SimpleNamespace(done=lambda: False, cancel=lambda: cancelled.append("fit"))
    coord.v4._night_replay_handle = SimpleNamespace(done=lambda: False, cancel=lambda: cancelled.append("replay"))
    coord.v4._unsub_nightly = lambda: cancelled.append("timer")
    coord.v4.stop()
    assert sorted(cancelled) == ["fit", "replay", "timer"]
    coord.v4.stop()  # a second unload step finds no timer left to cancel
    assert cancelled.count("timer") == 1


def test_a_part_without_files_loads_and_cycles_quietly() -> None:
    host = SimpleNamespace(predictions=SimpleNamespace(engine_running=lambda _id: True), executor_job=AsyncMock())
    v4 = V4Live(host)
    run_coro(v4.async_load())
    run_coro(v4.shadow_cycle())
    host.executor_job.assert_not_awaited()


# ---- failing: logged, and the last good answer stays ----


def test_a_paused_learning_starts_no_fit(zone, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(coord.v4.host, "learning_fits_blocked", lambda: True)
    monkeypatch.setattr(coord.v4.host, "learning_exclusion", lambda: {"paused"})
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert coord.v4.start_fit("nightly") is False
    assert coord.v4._last_fit_attempt is None  # not stamped: the first fit after the pause is prompt
    assert "thermal learning is excluded" in caplog.text


def test_an_attempt_that_cannot_be_saved_does_not_stop_the_fit(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(V4Host, "executor_job", _broken)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        run_coro(coord.v4._persist_attempt())
    assert "could not save the attempt stamp" in caplog.text


def test_a_failed_fit_that_cannot_be_saved_still_ends(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    model = coord.v4.store.v4_model
    monkeypatch.setattr(V4Host, "process_job", _broken)
    monkeypatch.setattr(V4Host, "executor_job", _broken)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        run_coro(coord.v4._run_fit("nightly"))
    assert coord.v4.store.v4_model is model
    assert coord.v4.store.dirty is True and coord.v4.fit_running is False
    assert "could not save the failure record" in caplog.text


def test_a_failed_display_fit_keeps_the_stored_model(zone, monkeypatch, caplog) -> None:
    coord, scheduler = zone
    model = coord.v4.store.v4_model
    monkeypatch.setattr(V4Host, "process_job", _broken)
    run_coro(coord.v4._run_display_fit(scheduler.now(), SENSOR, [SENSOR], (), None))
    assert coord.v4.store.v4_model is model
    assert "v4 display-node fit failed" in caplog.text


def test_a_display_fit_is_dropped_when_a_full_fit_replaced_the_model(zone, monkeypatch) -> None:
    coord, scheduler = zone
    newer = _fake_model_dict(coord, fitted_at="2026-01-16T03:15:00+00:00")

    async def _overtaken(*_a: Any, **_k: Any) -> Any:
        coord.v4.store.v4_model = newer
        return {"stale": True}, 1.0, "late"

    monkeypatch.setattr(V4Host, "process_job", _overtaken)
    run_coro(coord.v4._run_display_fit(scheduler.now(), SENSOR, [SENSOR], (), None))
    assert coord.v4.store.v4_model is newer


def test_the_decisions_use_the_schedule_estimate_when_the_prediction_fails(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    coord.v4.control_future = {"at": "earlier"}
    monkeypatch.setattr(v4_shadow, "run_cycle", _broken)
    run_coro(coord.v4.control_cycle())
    assert coord.v4.control_future is None
    assert "using the schedule estimate" in caplog.text


# ---- reading: names, the live loop and the Debug summary ----


def test_an_unreadable_name_shows_the_entity_instead(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(coord.v4.host.hass.states, "get", _broken)
    assert [row["id"] for row in coord.v4.sensors_meta([SENSOR])] == [SENSOR]
    assert coord.v4.sensors_meta([SENSOR])[0]["name"] == SENSOR


def test_the_forecast_model_note_survives_missing_names_and_a_broken_activity_log(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    climate = coord.config["climate_entity"]

    def _model(kind: str) -> dict[str, Any]:
        choice = {"model": kind, "reason": "primary_not_ready", "primary": climate, "sleep": None}
        return _fake_model_dict(coord, fit={"node_choice": choice})

    monkeypatch.setattr(coord.v4, "sensors_meta", _broken)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        coord.v4._note_node_choice("nightly", None, {})  # no model: nothing to say
        assert "decisions use the" not in caplog.text
        coord.v4._note_node_choice("nightly", _model("per_room"), _model("stitched"))
        assert "decisions use the stitched model" in caplog.text
        monkeypatch.setattr(v4_shadow, "describe_node_choice", _broken)
        coord.v4._note_node_choice("nightly", _model("per_room"), _model("stitched"))
    assert "v4 node-choice note failed" in caplog.text


def test_the_debug_summary_opens_without_names_and_without_a_model(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(coord.v4, "sensors_meta", _broken)
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        summary = coord.v4.model_summary()
    assert summary["has_model"] is True and "sensor_names" not in summary
    monkeypatch.setattr(v4_shadow, "model_summary", _broken)
    assert coord.v4.model_summary() == {"has_model": False, "confidence": "none", "error": True}


# ---- the main sensor when the thermostat is in another room ----


def test_the_main_sensor_steers_only_when_the_model_knows_it() -> None:
    config = {
        "climate_entity": "climate.hall",
        "indoor_temp_entity": SENSOR,
        "indoor_temp_source": "sensor",
        "main_sensor_location": "remote",
        "sleep_time": "22:30",
        "wake_time": "06:30",
    }
    known = {"primary": "climate.hall", "sensors": ["climate.hall", SENSOR]}
    v4 = V4Live(SimpleNamespace(config=config))
    assert v4._main_node({"primary": "climate.hall", "sensors": ["climate.hall"]}) == {}
    assert v4._main_node(known) == {"ca_main_node": SENSOR, "ca_main_rest_window": None}
    config["sleep_indoor_temp_entity"] = "sensor.bedroom"
    node = v4._main_node(known)
    assert node["ca_main_node"] == SENSOR
    assert node["ca_main_rest_window"] == v4_live.sleep_window_times(config)
    v4 = V4Live(SimpleNamespace(config={"climate_entity": "climate.hall"}))
    assert v4._main_node(known) == {}


def test_the_archive_is_rewritten_at_most_hourly(zone, monkeypatch) -> None:
    coord, scheduler = zone
    saved: list[str] = []
    monkeypatch.setattr(coord.v4.archive, "save", lambda: saved.append("archive"))
    monkeypatch.setattr(coord.v4.store, "save", lambda: saved.append("model"))
    run_coro(coord.v4.shadow_cycle())
    first = list(saved)
    assert first
    scheduler._clock += timedelta(minutes=30)
    _seed_cycle_inputs(coord, scheduler)
    run_coro(coord.v4.shadow_cycle())
    assert saved == first
