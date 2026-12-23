"""The 7-day calendar (Issues #2004 and #2008): the timetable the server sends to the dashboard and to the card.

``fixtures/schedule_week_2004.json`` is the real builder's answer for one household, used by the browser check
(``tests/week_view_2004.cjs``). After changing the builder, write ``_household()`` to it again.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor.awake_schedule import AWAKE_WEEK_KEY
from custom_components.climate_advisor.comfort_periods import LIVE_KEY, LivePeriods, stored_periods
from custom_components.climate_advisor.const import DOMAIN
from custom_components.climate_advisor.dashboard_api import build_settings_extra
from custom_components.climate_advisor.schedule_week import build_schedule_week, zone_schedule_week
from custom_components.climate_advisor.week_schedule import WEEKDAYS, week_from_response

FIXTURE = Path(__file__).parent / "fixtures" / "schedule_week_2004.json"
TZ = ZoneInfo("Europe/Madrid")
WED = datetime(2026, 12, 23, 14, 20, tzinfo=TZ)
CONFIG = {"wake_time": "06:30:00", "sleep_time": "22:30:00"}
WEEKDAYS_ONLY = WEEKDAYS[:5]
NIGHT = ("sleep", "22:30", "06:30")


def _week(*blocks: tuple[str, str], days=WEEKDAYS):
    return week_from_response({d: [{"from": a, "to": b} for a, b in blocks] if d in days else [] for d in WEEKDAYS})


def _period(name: str, entity: str, heat: float = 71.0, cool: float = 77.0) -> dict[str, Any]:
    return {"id": name, "name": name, "entity": entity, "heat": heat, "cool": cool}


def _live(periods, weeks, *, now=WED, on=None) -> LivePeriods:
    return LivePeriods(
        stored_periods({"comfort_periods": periods}),
        clock=lambda: now,
        on={p["entity"]: False for p in periods} | (on or {}),
        weeks=weeks,
    )


def _view(periods, weeks, *, now=WED, config=None, on=None):
    return build_schedule_week(config or CONFIG, _live(periods, weeks, now=now, on=on), now)


def _blocks(day: dict[str, Any]) -> list[tuple[Any, str, str]]:
    """``(what, start, end)`` with the times as clocks: the block's own, not cut at midnight."""
    return [(b["what"], *(f"{b[k] // 60:02d}:{b[k] % 60:02d}" for k in ("start", "end"))) for b in day["blocks"]]


def test_seven_days_from_today_with_nights_and_periods():
    view = _view([_period("Morning", "schedule.m")], {"schedule.m": _week(("06:30", "08:30"), days=WEEKDAYS_ONLY)})
    assert view["minute"] == 14 * 60 + 20 and view["untimed"] == []
    assert [d["date"][-2:] for d in view["days"]] == ["23", "24", "25", "26", "27", "28", "29"]
    today, saturday = view["days"][0], view["days"][3]
    assert _blocks(today) == [NIGHT, (0, "06:30", "08:30"), NIGHT]  # each end of the night knows the whole night
    assert [(b["from"], b["to"]) for b in today["blocks"]] == [(0, 390), (390, 510), (1350, 1440)]
    assert _blocks(saturday) == [NIGHT, NIGHT]
    assert view["periods"] == [{"name": "Morning", "heat": 71.0, "cool": 77.0}]
    assert view["unit"] == "°F"
    assert view["sleep"] == {"heat": 64.0, "cool": 72.0} and view["other"] == {"heat": 68.0, "cool": 74.0}


def test_temperatures_are_in_the_zones_unit():
    config = {**CONFIG, "temp_unit": "celsius", "sleep_heat": 64.4, "comfort_heat": 68.0}
    view = _view([_period("m", "schedule.m", 69.8, 75.2)], {"schedule.m": _week(("09:00", "10:00"))}, config=config)
    assert view["unit"] == "°C" and view["periods"][0]["heat"] == pytest.approx(21.0)
    assert view["sleep"]["heat"] == pytest.approx(18.0) and view["other"]["heat"] == pytest.approx(20.0)


def test_the_first_in_the_list_wins_and_both_blocks_say_so():
    periods = [_period("Morning", "schedule.m"), _period("Home", "schedule.h")]
    day = _view(periods, {"schedule.m": _week(("08:00", "09:00")), "schedule.h": _week(("07:00", "17:00"))})["days"][1]
    assert _blocks(day)[1:-1] == [(1, "07:00", "08:00"), (0, "08:00", "09:00"), (1, "09:00", "17:00")]
    note = {"period": 1, "by": 0, "start": 480, "end": 540}
    assert [b.get("notes") for b in day["blocks"][1:-1]] == [[note], [note], [note]]


def test_the_night_comes_first():
    day = _view([_period("Early", "schedule.m")], {"schedule.m": _week(("05:00", "08:00"))})["days"][1]
    assert _blocks(day) == [NIGHT, (0, "06:30", "08:00"), NIGHT]
    note = {"period": 0, "by": "sleep", "start": 300, "end": 390}
    assert day["blocks"][0]["notes"] == [note] and day["blocks"][1]["notes"] == [note]
    assert "notes" not in day["blocks"][2]  # the coming night has nothing to do with this morning


def test_a_period_past_midnight_is_drawn_on_both_days_with_its_whole_time():
    config = {"wake_time": "07:00:00", "sleep_time": "01:00:00"}
    weeks = {"schedule.m": _week(("00:00", "00:30"), ("21:00", "24:00"))}
    day = _view([_period("Late", "schedule.m")], weeks, config=config)["days"][1]
    assert _blocks(day) == [(0, "21:00", "00:30"), ("sleep", "01:00", "07:00"), (0, "21:00", "00:30")]
    assert [(b["from"], b["to"]) for b in day["blocks"]] == [(0, 30), (60, 420), (1260, 1440)]


def test_a_schedule_that_is_always_on_is_all_day():
    config = {"wake_time": None, "sleep_time": None}  # no nights
    day = _view([_period("On", "schedule.m")], {"schedule.m": _week(("00:00", "24:00"))}, config=config)["days"][2]
    assert day["blocks"] == [{"what": 0, "from": 0, "to": 1440, "start": 0, "end": 0, "all_day": True}]


def test_periods_without_times_are_named_with_the_reason():
    periods = [_period(n, e) for n, e in (("a", "schedule.a"), ("b", "input_boolean.b"), ("c", "schedule.c"))]
    periods.append(_period("d", "schedule.d"))
    weeks = {"schedule.a": _week(("09:00", "10:00")), "schedule.c": _week(), "schedule.d": _week(("09:00", "10:00"))}
    view = _view(periods, weeks, on={"input_boolean.b": True, "schedule.d": None})
    assert view["untimed"] == [
        {"period": 1, "reason": "on_off"},
        {"period": 2, "reason": "empty"},
        {"period": 3, "reason": "unreadable"},
    ]
    assert {b["what"] for d in view["days"] for b in d["blocks"]} == {0, "sleep"}


def test_an_awake_schedule_gives_each_day_its_own_night():
    """Issue #2008: with an awake schedule in use the calendar shows, with or without comfort periods."""
    day = (6 * 3600, 22 * 3600)
    late = (8 * 3600, 23 * 3600)
    config = {**CONFIG, AWAKE_WEEK_KEY: ((day,),) * 5 + ((late,),) * 2}
    view = build_schedule_week(config, None, WED)
    assert view["periods"] == [] and view["untimed"] == []
    friday, saturday, sunday, monday = (_blocks(d) for d in view["days"][2:6])
    assert friday == [("sleep", "22:00", "06:00"), ("sleep", "22:00", "08:00")]
    assert saturday == [("sleep", "22:00", "08:00"), ("sleep", "23:00", "08:00")]
    assert sunday == [("sleep", "23:00", "08:00"), ("sleep", "23:00", "06:00")]
    assert monday == [("sleep", "23:00", "06:00"), ("sleep", "22:00", "06:00")]


def test_nothing_to_show_without_a_weekly_schedule():
    assert build_schedule_week(CONFIG, None, WED) is None
    assert zone_schedule_week(CONFIG) is None
    assert _view([], {}) is None
    assert _view([_period("b", "input_boolean.b")], {}) is None


def test_the_week_the_clocks_change_still_has_seven_whole_days():
    for now in (datetime(2026, 3, 27, 9, tzinfo=TZ), datetime(2026, 10, 23, 9, tzinfo=TZ)):
        view = _view([_period("m", "schedule.m")], {"schedule.m": _week(("06:30", "08:30"))}, now=now)
        assert [_blocks(d) for d in view["days"]] == [[NIGHT, (0, "06:30", "08:30"), NIGHT]] * 7


# ================================================================================= the dashboard and the service
def _call(hass, entry_id):
    from tools.sim_harness._loop import run_coro

    data = {"entry_id": entry_id}
    return run_coro(hass.services.async_call(DOMAIN, "get_schedule_week", data, blocking=True, return_response=True))


def test_the_dashboard_and_the_service_send_the_same_calendar():
    from tools.sim_harness.build_coordinator import build_headless_multi_zone

    zones, hass, _scheduler = build_headless_multi_zone(zone_count=1)
    zone, entry_id = zones["zone_0"]["coordinator"], zones["zone_0"]["entry"].entry_id
    assert _call(hass, entry_id) == {"week": None}
    periods = [_period("Morning", "schedule.m")]
    zone.config[LIVE_KEY] = _live(
        periods, {"schedule.m": _week(("06:30", "08:30"))}, now=WED + timedelta(minutes=5)
    )
    week = _call(hass, entry_id)["week"]
    assert week["minute"] == 865 and len(week["days"]) == 7
    assert build_settings_extra(zone.config)["schedule_week"] == week
    json.dumps(week)  # plain data: it goes over the service response


def test_the_service_names_an_unknown_zone_and_a_failure(monkeypatch: pytest.MonkeyPatch):
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    from custom_components.climate_advisor import services
    from tools.sim_harness.build_coordinator import build_headless_multi_zone

    zones, hass, _scheduler = build_headless_multi_zone(zone_count=1)
    with pytest.raises(ServiceValidationError) as unknown:
        _call(hass, "nope")
    assert unknown.value.translation_key == "unknown_zone"

    def broken(_config):
        raise ValueError("no week")

    monkeypatch.setattr(services, "zone_schedule_week", broken)
    with pytest.raises(HomeAssistantError) as failed:
        _call(hass, zones["zone_0"]["entry"].entry_id)
    assert failed.value.translation_placeholders["service"] == "get_schedule_week"


# ================================================================================= the browser check's household
def _household() -> dict[str, Any]:
    periods = [
        _period("Morning", "schedule.m"),
        _period("Working from home", "schedule.w", 69.0, 75.0),
        _period("Movie night", "schedule.v", 71.0, 74.0),
        _period("Guests", "input_boolean.guests"),
        _period("Garden party", "schedule.g"),
    ]
    weeks = {
        "schedule.m": _week(("05:30", "09:00"), days=WEEKDAYS_ONLY),
        "schedule.w": _week(("08:00", "17:00"), days=("tuesday", "thursday")),
        "schedule.v": _week(("19:00", "22:00"), days=("wednesday", "friday")),
    }
    school, weekend = (6 * 3600, 21 * 3600 + 1800), (7 * 3600 + 900, 23 * 3600)
    config = {**CONFIG, AWAKE_WEEK_KEY: ((school,),) * 5 + ((weekend,),) * 2}
    return build_schedule_week(config, _live(periods, weeks, on={"schedule.g": None}), WED)


def test_the_browser_checks_household_is_what_the_builder_sends():
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == _household()
