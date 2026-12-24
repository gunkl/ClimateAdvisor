"""Issue #2055: Configure > Schedule asks where wake-up and bedtime come from and reads a schedule back in plain words.

Occupant story: someone who draws the hours they sleep gets comfort temperatures all night and sleep temperatures all
day. The pages must say what an empty hour means, show the week as it will really run, and never lose the two times.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from custom_components.climate_advisor import config_flow, i18n
from custom_components.climate_advisor.awake_schedule import build_plan, check_week
from custom_components.climate_advisor.const import AWAKE_SCHEDULE_DOCS_URL
from custom_components.climate_advisor.schedule_read_back import example_msg, week_lines
from custom_components.climate_advisor.week_schedule import Week
from tests.test_config_flow import FULL_CONFIG, _make_options_flow

ROOT = Path(__file__).resolve().parent.parent
WAKE, BED = 6 * 60 + 15, 20 * 60 + 30
ENTITY = "schedule.family_awake"
PAGE_1 = {"awake_start_early": False, "briefing_time": "06:00:00"}


@pytest.fixture(autouse=True)
def _catalogs():
    i18n.ensure_catalogs()


def _seconds(text: str) -> int:
    hours, minutes = text.split(":")
    return int(hours) * 3600 + int(minutes) * 60


def _day(text: str) -> tuple[tuple[int, int], ...]:
    """``"0:00-8:00 16:00-24:00"`` as awake seconds."""
    return tuple(tuple(_seconds(t) for t in part.split("-")) for part in text.split())


def _week(*days: str) -> tuple:
    return tuple(_day(d) for d in (days * 7 if len(days) == 1 else days))


NIGHT_SHIFT = _week("0:00-8:00 16:00-24:00")
NIGHT_SHIFT_MON_THU = _week(
    "8:00-24:00", *["0:00-8:00 16:00-24:00"] * 3, "0:00-8:00 14:00-23:00", "8:00-23:00", "8:00-23:00"
)
LATE_FRIDAY = _week(*["6:15-20:30"] * 4, "6:15-24:00", "0:00-0:30 8:00-23:00", "8:00-20:30")


def _read(days, lang: str = "en", wake: int = WAKE, bed: int = BED) -> list[str]:
    return [i18n.render(line, lang) for line in week_lines(build_plan(days, wake, bed))]


NIGHT = "All other hours: night, with your sleep temperatures"


@pytest.mark.parametrize(
    ("days", "said"),
    [
        (_week("6:15-20:30"), ["Every day: up 6:15 AM, bed 8:30 PM"]),
        (
            LATE_FRIDAY,
            [
                "Monday–Thursday: up 6:15 AM, bed 8:30 PM",
                "Friday: up 6:15 AM, bed 12:30 AM (Saturday)",
                "Saturday: up 8:00 AM, bed 11:00 PM",
                "Sunday: up 8:00 AM, bed 8:30 PM",
            ],
        ),
        (NIGHT_SHIFT, ["Every day: up 4:00 PM, bed 8:00 AM the next day"]),
        (
            NIGHT_SHIFT_MON_THU,
            [
                "Monday: up 8:00 AM, bed 8:00 AM (Tuesday)",
                "Tuesday–Thursday: up 4:00 PM, bed 8:00 AM the next day",
                "Friday: up 2:00 PM, bed 11:00 PM",
                "Saturday–Sunday: up 8:00 AM, bed 11:00 PM",
            ],
        ),
        # Two sleeps on Monday: a line for each wake-up
        (
            _week("6:15-8:00 17:00-20:30", *["6:15-20:30"] * 6),
            [
                "Monday: up 6:15 AM, bed 8:00 AM",
                "Monday: up 5:00 PM, bed 8:30 PM",
                "Tuesday–Sunday: up 6:15 AM, bed 8:30 PM",
            ],
        ),
        # Up from Monday to Wednesday morning: two days later is named, and Tuesday has no wake-up
        (
            _week("8:00-24:00", "0:00-24:00", "0:00-8:00 16:00-23:00", *["8:00-23:00"] * 4),
            [
                "Monday: up 8:00 AM, bed 8:00 AM (Wednesday)",
                "Tuesday: no wake-up",
                "Wednesday: up 4:00 PM, bed 11:00 PM",
                "Thursday–Sunday: up 8:00 AM, bed 11:00 PM",
            ],
        ),
    ],
)
def test_the_week_is_read_back_as_it_will_run(days, said):
    assert _read(days) == [*said, NIGHT]


def test_sunday_night_reads_on_into_monday():
    days = _week("0:00-1:00 8:00-23:00", *["8:00-23:00"] * 5, "8:00-24:00")
    assert "Sunday: up 8:00 AM, bed 1:00 AM (Monday)" in _read(days)


def test_a_day_left_empty_reads_back_the_turned_off_times():
    lines = _read(_week(*["7:00-22:00"] * 5, "", "7:00-22:00"))
    assert "Saturday: up 6:15 AM, bed 8:30 PM" in lines


def test_a_schedule_without_a_night_does_not_promise_one():
    assert _read(_week("0:00-24:00")) == [
        "Every day: awake day and night, so your sleep temperatures never apply",
    ]


@pytest.mark.parametrize(
    ("lang", "first", "second"),
    [
        ("de", "Montag–Donnerstag: auf 6:15, ins Bett 20:30", "Freitag: auf 6:15, ins Bett 0:30 (Samstag)"),
        ("fr", "lundi–jeudi : lever 6:15, coucher 20:30", "vendredi : lever 6:15, coucher 0:30 (samedi)"),
        ("ja", "月曜日〜木曜日：起床 6:15、就寝 20:30", "金曜日：起床 6:15、就寝 0:30（土曜日）"),
    ],
)
def test_the_read_back_speaks_the_language_with_its_own_clock(lang, first, second):
    def bare(text: str) -> str:  # a leading zero or a capital is the language's own style
        return re.sub(r"\b0(\d:)", r"\1", text).casefold()

    lines = [bare(line) for line in _read(LATE_FRIDAY, lang)]
    assert lines[:2] == [bare(first), bare(second)]


@pytest.mark.parametrize("lang", i18n.LANGUAGES)
def test_every_line_renders_in_every_language(lang):
    weeks = (LATE_FRIDAY, NIGHT_SHIFT, NIGHT_SHIFT_MON_THU, _week("0:00-24:00"))
    texts = [line for week in weeks for line in _read(week, lang)]
    texts += [i18n.render(example_msg(*t), lang) for t in ((375, 1230), (375, 0), (960, 480))]
    assert not [t for t in texts if "{" in t or "settings." in t or "dashboard." in t]


@pytest.mark.parametrize(
    ("wake", "bed", "said"),
    [
        (WAKE, BED, "draw 6:15 AM to 8:30 PM on every day."),
        (WAKE, 0, "draw 6:15 AM to midnight on every day."),
        (WAKE, 30, "draw midnight to 12:30 AM and 6:15 AM to midnight on every day."),
        (16 * 60, 8 * 60, "draw midnight to 8:00 AM and 4:00 PM to midnight on every day."),
    ],
)
def test_the_example_draws_the_current_times(wake, bed, said):
    assert i18n.render(example_msg(wake, bed), "en").endswith(said)


# --------------------------------------------------------------------------------------------- the documented examples

_DOC = (ROOT / "docs" / "configuration-options.md").read_text(encoding="utf-8")
_SECTION = _DOC[
    _DOC.index("### Different times per day with a schedule") : _DOC.index("### Wake-up time and Bedtime as")
]
_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _table(after: str) -> list[list[str]]:
    lines = _SECTION[_SECTION.index(after) :].splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("|---"))
    rows = []
    for line in lines[start + 1 :]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows


def _documented_week(after: str) -> tuple:
    drawn: dict[str, str] = {}
    for label, draw, *_rest in _table(after):
        if label == "Every day":
            names = _NAMES
        elif " to " in label:
            first, last = label.split(" to ")
            names = _NAMES[_NAMES.index(first) : _NAMES.index(last) + 1]
        else:
            names = tuple(label.split(", "))
        for name in names:
            drawn[name] = " ".join("-".join(p) for p in re.findall(r"(\d+:\d\d) to (\d+:\d\d)", draw))
    return tuple(_day(drawn[name]) for name in _NAMES)


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ("**Setting it up**", None),
        ("**Night shift every day", NIGHT_SHIFT),
        ("**Night shift Monday to Thursday", NIGHT_SHIFT_MON_THU),
    ],
)
def test_a_documented_week_gives_no_warning(after, expected):
    days = _documented_week(after)
    assert expected is None or days == expected
    assert check_week(days, WAKE, BED) == ()


def test_the_documented_late_bedtime_joins_over_midnight():
    friday, saturday = _table("#### To bed after midnight")
    ranges = [" ".join("-".join(p) for p in re.findall(r"(\d+:\d\d) to (\d+:\d\d)", r[1])) for r in (friday, saturday)]
    days = _week(*["6:15-20:30"] * 4, *ranges, "8:00-20:30")
    assert days == LATE_FRIDAY
    assert check_week(days, WAKE, BED) == ()
    without = (*days[:5], _day("8:00-23:00"), days[6])
    assert [f.kind for f in check_week(without, WAKE, BED)] == ["midnight_end"]


@pytest.mark.parametrize(
    ("drawn", "kinds"),
    [
        ("20:30-24:00 0:00-6:15", {"long_sleep"}),
        ("8:00-16:00", {"long_sleep"}),
        ("16:00-24:00", {"long_sleep", "midnight_end"}),
        ("6:15-8:00 17:00-20:30", {"extra_sleep"}),
    ],
)
def test_each_documented_mistake_is_warned_about(drawn, kinds):
    for part in drawn.split():
        assert " to ".join(part.split("-")) in _SECTION
    assert {f.kind for f in check_week(_week(drawn), WAKE, BED)} == kinds


def test_the_docs_link_points_at_the_section():
    heading = AWAKE_SCHEDULE_DOCS_URL.partition("#")[2]
    slugs = {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", _DOC, re.M)}
    assert heading in slugs


# ------------------------------------------------------------------------------------------------------ the pages


def _strings(lang: str) -> dict:
    return json.loads(
        (ROOT / "custom_components" / "climate_advisor" / "translations" / f"{lang}.json").read_text(encoding="utf-8")
    )


_HOME = {**FULL_CONFIG, "wake_time": "06:15:00", "sleep_time": "20:30:00", "briefing_time": "06:00:00"}


def _open(data: dict, week: Week | None = None):
    flow, captured = _make_options_flow(dict(data))
    flow.hass.config.language = "en"
    flow.hass.states.get.return_value = None

    async def read(_hass, _entity):
        return week

    return flow, captured, patch.object(config_flow, "async_read_week", read)


def _default(result: dict, key: str):
    marker = next(k for k in result["data_schema"].schema if str(k) == key)
    return marker.default() if callable(marker.default) else marker.default


def _run(coro):
    with patch("custom_components.climate_advisor.config_flow.ir.async_create_issue"):
        return asyncio.run(coro)


@pytest.mark.parametrize(("extra", "chosen"), [({}, "same_times"), ({"awake_schedule_entity": ENTITY}, "ha_schedule")])
def test_an_existing_home_opens_on_its_own_choice(extra, chosen):
    flow, captured, _ = _open({**_HOME, **extra})
    assert _default(_run(flow.async_step_schedule(None)), "wake_bed_from") == chosen
    assert not captured


def test_same_times_path_saves_once_and_clears_only_the_schedule():
    flow, captured, _ = _open({**_HOME, "awake_schedule_entity": ENTITY})
    page = _run(flow.async_step_schedule({"wake_bed_from": "same_times", **PAGE_1, "briefing_time": "05:30:00"}))
    assert page["step_id"] == "schedule_times" and not captured, "nothing is saved before the last page"
    assert (_default(page, "wake_time"), _default(page, "sleep_time")) == ("06:15:00", "20:30:00")
    _run(flow.async_step_schedule_times({"wake_time": "06:15:00", "sleep_time": "20:30:00"}))
    assert captured["data"] == {**_HOME, "awake_start_early": False, "briefing_time": "05:30:00"}
    assert flow.hass.config_entries.async_update_entry.call_count == 1


def test_schedule_path_reads_back_then_saves_once_and_keeps_both_times():
    flow, captured, reading = _open(_HOME, Week(NIGHT_SHIFT))
    with reading:
        page = _run(flow.async_step_schedule({"wake_bed_from": "ha_schedule", **PAGE_1}))
        assert page["step_id"] == "schedule_helper"
        assert {str(k) for k in page["data_schema"].schema} == {"awake_schedule_entity"}, "the two times are off"
        words = page["description_placeholders"]
        assert "6:15 AM" in words["own_times"] and "8:30 PM" in words["own_times"]
        assert words["example"].endswith("draw 6:15 AM to 8:30 PM on every day.")
        page = _run(flow.async_step_schedule_helper({"awake_schedule_entity": ENTITY}))
        assert page["step_id"] == "schedule_review" and not captured
        assert "up 4:00 PM, bed 8:00 AM the next day" in page["description_placeholders"]["week"]
        assert page["description_placeholders"]["check"].startswith("No warnings.")
        _run(flow.async_step_schedule_review({}))
    assert captured["data"] == {**_HOME, "awake_start_early": False, "awake_schedule_entity": ENTITY}
    assert flow.hass.config_entries.async_update_entry.call_count == 1


def test_a_week_that_looks_wrong_is_warned_about_and_can_still_be_saved():
    flow, captured, reading = _open(_HOME, Week(_week("20:30-24:00 0:00-6:15")))
    with reading:
        page = _run(flow.async_step_schedule_helper({"awake_schedule_entity": ENTITY}))
        check = page["description_placeholders"]["check"]
        assert check.startswith("Worth checking.") and "\n- " in check and "6:15 AM" in check
        _run(flow.async_step_schedule_review({}))
    assert captured["data"]["awake_schedule_entity"] == ENTITY


@pytest.mark.parametrize(
    ("week", "error"), [(None, "awake_schedule_unreadable"), (Week(((),) * 7), "awake_schedule_empty")]
)
def test_only_a_newly_picked_schedule_is_refused(week, error):
    flow, captured, reading = _open(_HOME, week)
    with reading:
        page = _run(flow.async_step_schedule_helper({"awake_schedule_entity": ENTITY}))
    assert page["step_id"] == "schedule_helper" and page["errors"] == {"awake_schedule_entity": error}
    assert not captured

    flow, captured, reading = _open({**_HOME, "awake_schedule_entity": ENTITY}, week)
    with reading:
        _run(flow.async_step_schedule({"wake_bed_from": "ha_schedule", **PAGE_1, "briefing_time": "05:30:00"}))
        page = _run(flow.async_step_schedule_helper({"awake_schedule_entity": ENTITY}))
        assert page["step_id"] == "schedule_review"
        if week is None:
            assert "can't be read right now" in page["description_placeholders"]["week"]
            assert page["description_placeholders"]["check"] == ""
        _run(flow.async_step_schedule_review({}))
    assert captured["data"]["awake_schedule_entity"] == ENTITY
    assert captured["data"]["briefing_time"] == "05:30:00", "a schedule that is away must not lock the briefing time"


def test_going_back_and_forth_keeps_the_times_and_reopening_the_last_page_never_saves():
    flow, captured, reading = _open(_HOME, Week(_week("7:00-22:00")))

    async def there_back_and_there():
        for _ in range(2):
            await flow.async_step_schedule({"wake_bed_from": "ha_schedule", **PAGE_1})
            await flow.async_step_schedule_helper({"awake_schedule_entity": ENTITY})
            assert (await flow.async_step_schedule_review(None))["step_id"] == "schedule_helper"
            await flow.async_step_schedule_helper({"awake_schedule_entity": ENTITY})
            await flow.async_step_schedule_review({})
            assert captured["data"]["awake_schedule_entity"] == ENTITY
            await flow.async_step_schedule({"wake_bed_from": "same_times", **PAGE_1})
            page = await flow.async_step_schedule_times(None)
            times = {k: _default(page, k) for k in ("wake_time", "sleep_time")}
            await flow.async_step_schedule_times(times)
            assert "awake_schedule_entity" not in captured["data"]

    with reading:
        _run(there_back_and_there())
    assert captured["data"] == {**_HOME, "awake_start_early": False}
    assert flow.hass.config_entries.async_update_entry.call_count == 4


def test_the_page_answers_what_about_the_night():
    """The owner asked "if they only make schedules for awake hours, what about night?": the page must say it."""
    step = _strings("en")["options"]["step"]
    text = step["schedule_helper"]["description"]
    for said in (
        "Draw the hours you are awake",
        "Everything you leave empty is night",
        "sets only the times",
        "{docs_url}",
    ):
        assert said in text
    assert "don't set wake-up or bedtime" in step["schedule"]["data_description"]["wake_bed_from"]
    assert "turned off" in step["schedule"]["description"]


@pytest.mark.parametrize("lang", i18n.LANGUAGES)
def test_the_pages_name_other_pages_as_they_are_shown(lang):
    texts = _strings(lang)
    options, choices = texts["options"]["step"], texts["selector"]["wake_bed_from"]["options"]
    menu = options["init"]["menu_options"]
    where = options["schedule"]["data_description"]["wake_bed_from"].casefold()
    for name in (*choices.values(), menu["comfort_periods"], menu["scheduler"]):
        assert name.casefold() in where, name
    how = options["schedule_helper"]["description"].casefold()
    for name in (choices["same_times"], menu["setpoints"]):
        assert name.casefold() in how, name
