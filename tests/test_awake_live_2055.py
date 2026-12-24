"""Issue #2055: what the dashboard, the briefing and the AI report say about the awake schedule in use.

Occupant: a problem stays in view for as long as it is there (also after a restart, and while the zone's own times stand
in), every place says where wake-up and bedtime come from, and no place names a bedtime that never comes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.climate_advisor import ai_skills_context as ai
from custom_components.climate_advisor import awake_schedule as aw
from custom_components.climate_advisor import diagnostics, i18n
from custom_components.climate_advisor.awake_schedule_text import source_msg
from custom_components.climate_advisor.briefing import generate_briefing
from custom_components.climate_advisor.dashboard_api import build_settings_extra
from custom_components.climate_advisor.indoor_temp import settings_row_applies
from custom_components.climate_advisor.schedule_times import never_sleeps
from custom_components.climate_advisor.schedule_week import zone_schedule_week
from tests.test_awake_schedule_2008 import ENTITY, TZ, Zone, _at, _days
from tests.test_briefing_i18n_1341 import _briefing_kwargs, _cls

SHORT = _days(*["06:30-21:30"] * 5, "", "07:15-21:45")  # nothing on Saturday
GOOD = _days(*["06:30-21:30"] * 7)
ALWAYS = _days(*["00:00-24:00"] * 7)
PICKED = {"awake_schedule_entity": ENTITY}


@pytest.fixture(autouse=True)
def _catalogs():
    i18n.ensure_catalogs()


def _zone(monkeypatch, start, week=None, state=None, **config):
    zone = Zone(monkeypatch, start, week, state, **config)
    state = SimpleNamespace(attributes={"friendly_name": "Family awake"})
    zone.hass.states = SimpleNamespace(get=lambda _entity: state)
    return zone


def _said(zone) -> list[tuple]:
    return [(p["days"], p["msg"]["key"].rpartition(".")[2]) for p in zone.awake.view()["problems"]]


def _source(zone) -> str:
    return i18n.render_en(zone.awake.source())


def test_same_times_every_day_has_nothing_to_warn_about(monkeypatch):
    zone = _zone(monkeypatch, _at(21, "12:00"))
    view = zone.awake.view()
    assert (view["from_schedule"], view["own_times_msg"], view["problems"]) == (False, None, [])
    assert _source(zone) == "Wake-up time and bedtime: the same every day"


def test_the_problem_is_there_at_once_after_a_restart_and_goes_with_the_drawing(monkeypatch):
    zone = _zone(monkeypatch, _at(21, "12:00"), SHORT, **PICKED)
    assert _said(zone) == [([5], "check_plain_day")]
    assert _source(zone) == "Wake-up time and bedtime: from Family awake"
    assert zone.awake.view()["own_times_msg"]["key"] == "dashboard.week.own_times_off"
    back = _zone(monkeypatch, _at(21, "12:10"), None, zone.awake.to_state(), **PICKED)  # the schedule is not loaded yet
    assert _said(back) == [([5], "check_plain_day")]
    back.reader.says(GOOD)
    assert _said(back) == []


def test_a_drawing_that_waits_for_the_next_event_is_the_one_judged(monkeypatch):
    zone = _zone(monkeypatch, _at(21, "12:00"), GOOD, **PICKED)
    zone.run_until(_at(21, "22:00"))
    zone.reader.says(_days(*["06:30-23:00"] * 5, "", "06:30-23:00"))  # at 22:00 it says awake: waits until morning
    assert zone.awake._waiting is not None and _said(zone) == [([5], "check_plain_day")]


def test_the_fallback_is_named_also_after_a_restart_in_it(monkeypatch):
    zone = _zone(monkeypatch, _at(21, "12:00"), SHORT, **PICKED)
    zone.reader.says(None)
    assert _said(zone) == [([5], "check_plain_day")]  # five minutes of grace: the known week still runs
    zone.now += timedelta(minutes=6)
    zone.awake.tick(zone.now)
    assert _said(zone) == [([], "check_unreadable")]
    assert _source(zone) == "Wake-up time and bedtime: your own, because Family awake can’t be read"
    back = _zone(monkeypatch, _at(21, "12:30"), None, zone.awake.to_state(), **PICKED)
    assert _said(back) == [([], "check_unreadable")] and back.awake.view()["own_times_msg"] is None
    assert zone_schedule_week(back.config) is not None, "the calendar shows the nights that stand in"
    assert _said(_zone(monkeypatch, _at(21, "13:00"), None, back.awake.to_state())) == []  # none picked any more


def test_a_plain_zone_still_has_no_calendar():
    assert zone_schedule_week({"wake_time": "06:30", "sleep_time": "22:30"}) is None


def test_the_dashboard_payload_and_the_diagnostics(monkeypatch):
    zone = _zone(monkeypatch, _at(21, "12:00"), SHORT, **PICKED)
    assert build_settings_extra(zone.config, None, zone.awake)["sleep_times"] == zone.awake.view()
    assert build_settings_extra(zone.config)["sleep_times"] is None
    coordinator = SimpleNamespace(awake=zone.awake, config=zone.config)
    check = diagnostics._awake_schedule_check(coordinator)
    assert check["normal_times_stand_in"] is False and check["findings"][0]["kind"] == "plain_day"
    assert "family" not in str(check).lower()
    assert diagnostics._awake_schedule_check(SimpleNamespace(awake=None, config={})) is None


@pytest.mark.parametrize("key", ["wake_time", "sleep_time"])
def test_the_two_times_are_not_listed_as_settings_while_a_schedule_replaces_them(key):
    assert settings_row_applies(key, {}) and not settings_row_applies(key, PICKED)


def test_the_ai_report_names_the_source_and_the_problem(monkeypatch):
    zone = _zone(monkeypatch, _at(21, "12:00"), SHORT, **PICKED)
    lines = ai._awake_schedule_lines(SimpleNamespace(awake=zone.awake))
    assert lines[0] == "  wake_and_bed_from: Wake-up time and bedtime: from Family awake"
    assert lines[1].startswith("  awake_schedule_problem: Saturday: no wake-up time drawn")
    assert ai._awake_schedule_lines(SimpleNamespace()) == []


def test_no_sleep_means_no_bedtime_anywhere(monkeypatch):
    zone = _zone(monkeypatch, _at(21, "12:00"), ALWAYS, **PICKED)
    assert never_sleeps(zone.config) and _said(zone) == [([], "check_no_sleep")]
    assert not never_sleeps({"wake_time": "06:30"}) and not never_sleeps({aw.AWAKE_WEEK_KEY: GOOD})
    runtime = {**zone.config, "comfort_heat": 70, "comfort_cool": 75, "sleep_heat": 66, "sleep_cool": 72}
    text = generate_briefing(**_briefing_kwargs(_cls("cool"), runtime_config=runtime))
    assert "Bedtime" not in text or "10:30 PM" not in text
    usual = generate_briefing(**_briefing_kwargs(_cls("cool"), runtime_config={**runtime, aw.AWAKE_WEEK_KEY: GOOD}))
    assert "10:30 PM" in usual


def test_the_briefing_names_the_schedule_under_the_bedtime_and_only_then():
    plain = generate_briefing(**_briefing_kwargs(_cls("cool")))
    named = generate_briefing(**_briefing_kwargs(_cls("cool"), sleep_source=source_msg("Family awake")))
    (added,) = [line for line in named.splitlines() if line not in plain.splitlines()]
    assert added.strip() == "Wake-up time and bedtime: from Family awake"
    assert [line for line in named.splitlines() if line != added] == plain.splitlines()
    away = _briefing_kwargs(_cls("cool"), occupancy_mode="away")
    assert generate_briefing(**away, sleep_source=source_msg("Family awake")) == generate_briefing(**away)


@pytest.mark.parametrize(("month", "day"), [(3, 14), (11, 1)])
def test_a_clock_change_adds_no_warning_and_keeps_the_nights(monkeypatch, month, day):
    year = 2027 if month == 3 else 2026
    start = datetime(year, month, day, 12, tzinfo=TZ) - timedelta(days=2)
    zone = _zone(monkeypatch, start, GOOD, **PICKED)
    rang = zone.run_until(datetime(year, month, day, 23, tzinfo=TZ))
    assert [r.split()[0] for r in rang] == ["bed", "wake", "bed", "wake", "bed"]
    assert _said(zone) == []


def test_the_repeated_hour_in_autumn_wakes_a_half_past_one_bedtime_for_half_an_hour():
    """Known since Issue #2008, not changed here: the nights are wall-clock times, and 1:00 to 1:30 comes twice."""
    plan = aw.build_plan(_days(*["00:00-01:30 09:00-24:00"] * 7), 390, 1350)
    night = datetime(2026, 11, 1, tzinfo=TZ)
    asleep = [plan.in_sleep(night.replace(hour=1, minute=m, fold=f)) for f, m in ((0, 45), (1, 10), (1, 45))]
    assert asleep == [True, False, True]
    assert aw.check_week(_days(*["00:00-01:30 09:00-24:00"] * 7), 390, 1350) == ()


def test_a_notice_that_cannot_be_updated_never_stops_the_schedule(monkeypatch):
    from custom_components.climate_advisor import awake_schedule_live as live

    zone = _zone(monkeypatch, _at(21, "12:00"), SHORT, **PICKED)
    zone.hass.state = live.CoreState.running
    no_registry = patch.object(live.ir, "async_get", side_effect=RuntimeError("no registry"))
    with no_registry, patch.object(live, "_LOGGER") as log:
        zone.awake.tick(zone.now)
        assert _said(zone) == [([5], "check_plain_day")]  # without an answer the warning is shown
    assert "could not be updated" in log.warning.call_args.args[0]
