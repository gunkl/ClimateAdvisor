"""Issue #2122: the day plan keeps showing when a source of it fails.

Occupant story: "Next 24 hours", the briefing and the cards read one plan. When tomorrow's forecast, the chosen model
or the bedroom advice is broken, today's plan is still there and the house is not touched.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor.timeline_live import TimelineHost, TimelineLive
from tests.test_operation_timeline_wiring import _build
from tests.timeline_fixtures import classification

_LOG = "custom_components.climate_advisor.timeline_live"


def _broken(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("refused")


@pytest.fixture
def zone():
    coord, _hass, scheduler = _build()
    with scheduler.installed():
        yield coord, scheduler


def _messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOG and r.levelno == level]


# ---- what the surfaces get ----


def test_every_surface_reads_the_same_plan(zone) -> None:
    coord, _scheduler = zone
    assert coord.timeline.payload() is None and coord.timeline.operations_lines() == []
    coord.timeline.run("cycle")
    body = coord.timeline.payload()
    assert len(body["steps"]) == len(coord.timeline.shown().steps)
    assert "strips" in body and "current_hold" in body
    assert coord.timeline.operations_lines("en")


def test_the_predicted_path_of_this_cycle_reaches_the_plan(zone) -> None:
    coord, scheduler = zone
    now = scheduler.now()
    coord.predictions.last_predicted_indoor = [
        {"ts": now.isoformat(), "temp": 69.0},
        {"ts": now.isoformat(), "temp": None},
        {"ts": "not a time", "temp": 70.0},
    ]
    snap = coord.timeline._snapshot(coord._current_classification)
    assert snap.v3_path == [(now, 69.0)]
    path = snap.path_fn(())
    assert path is None or all(isinstance(temp, float) for _ts, temp in path)


# ---- a source fails: the rest of the plan stays ----


def test_without_tomorrows_plan_today_is_still_planned(zone, monkeypatch: pytest.MonkeyPatch) -> None:
    coord, scheduler = zone
    monkeypatch.setattr(TimelineLive, "tomorrow_classified", _broken)
    coord.timeline.run("cycle")
    assert coord.timeline.shown().steps
    snap = coord.timeline._snapshot(coord._current_classification)
    assert snap.plan_days[0]["date"] == scheduler.now().date()


def test_tomorrows_window_times_reach_the_plan(zone, monkeypatch: pytest.MonkeyPatch) -> None:
    coord, scheduler = zone
    tomorrow = {
        "day_type": "warm",
        "hvac_mode": "off",
        "trend_direction": "stable",
        "windows_recommended": True,
        "window_open_time": "08:00",
        "window_close_time": None,
        "pre_condition": False,
        "expected_high": 78.0,
        "expected_low": 58.0,
    }
    monkeypatch.setattr(TimelineLive, "tomorrow_classified", lambda _self: tomorrow)
    monkeypatch.setattr(TimelineLive, "later_days", lambda _self, _now: [None])
    snap = coord.timeline._snapshot(coord._current_classification)
    day = snap.plan_days[1]
    assert len(snap.plan_days) == 2 and day["date"] == (scheduler.now() + timedelta(days=1)).date()
    assert day["window_open_time"].hour == 8 and day["window_close_time"] is None


def test_the_chosen_models_path_is_shown_and_its_failure_falls_back(zone, monkeypatch, caplog) -> None:
    coord, scheduler = zone
    now = scheduler.now()
    far = now + timedelta(days=30)
    monkeypatch.setattr(TimelineHost, "primary_engine_id", lambda _self: "v4")
    monkeypatch.setattr(TimelineHost, "primary_path", lambda _self: [(now, 69.5), (far, 60.0)])
    assert coord.timeline._snapshot(coord._current_classification).selected_path == [(now, 69.5)]
    monkeypatch.setattr(TimelineHost, "primary_path", _broken)
    caplog.set_level(logging.DEBUG, logger=_LOG)
    assert coord.timeline._snapshot(coord._current_classification).selected_path == []
    assert "primary-engine timeline path failed" in _messages(caplog, logging.DEBUG)


@pytest.mark.parametrize("broken", [False, True])
def test_the_away_high_cost_period_quotes_its_band_when_it_is_known(zone, monkeypatch, broken: bool) -> None:
    coord, scheduler = zone
    now = scheduler.now()
    phase = SimpleNamespace(
        precondition_start=None,
        schedule_start=now + timedelta(hours=2),
        window_end=now + timedelta(hours=5),
        expansion_f=3.0,
        target=None,
        mode=None,
    )
    coord._occupancy_mode = "away"
    tou = MagicMock(phase=phase)
    tou.peak_windows.return_value = []
    tou.bank_window.return_value = None
    monkeypatch.setattr(TimelineHost, "tou", property(lambda _self: tou))
    band = _broken if broken else lambda _self, _c, _at, _exp: SimpleNamespace(floor=58, ceiling=82)
    monkeypatch.setattr(TimelineHost, "band_at_period_start", band)
    snap = coord.timeline._snapshot(coord._current_classification)
    assert (snap.tou_av_start, snap.tou_av_end) == (phase.schedule_start, phase.window_end)
    assert snap.tou_av_band == (None if broken else (58.0, 82.0))


def test_a_broken_self_measurement_never_costs_the_plan(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(TimelineHost, "note_loop_cost", _broken)
    caplog.set_level(logging.DEBUG, logger=_LOG)
    coord.timeline.run("cycle")
    assert coord.timeline.shown() is not None
    assert "timeline cpu record failed" in _messages(caplog, logging.DEBUG)


def test_the_windows_entities_read_again_after_a_plan_outside_the_cycle(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    pushed: list[str] = []
    monkeypatch.setattr(TimelineHost, "push_windows_recommendation", lambda _self: pushed.append("read again"))
    coord.timeline.run("cycle")
    assert pushed == []
    coord.timeline.run("occupancy")
    assert pushed == ["read again"]


# ---- tonight's bedroom advice ----


def test_a_broken_night_plan_is_announced_once_and_leaves_the_day_plan(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(TimelineHost, "engine_running", _broken)
    caplog.set_level(logging.DEBUG, logger=_LOG)
    coord.timeline.run("cycle")
    coord.timeline.run("cycle")
    assert coord.timeline.shown().steps
    assert sum("night strategy failed;" in m for m in _messages(caplog, logging.WARNING)) == 1
    assert "night strategy failed again" in _messages(caplog, logging.DEBUG)


def test_there_is_no_bedroom_advice_away_or_without_a_plan(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(TimelineHost, "engine_running", lambda _self, _id: True)
    snap = coord.timeline._snapshot(coord._current_classification)
    coord.timeline._apply_night(snap, True)  # no day plan yet: nothing to add advice to
    assert coord.timeline._night is None
    coord.timeline.run("cycle")
    coord.timeline._apply_night(replace(snap, occupancy_mode="away"), True)
    assert coord.timeline._night["reason"] == "no_night_in_view"


def test_a_night_without_known_temperatures_is_not_planned(zone) -> None:
    coord, scheduler = zone
    now = scheduler.now()
    coord.v4.last_future = {"corrected": [(now, 50.0)]}
    snap = replace(coord.timeline._snapshot(coord._current_classification), band_at=None)
    result = coord.timeline._plan_night(snap, now, now + timedelta(hours=8), None, None, {"primary": "x"}, None)
    assert result == (None, "no_band")


def test_the_last_good_night_plan_is_kept_for_a_while(zone, monkeypatch) -> None:
    coord, scheduler = zone
    now = scheduler.now()
    kept = object()
    monkeypatch.setattr(TimelineHost, "engine_running", lambda _self, _id: True)
    monkeypatch.setattr("custom_components.climate_advisor.v4_shadow.night_window", lambda *_a: (now, now))
    monkeypatch.setattr(coord.timeline, "_plan_night", lambda *_a: (None, "cannot_plan"))
    monkeypatch.setattr(
        "custom_components.climate_advisor.night_strategy.withhold_outdoor_air", lambda strategy, *_a, **_k: strategy
    )
    monkeypatch.setattr(
        "custom_components.climate_advisor.night_strategy.apply_night_strategy", lambda tl, *_a, **_k: tl
    )
    snap = coord.timeline._snapshot(coord._current_classification)
    coord.timeline.latch.update(snap)
    coord.timeline._night = {"strategy": kept, "reason": "ok", "at": now - timedelta(hours=1)}
    coord.timeline._apply_night(snap, True)
    assert coord.timeline._night["strategy"] is kept and coord.timeline._night["reason"] == "ok"
    coord.timeline._night = {"strategy": kept, "reason": "ok", "at": now - timedelta(hours=4)}
    coord.timeline._apply_night(snap, True)
    assert coord.timeline._night["strategy"] is None and coord.timeline._night["reason"] == "cannot_plan"
    coord.timeline.forget_night()
    assert coord.timeline._night is None


def test_a_zone_that_is_unloading_shows_and_plans_nothing(zone) -> None:
    coord, _scheduler = zone
    coord.timeline.run("cycle")
    planned = dict(coord.timeline.last_run)
    coord._shut_down = True
    coord._current_classification = classification("warm")
    coord.timeline.run("occupancy")
    assert coord.timeline.shown() is None and coord.timeline.last_run == planned
