"""Issue #2122: what the zone says, as a part of the zone.

Occupant story: Status, "For you" and the next step stay honest when something behind them is missing or broken: a
record that cannot be read never shows half a sentence, a failed refresh keeps the last cards, and advice without a day
plan still follows the air outside and the equipment the zone has.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor import i18n, status_live
from custom_components.climate_advisor.const import (
    ATTR_AUTOMATION_STATUS,
    ATTR_NEXT_ACTION,
    OCCUPANCY_AWAY,
    OCCUPANCY_HOME,
)
from custom_components.climate_advisor.status_live import (
    StatusHost,
    armed_family_label,
    comfort_hold_label,
    comfort_hold_msg,
)
from custom_components.climate_advisor.status_text import CodedText
from tests.test_operation_timeline_wiring import _build
from tests.timeline_fixtures import classification

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
_LOG = "custom_components.climate_advisor.status_live"


def _broken(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("refused")


@pytest.fixture
def zone():
    """A real zone on a mild day at 72 degrees; no plan of the day has been made yet."""
    coord, _hass, scheduler = _build()
    with scheduler.installed():
        yield coord, scheduler


def _say(coord: Any, day: str, **readings: Any) -> CodedText:
    """What "For you" says on a day without a window period."""
    day_plan = classification(day)
    day_plan.windows_recommended = False
    return coord.status.next_action(day_plan, **readings)


# ---- the settling hold and the thermostat's family ----


def _hold(**over: Any) -> SimpleNamespace:
    record = {
        "candidate_family": "cooling",
        "depth_f": 1.0,
        "tolerance_f": 2.0,
        "opposite_ran_min_ago": 10,
        "window_min": 60,
        "until_ts": "2026-01-05T13:00:00+00:00",
    }
    return SimpleNamespace(heat_or_cool=SimpleNamespace(last_comfort_hold={**record, **over}))


def test_a_hold_without_a_readable_end_time_counts_the_window_from_now() -> None:
    whole = comfort_hold_msg(_hold(until_ts="not a time"), NOW)
    assert whole == comfort_hold_msg(_hold(until_ts=(NOW + timedelta(minutes=50)).isoformat()), NOW)


def test_a_damaged_hold_record_says_nothing() -> None:
    assert comfort_hold_label(_hold(depth_f=None), NOW) is None
    assert comfort_hold_label(_hold(candidate_family=3), NOW) is None
    assert comfort_hold_label(_hold(window_min=float("inf"), until_ts=None), NOW) is None


def _family(read: Any) -> SimpleNamespace:
    return SimpleNamespace(heat_or_cool=SimpleNamespace(current_thermostat_family=read))


def test_the_family_the_thermostat_runs_in_is_named_only_when_it_is_known() -> None:
    assert armed_family_label(_family(_broken)) is None
    assert armed_family_label(_family(lambda _now: None)) is None
    known = _family(lambda _now: SimpleNamespace(value="heating"))
    assert armed_family_label(known) == "heating"


def test_a_zone_that_does_not_hold_back_has_no_hold_text(zone) -> None:
    coord, _scheduler = zone
    engine = coord.automation_engine
    engine.heat_or_cool._last_comfort_hold = None
    assert coord.status.comfort_hold_text(engine, NOW, "fahrenheit") is None
    assert coord.status.comfort_hold_wire(engine, NOW, "fahrenheit") is None
    engine.heat_or_cool._last_comfort_hold = _hold().heat_or_cool.last_comfort_hold
    assert coord.status.comfort_hold_text(engine, NOW, "fahrenheit") == comfort_hold_label(engine, NOW)
    assert coord.status.comfort_hold_wire(engine, NOW, "fahrenheit")["key"] == "status.comfort_hold.holding"


# ---- Status ----


def test_a_lockout_line_that_fails_leaves_status_without_it(zone, caplog) -> None:
    coord, _scheduler = zone
    engine = coord.automation_engine
    line = CodedText("locked", i18n.Msg("status.auto.active"))
    engine.zone_lockout_status = lambda: line
    assert coord.status.zone_lockout() is line
    engine.zone_lockout_status = lambda: "not a status"
    assert coord.status.zone_lockout() is None
    engine.zone_lockout_status = _broken
    caplog.set_level(logging.DEBUG, logger=_LOG)
    assert coord.status.zone_lockout() is None
    assert "Zone lockout status unavailable" in caplog.text


def test_a_zone_without_an_engine_has_no_control_issues(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(StatusHost, "engine", None)
    assert coord.status.hvac_control_issues() == []
    assert coord.status.zone_lockout() is None


@pytest.mark.parametrize(
    ("end", "seconds"),
    [(None, 1800), ("not a time", 1800), ("2020-01-01T00:00:00+00:00", 1800), ("2099-01-01T00:00:00+00:00", True)],
)
def test_a_grace_without_a_usable_end_shows_no_time(zone, end, seconds) -> None:
    coord, _scheduler = zone
    engine = SimpleNamespace(_grace_end_time=end, _grace_duration_seconds=seconds)
    assert coord.status._grace_remaining(engine) == ""


def test_a_fireplace_with_nobody_home_is_named_on_status(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    coord._occupancy_mode = OCCUPANCY_AWAY
    monkeypatch.setattr(StatusHost, "fireplace", SimpleNamespace(burning=True))
    monkeypatch.setattr(StatusHost, "current_hold", lambda _self, _now=None: None)
    assert coord.status.automation_status().code == "fireplace_away"
    coord._occupancy_mode = OCCUPANCY_HOME
    assert coord.status.automation_status().code == "active"


# ---- "For you" without a plan of the day ----


def test_a_cold_house_with_a_window_open_is_told_about_the_heater_only_when_there_is_one(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    readings = {"indoor_temp": 60.0, "outdoor_temp": 30.0, "windows_physically_open": True}
    assert _say(coord, "cold", **readings).code == "close_doors_heater"
    assert _say(coord, "mild", **readings).code == "close_windows_heater"
    monkeypatch.setattr(StatusHost, "zone_service", lambda _self: SimpleNamespace(heat=False, cool=True))
    assert _say(coord, "cold", **readings).code == "close_up_keep_warmth"
    assert _say(coord, "mild", **readings).code == "close_up_keep_warmth"


def test_warmer_air_outside_is_offered_to_a_house_that_is_too_cold(zone) -> None:
    coord, _scheduler = zone
    assert _say(coord, "mild", indoor_temp=60.0, outdoor_temp=68.0).code == "open_briefly_warmer"
    assert _say(coord, "mild", indoor_temp=60.0, outdoor_temp=40.0).code == "keep_closed_hold_heat_indoor"


def test_a_warm_house_with_open_windows_hears_whether_they_help(zone) -> None:
    coord, _scheduler = zone
    warm = {"indoor_temp": 82.0, "windows_physically_open": True}
    assert _say(coord, "mild", outdoor_temp=90.0, **warm).code == "close_windows_not_helping"
    assert _say(coord, "mild", outdoor_temp=65.0, **warm).code == "windows_helping"
    assert _say(coord, "mild", **warm).code == "windows_open_all_set"


# ---- the next step ----


def test_the_next_step_while_the_zone_settles_is_the_check_after_it(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    monkeypatch.setattr(StatusHost, "settling", True)
    coord._startup_coalesce_expiry = "2026-01-05T12:05:00+00:00"
    action, when = coord.status.next_automation_action(None)
    assert action.code == "startup_coalescing" and when.code == "clock"
    coord._startup_coalesce_expiry = "not a time"
    assert coord.status.next_automation_action(None)[1] == ""


def test_a_plan_without_a_step_left_says_so(zone, monkeypatch) -> None:
    coord, _scheduler = zone
    coord.timeline.run("cycle")
    monkeypatch.setattr(status_live, "next_automation_candidates", lambda *_a: [])
    action, when = coord.status.next_automation_action(coord._current_classification)
    assert (action.code, when) == ("no_more_actions", "")


def test_a_thermostat_that_takes_over_is_the_next_step(zone, monkeypatch) -> None:
    coord, scheduler = zone
    coord.timeline.run("cycle")
    soon = scheduler.now() + timedelta(minutes=1)
    monkeypatch.setattr(coord.sources, "takeover_at", lambda _now: (soon, "Radiators"))
    action, when = coord.status.next_automation_action(coord._current_classification)
    assert action.code == "heat_source_takeover" and "Radiators" in action
    assert when.code == "clock"


# ---- the cards follow at once ----


def _published(coord: Any) -> list[int]:
    coord.data = {ATTR_AUTOMATION_STATUS: "old", ATTR_NEXT_ACTION: "old"}
    updates: list[int] = []
    coord.async_update_listeners = lambda: updates.append(1)
    return updates


def test_a_zone_that_has_not_published_yet_refreshes_nothing(zone) -> None:
    coord, _scheduler = zone
    updates = _published(coord)
    coord.data = None
    coord.status.refresh_after_override()
    coord.status.refresh_plan_cards()
    coord.status.refresh_after_occupancy()
    assert updates == [] and coord.data is None


def test_a_card_that_cannot_be_written_keeps_the_last_one_and_is_logged(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    updates = _published(coord)
    caplog.set_level(logging.DEBUG, logger=_LOG)
    monkeypatch.setattr(coord.status, "next_action", _broken)
    coord.status.refresh_plan_cards()
    assert updates == [] and coord.data[ATTR_NEXT_ACTION] == "old"
    assert coord.data[ATTR_AUTOMATION_STATUS].code == "active"  # what was written before the failure stays
    assert "time-of-use bank card refresh failed" in caplog.text


def test_coming_home_still_refreshes_the_plan_cards_when_the_rest_fails(zone, monkeypatch, caplog) -> None:
    coord, _scheduler = zone
    updates = _published(coord)
    caplog.set_level(logging.DEBUG, logger=_LOG)
    monkeypatch.setattr(coord.fan, "status", _broken)
    coord.status.refresh_after_occupancy()
    assert updates == [1] and coord.data[ATTR_NEXT_ACTION] != "old"
    assert "occupancy card refresh failed" in caplog.text


# ---- the later days the plan and v4 read ----


def test_a_later_day_that_cannot_be_classified_leaves_no_plan_for_the_later_days(zone, monkeypatch, caplog) -> None:
    coord, scheduler = zone
    now = scheduler.now()
    days = [{"datetime": (now + timedelta(days=n)).isoformat(), "temperature": 70, "templow": 50} for n in range(0, 5)]
    del days[3]["templow"]
    coord.weather.daily = days
    plans = coord.timeline.later_days(now)
    assert [p is None for p in plans[:3]] == [False, True, False]
    monkeypatch.setattr("custom_components.climate_advisor.timeline_live.classify_day", _broken)
    caplog.set_level(logging.DEBUG, logger="custom_components.climate_advisor.timeline_live")
    assert coord.timeline.later_days(now) == []
    assert "later-day plans failed" in caplog.text


def test_a_bare_time_is_shown_as_today(zone) -> None:
    assert str(status_live._clock_text(time(15, 45))) == "3:45 PM"
