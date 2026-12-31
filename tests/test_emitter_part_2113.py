"""Issue #2113: the radiator / underfloor part fails quietly and answers "I do not know" instead of guessing.

Occupant story: radiators keep warming the room after the heating stops, so Climate Advisor may stop them early. When
the model is missing, old or broken it says nothing about the coast, and the thermostat simply holds the target.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import emitter_shadow, prediction_engines
from custom_components.climate_advisor.const import CONF_HEATING_SYSTEM
from tests.test_emitter_runs_1956 import _Rig, _state
from tests.test_emitter_shadow_1775 import (  # noqa: F401 - fixtures
    FakePredictor,
    _build,
    _seed_cycle_inputs,
    fake,
    fitted,
    stub_fit,
)
from tools.sim_harness._loop import run_coro


def _broken(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("refused")


async def _cancelled(*_a: Any, **_k: Any) -> Any:
    raise asyncio.CancelledError


@pytest.fixture
def zone(fake: FakePredictor, fitted: dict[str, Any]):  # noqa: F811
    coord, _hass, scheduler = _build()
    coord.config[CONF_HEATING_SYSTEM] = "radiators"
    coord.emitter.store.model = fitted["model"]
    _seed_cycle_inputs(coord, scheduler)
    with scheduler.installed():
        yield coord, scheduler


# ---- what the overshoot limiter reads ----


def _warm_radiators(coord: Any, now: datetime, monkeypatch: pytest.MonkeyPatch) -> None:
    store = coord.emitter.store
    store.mass_f, store.emitter_f, store.state_at = 67.0, 12.0, (now - timedelta(minutes=10)).isoformat()
    monkeypatch.setattr(coord.automation_engine.radiator, "heating_minutes_in_window", lambda _now, hours: 10.0)
    monkeypatch.setattr(coord.weather, "outdoor_at", lambda _when: 30.0)


def test_warm_radiators_carry_the_room_above_its_reading(zone, monkeypatch: pytest.MonkeyPatch) -> None:
    coord, scheduler = zone
    now = scheduler.now()
    _warm_radiators(coord, now, monkeypatch)
    view = coord.emitter.coast_now(68.0, now)
    assert view is not None and view.peak_f >= 68.0 and view.coast_min >= 0
    assert view.confidence == coord.emitter.store.model["confidence"]


def test_the_coast_is_unknown_without_a_model_a_fresh_state_or_the_weather(
    zone, monkeypatch: pytest.MonkeyPatch
) -> None:
    coord, scheduler = zone
    now, emitter = scheduler.now(), coord.emitter
    _warm_radiators(coord, now, monkeypatch)
    model = emitter.store.model
    for unusable in (None, {**model, "confidence": "none"}):
        emitter.store.model = unusable
        assert emitter.coast_now(68.0, now) is None
    emitter.store.model = model
    for stamp in (None, (now - timedelta(minutes=61)).isoformat(), (now + timedelta(minutes=5)).isoformat()):
        emitter.store.state_at = stamp
        assert emitter.coast_now(68.0, now) is None, stamp
    _warm_radiators(coord, now, monkeypatch)
    emitter.store.emitter_f = None
    assert emitter.coast_now(68.0, now) is None
    _warm_radiators(coord, now, monkeypatch)
    monkeypatch.setattr(prediction_engines, "emitter_coast_from_state", lambda *_a, **_k: None)
    assert emitter.coast_now(68.0, now) is None  # a time constant too small to matter
    monkeypatch.setattr(coord.weather, "outdoor_at", lambda _when: None)
    assert emitter.coast_now(68.0, now) is None
    monkeypatch.setattr(coord.weather, "outdoor_at", _broken)
    assert emitter.coast_now(68.0, now) is None


# ---- the fit ----


def test_unload_cancels_a_running_fit(zone) -> None:
    emitter = zone[0].emitter
    task = MagicMock()
    task.done.return_value = False
    emitter._fit_task = task
    emitter.cancel_fit()
    task.cancel.assert_called_once()
    assert emitter._fit_task is None
    emitter.cancel_fit()  # nothing runs: harmless


def test_a_waiting_fit_that_cannot_start_never_reaches_the_standard_model(
    zone, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    emitter = zone[0].emitter
    emitter._fit_pending = "nightly"
    monkeypatch.setattr(emitter, "start_fit", _broken)
    emitter.run_pending_fit()
    assert emitter._fit_pending is None
    assert any("could not start" in r.getMessage() for r in caplog.records)


def test_a_cancelled_fit_frees_the_next_one(zone, monkeypatch: pytest.MonkeyPatch) -> None:
    coord, _ = zone
    model = coord.emitter.store.model
    monkeypatch.setattr(coord, "_process_job", _cancelled)
    coord.emitter.fit_running = True
    with pytest.raises(asyncio.CancelledError):
        run_coro(coord.emitter._run_fit("nightly"))
    assert coord.emitter.fit_running is False and coord.emitter.store.model is model


@pytest.mark.parametrize("unloaded", [False, True])
def test_a_failed_fit_keeps_the_model_even_when_the_record_cannot_be_saved(
    zone, monkeypatch: pytest.MonkeyPatch, unloaded: bool
) -> None:
    coord, _ = zone
    emitter = coord.emitter
    model, saves = emitter.store.model, []

    async def _fails(*_a: Any, **_k: Any) -> Any:
        coord._shut_down = unloaded
        monkeypatch.setattr(emitter.store, "save", lambda: saves.append(1) or _broken())
        raise RuntimeError("the worker died")

    monkeypatch.setattr(coord, "_process_job", _fails)
    run_coro(emitter._run_fit("nightly"))
    coord._shut_down = False
    assert emitter.store.model is model and emitter.store.last_fit["ok"] is False
    assert emitter.fit_running is False and len(saves) == (0 if unloaded else 1)


# ---- the forecast of every planning cycle ----


def test_stopping_during_a_cycle_the_scores_or_the_flush_is_not_swallowed(
    zone, monkeypatch: pytest.MonkeyPatch
) -> None:
    coord, scheduler = zone
    emitter = coord.emitter
    with monkeypatch.context() as m:
        m.setattr(emitter, "_shadow_cycle_impl", _cancelled)
        with pytest.raises(asyncio.CancelledError):
            run_coro(emitter.shadow_cycle())
    monkeypatch.setattr(coord, "_executor_job", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        run_coro(emitter._refresh_scores(scheduler.now()))
    emitter.store.dirty = True
    with pytest.raises(asyncio.CancelledError):
        run_coro(emitter.flush())


def test_a_flush_with_nothing_new_writes_nothing(zone, monkeypatch: pytest.MonkeyPatch) -> None:
    coord, _ = zone
    emitter = coord.emitter
    emitter.store.dirty = emitter.archive.dirty = False
    monkeypatch.setattr(coord, "_executor_job", _broken)
    run_coro(emitter.flush())
    coord.config[CONF_HEATING_SYSTEM] = "forced_air"
    emitter.store.dirty = True
    run_coro(emitter.flush())
    assert not [p for p in Path(coord.hass.config.config_dir).iterdir() if "emitter" in p.name]


def test_a_first_fit_is_not_asked_for_while_one_runs(
    zone,
    stub_fit: list[dict],  # noqa: F811
) -> None:
    coord, _ = zone
    coord.emitter.store.model = None
    coord.emitter.fit_running = True
    run_coro(coord.emitter.shadow_cycle())
    assert stub_fit == [] and coord.emitter.last_future is None


def test_a_chart_block_that_cannot_be_built_says_so(zone, monkeypatch: pytest.MonkeyPatch) -> None:
    coord, scheduler = zone
    monkeypatch.setattr(coord.predictions, "engine_running", lambda _engine: True)
    monkeypatch.setattr(emitter_shadow, "model_summary", _broken)
    now = scheduler.now()
    span = {"start": now.timestamp() - 3600, "end": now.timestamp(), "range_str": "24h", "historical": False}
    block = coord.emitter.chart_series(now=now, unit="fahrenheit", raw_log=[], **span)
    assert block["reason"] == "error"


# ---- watched runs ----


@pytest.fixture
def rig(tmp_path: Path):
    r = _Rig(tmp_path)
    yield r
    r.close()


def test_a_run_that_was_not_seen_from_its_start_gets_no_notes(rig: _Rig) -> None:
    rig.at(0)
    rig.c.cycles.thermostat_event(_state("heat", "idle"), _state("heat", "heating"), False, True)
    rig.c.emitter._run_contexts.clear()
    rig.c.emitter.note(_state("heat", "defrosting"))
    assert rig.c.emitter._run_contexts == {}


def test_a_changed_early_stop_share_is_logged(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    shares = iter([0.75, 0.5])
    monkeypatch.setattr(rig.c.emitter, "early_stop_fraction", lambda: next(shares, 0.5))
    rig.run()
    rig.c.emitter.observe("tick", rig.at(400))
    assert any("Bedtime early stop fraction changed: 0.50 (was 0.75" in r.getMessage() for r in caplog.records)


def test_a_damaged_run_record_gives_no_diagnostics(rig: _Rig) -> None:
    rig.c.emitter.store = SimpleNamespace(runs=5, model=None, overshoot=None, early_stop=None)
    assert rig.c.emitter.observation_diagnostics() is None


# ---- stopping the heat ahead ----


def test_an_engine_that_cannot_answer_has_no_early_stop(zone) -> None:
    coord, _ = zone
    coord.automation_engine = SimpleNamespace(radiator=SimpleNamespace(stop_early_active=_broken))
    assert coord.emitter.early_stop_until() is None


@pytest.mark.parametrize(
    ("check", "asked"),
    [("check_early_stop", "maybe_stop_heating_early"), ("check_overshoot_limit", "overshoot_limit_check")],
)
def test_the_entities_follow_when_a_stop_ahead_begins(zone, monkeypatch, check: str, asked: str) -> None:
    """The Heat Threshold and Target Temperature change in the same minute, not at the next planning cycle."""
    coord, _ = zone
    emitter, shown = coord.emitter, []
    coord._current_classification = object()
    monkeypatch.setattr(coord, "async_update_listeners", lambda: shown.append(1))
    monkeypatch.setattr(coord, "_suppress_during_startup_coalescing", lambda _what: False)
    decide = AsyncMock()
    monkeypatch.setattr(emitter.host, "decide", decide)
    views = iter([None, None, None, {"kind": "limit"}])
    monkeypatch.setattr(emitter.host, "coast_view", lambda: next(views))
    run_coro(getattr(emitter, check)())
    assert shown == []  # nothing changed: nothing is shown again
    run_coro(getattr(emitter, check)())
    assert shown == [1] and decide.await_args_list[0].args[0] == getattr(coord.automation_engine.radiator, asked)


def test_the_overshoot_check_waits_after_a_restart_and_survives_a_failing_engine(zone, monkeypatch) -> None:
    coord, _ = zone
    emitter, decide = coord.emitter, AsyncMock(side_effect=RuntimeError("the engine failed"))
    monkeypatch.setattr(emitter.host, "decide", decide)
    coord._current_classification = None
    run_coro(emitter.check_overshoot_limit())
    coord._current_classification = object()
    monkeypatch.setattr(coord, "_suppress_during_startup_coalescing", lambda _what: True)
    run_coro(emitter.check_overshoot_limit())
    assert decide.await_count == 0
    monkeypatch.setattr(coord, "_suppress_during_startup_coalescing", lambda _what: False)
    run_coro(emitter.check_overshoot_limit())  # logged, not raised: the thermostat holds the target
    assert decide.await_count == 1
