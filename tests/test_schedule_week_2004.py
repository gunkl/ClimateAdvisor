"""The 7-day view on the Settings tab (Issues #2004 and #2008): the timetable the server sends."""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor.automation import _in_sleep_window
from custom_components.climate_advisor.comfort_periods import LIVE_KEY, LivePeriods, stored_periods
from custom_components.climate_advisor.dashboard_api import build_settings_extra
from custom_components.climate_advisor.schedule_week import build_schedule_week
from custom_components.climate_advisor.week_schedule import WEEKDAYS, week_from_response

NODE = shutil.which("node")
TZ = ZoneInfo("Europe/Madrid")
WED = datetime(2026, 12, 23, 14, 20, tzinfo=TZ)
CONFIG = {"wake_time": "06:30:00", "sleep_time": "22:30:00"}
WEEKDAYS_ONLY = WEEKDAYS[:5]


def _week(*blocks: tuple[str, str], days=WEEKDAYS):
    return week_from_response({d: [{"from": a, "to": b} for a, b in blocks] if d in days else [] for d in WEEKDAYS})


def _period(pid: str, entity: str) -> dict[str, Any]:
    return {"id": pid, "name": pid, "entity": entity, "heat": 71.0, "cool": 77.0}


def _view(periods, weeks, *, now=WED, config=None, on=None):
    config = config or CONFIG
    live = LivePeriods(
        stored_periods({"comfort_periods": periods}),
        clock=lambda: now,
        on={p["entity"]: False for p in periods} | (on or {}),
        weeks=weeks,
    )
    return build_schedule_week(config, live, now, lambda at: _in_sleep_window(at, config))


def test_seven_days_from_today_with_awake_hours_and_periods():
    view = _view([_period("Morning", "schedule.m")], {"schedule.m": _week(("06:30", "08:30"), days=WEEKDAYS_ONLY)})
    assert view["minute"] == 14 * 60 + 20 and view["untimed"] == []
    assert [d["date"][-2:] for d in view["days"]] == ["23", "24", "25", "26", "27", "28", "29"]
    today, saturday = view["days"][0], view["days"][3]
    assert today["awake"] == [{"start": "06:30", "end": "22:30"}]
    assert today["periods"] == [{"period": 0, "start": "06:30", "end": "08:30"}]
    assert today["strip"] == [
        {"from": 0, "to": 390, "what": "sleep"},
        {"from": 390, "to": 510, "what": 0},
        {"from": 1350, "to": 1440, "what": "sleep"},
    ]
    assert saturday["periods"] == [] and saturday["awake"] == today["awake"]


def test_the_first_in_the_list_wins_and_the_other_says_so():
    periods = [_period("Morning", "schedule.m"), _period("Home", "schedule.h")]
    day = _view(periods, {"schedule.m": _week(("08:00", "09:00")), "schedule.h": _week(("07:00", "17:00"))})["days"][1]
    assert [(p["period"], p["start"], p["end"]) for p in day["periods"]] == [
        (1, "07:00", "08:00"),
        (0, "08:00", "09:00"),
        (1, "09:00", "17:00"),
    ]
    assert day["taken"] == [{"period": 1, "by": 0, "start": "08:00", "end": "09:00"}]


def test_the_night_comes_first():
    day = _view([_period("Early", "schedule.m")], {"schedule.m": _week(("05:00", "08:00"))})["days"][1]
    assert day["periods"] == [{"period": 0, "start": "06:30", "end": "08:00"}]
    assert day["taken"] == [{"period": 0, "by": "sleep", "start": "05:00", "end": "06:30"}]


def test_an_evening_past_midnight_stays_with_its_day():
    config = {"wake_time": "07:00:00", "sleep_time": "01:00:00"}
    weeks = {"schedule.m": _week(("00:00", "00:30"), ("21:00", "24:00"))}
    days = _view([_period("Late", "schedule.m")], weeks, config=config)["days"]
    assert days[1]["awake"] == [{"start": "07:00", "end": "01:00"}]
    assert days[1]["periods"] == [{"period": 0, "start": "21:00", "end": "00:30"}]
    # last night's end is still on today's own row: its evening is not shown
    assert days[0]["awake"][0] == {"start": "00:00", "end": "01:00"}
    assert days[6]["periods"][-1]["end"] == "00:30"


def test_a_schedule_that_is_always_on_is_all_day():
    config = {"wake_time": None, "sleep_time": None}  # no nights
    day = _view([_period("On", "schedule.m")], {"schedule.m": _week(("00:00", "24:00"))}, config=config)["days"][2]
    assert day["awake"] == [{"start": "00:00", "end": "00:00", "all_day": True}]
    assert day["periods"] == [{"period": 0, "start": "00:00", "end": "00:00", "all_day": True}]
    assert day["strip"] == [{"from": 0, "to": 1440, "what": 0}]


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
    assert {p["period"] for d in view["days"] for p in d["periods"]} == {0}


def test_nothing_to_show_without_a_weekly_schedule():
    assert build_schedule_week(CONFIG, None, WED, lambda _at: False) is None
    assert _view([], {}) is None
    assert _view([_period("b", "input_boolean.b")], {}) is None


def test_the_week_the_clocks_change_still_has_seven_whole_days():
    for now in (datetime(2026, 3, 27, 9, tzinfo=TZ), datetime(2026, 10, 23, 9, tzinfo=TZ)):
        view = _view([_period("m", "schedule.m")], {"schedule.m": _week(("06:30", "08:30"))}, now=now)
        assert len(view["days"]) == 7
        for day in view["days"]:
            assert day["awake"] == [{"start": "06:30", "end": "22:30"}]
            assert day["periods"] == [{"period": 0, "start": "06:30", "end": "08:30"}]


def test_settings_extra_sends_it():
    periods = [_period("Morning", "schedule.m")]
    live = LivePeriods(
        stored_periods({"comfort_periods": periods}),
        clock=lambda: WED + timedelta(minutes=5),
        on={"schedule.m": False},
        weeks={"schedule.m": _week(("06:30", "08:30"))},
    )
    extra = build_settings_extra({**CONFIG, "comfort_periods": periods, LIVE_KEY: live})
    assert extra["schedule_week"]["minute"] == 865 and len(extra["schedule_week"]["days"]) == 7


def _rendered(cases: dict[str, Any]) -> dict[str, Any]:
    """The Settings tab's "Next 7 days" for each payload, from the shipped nd_settings.js."""
    script = Path(__file__).parent / "settings_rooms_1911.mjs"
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as f:
        json.dump({"cases": cases}, f)
        f.flush()
        done = subprocess.run([NODE, str(script), f.name], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["week"]


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_the_settings_tab_shows_the_week_in_words():
    periods = [
        _period("<Morning>", "schedule.m"),
        _period("Home", "schedule.h"),
        _period("Guests", "input_boolean.g"),
        _period("Film", "schedule.f"),
    ]
    live = LivePeriods(
        stored_periods({"comfort_periods": periods}),
        clock=lambda: WED,
        on={"schedule.m": False, "schedule.h": True, "input_boolean.g": False, "schedule.f": None},
        weeks={"schedule.m": _week(("06:00", "08:30")), "schedule.h": _week(("08:00", "17:00"))},
    )
    shown = build_settings_extra({**CONFIG, "comfort_periods": periods, LIVE_KEY: live})
    week = _rendered({"shown": shown, "none": build_settings_extra(CONFIG)})
    assert week["none"] == {"hidden": True, "html": ""}
    assert week["shown"]["hidden"] is False
    page = week["shown"]["html"]
    assert page.count('class="wk-day') == 7 and page.count('aria-current="date"') == 1
    text = re.sub(r"[\u2066-\u2069]", "", html.unescape(re.sub(r"<[^>]+>", "", page)))
    assert "Today, now 14:20" in text and "Awake 06:30–22:30" in text
    assert "<Morning> 06:30–08:30 · heating 71°F, cooling 77°F" in text
    assert "<Morning>" not in page  # escaped
    assert "Home 08:00–08:30: <Morning> comes first" in text
    assert "<Morning> 06:00–06:30: sleep hours come first" in text
    assert "Guests follows an on/off entity" in text and "Film: its schedule can’t be read" in text
    assert "[!Your normal comfort temperatures apply" in text and 'href="/config/helpers"' in page
