"""Issue #2055: the check of a drawn awake schedule, judged on the nights the engine really makes of it, and its words.

Occupant: someone who drew the hours they sleep, forgot a day, or split the day in two is told so in plain words; a
night-shift worker with a correct drawing is left alone.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from custom_components.climate_advisor import awake_schedule as aw
from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.awake_schedule_text import finding_msg, own_times_msg

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _catalogs():
    i18n.ensure_catalogs()


def _minute(text: str) -> int:
    hour, minute = text.split(":")
    return int(hour) * 60 + int(minute)


def _days(*days: str) -> aw.Days:
    """One text per weekday from Monday: "06:30-21:30", "" or several separated by a space."""
    return tuple(tuple(tuple(_minute(t) * 60 for t in b.split("-")) for b in day.split()) for day in days)


def _check(*days: str, wake: str = "06:15", bed: str = "20:30") -> list[tuple]:
    return [tuple(f) for f in aw.check_week(_days(*days), _minute(wake), _minute(bed))]


def _at(day: int, clock: str) -> int:
    return day * 1440 + _minute(clock)


NORMAL = "06:15-20:30"
NIGHTS = "00:00-08:00 16:00-24:00"
EVERY_DAY = tuple(range(7))


@pytest.mark.parametrize(
    "week",
    [
        [NORMAL] * 7,
        ["06:30-22:00"] * 4 + ["06:30-24:00", "00:00-00:45 09:00-24:00", "00:00-01:00 09:00-22:00"],
        [NIGHTS] * 7,  # documented: a night shift every day, asleep 8:00 to 16:00
        # documented: night shift Monday to Thursday, normal weekend (two sleeps start on Friday, 9 hours apart)
        ["08:00-24:00", NIGHTS, NIGHTS, NIGHTS, "00:00-08:00 14:00-23:00", "08:00-23:00", "08:00-23:00"],
        ["06:15-13:00 15:30-20:30"] * 7,  # a gap under 3 hours is not a sleep
        ["08:00-20:00"] * 7,  # exactly 12 hours of sleep
        # a rotating week with an all-nighter: 6 sleeps
        ["06:00-22:00", "06:00-24:00", "00:00-24:00", "00:00-08:00 20:00-24:00", "00:00-09:00 14:30-23:00"]
        + ["09:00-23:00"] * 2,
    ],
)
def test_a_good_week_has_no_findings(week):
    assert _check(*week) == []


def test_a_day_without_a_block():
    assert _check(*[NORMAL] * 5, "", "") == [("plain_day", (5, 6), ())]
    assert _check(*[""] * 7) == [("plain_day", EVERY_DAY, ())]


def test_only_the_tail_of_friday_leaves_saturday_on_the_plain_times():
    """Saturday has a block, but its wake-up is the plain one: the engine's own rule decides, not the drawing."""
    week = [*[NORMAL] * 4, "06:15-24:00", "00:00-00:30", NORMAL]
    assert _check(*week) == [("plain_day", (5,), ())]
    plan = aw.build_plan(_days(*week), _minute("06:15"), _minute("20:30"))
    assert (_at(5, "06:15"), _at(5, "20:30")) in plan.blocks


def test_a_day_split_in_two_names_both_sleeps():
    split = "06:15-08:00 17:00-20:30"
    assert _check(split, *[NORMAL] * 6) == [
        ("extra_sleep", (0,), ((_at(0, "08:00"), _at(0, "17:00")), (_at(0, "20:30"), _at(1, "06:15"))))
    ]
    # the same mistake every day is one finding
    [(kind, days, sleeps)] = _check(*[split] * 7)
    assert (kind, days, len(sleeps)) == ("extra_sleep", EVERY_DAY, 2)


def test_a_split_day_warns_even_when_an_all_nighter_keeps_the_week_at_seven_sleeps():
    week = ["06:15-08:00 17:00-20:30", "06:15-24:00", NIGHTS, "00:00-08:00 14:00-23:00", NORMAL, NORMAL, NORMAL]
    assert len(aw.build_plan(_days(*week), 375, 1230).blocks) == 8
    week[3] = "00:00-20:30"
    assert len(aw.build_plan(_days(*week), 375, 1230).blocks) == 7
    assert [(f[0], f[1]) for f in _check(*week)] == [("extra_sleep", (0,))]


def test_an_eighth_sleep_warns_with_long_awake_stretches():
    week = ["01:00-10:00 14:00-23:00", *["08:00-22:00"] * 5, "08:00-20:00"]
    assert _check(*week) == [
        ("extra_sleep", (0,), ((_at(0, "10:00"), _at(0, "14:00")), (_at(0, "23:00"), _at(1, "08:00"))))
    ]


def test_a_short_awake_stretch_alone_on_its_day_names_the_sleeps_around_it():
    week = ["18:00-22:00", *["08:00-22:00"] * 6]
    findings = _check(*week)
    assert findings[0] == (
        "extra_sleep",
        (0,),
        ((_at(-1, "22:00"), _at(0, "18:00")), (_at(0, "22:00"), _at(1, "8:00"))),
    )
    assert findings[1] == ("long_sleep", (6,), ((_at(6, "22:00"), _at(7, "18:00")),))


def test_sleep_hours_drawn_by_mistake():
    assert _check(*["00:00-06:15 20:30-24:00"] * 7) == [
        ("long_sleep", EVERY_DAY, ((_at(0, "06:15"), _at(0, "20:30")),))
    ]
    # a night-shift worker who drew the sleep
    assert _check(*["08:00-16:00"] * 7) == [("long_sleep", EVERY_DAY, ((_at(0, "16:00"), _at(1, "08:00")),))]


def test_a_night_shift_drawn_only_to_midnight():
    assert _check(*["16:00-24:00"] * 7) == [
        ("long_sleep", EVERY_DAY, ((_at(0, "00:00"), _at(0, "16:00")),)),
        ("midnight_end", EVERY_DAY, ()),
    ]


def test_midnight_end_only_for_a_block_that_is_not_continued():
    assert _check(*[NORMAL] * 4, "06:15-24:00", NORMAL, NORMAL) == [("midnight_end", (4,), ())]
    assert _check(*[NORMAL] * 6, "06:15-24:00") == [("midnight_end", (6,), ())]  # Sunday, into Monday
    # a plain bedtime of midnight is what the household set, not a drawing that was cut off
    assert _check(*[NORMAL] * 6, "", bed="00:00") == [("plain_day", (6,), ())]


@pytest.mark.parametrize("day", ["00:00-24:00", "00:00-10:00 12:30-24:00"])
def test_no_sleep_at_all(day):
    assert _check(*[day] * 7) == [("no_sleep", (), ())]


# ---- the words ----


def _texts(week: list[str], lang: str = "en") -> list[str]:
    return [i18n.render(finding_msg(f), lang) for f in aw.check_week(_days(*week), _minute("06:15"), _minute("20:30"))]


def test_sentences_name_the_days_and_times():
    assert _texts([NORMAL] * 5 + ["", ""])[0].startswith("Saturday and Sunday: no wake-up time drawn")
    assert _texts([""] * 7)[0].startswith("Every day: ")
    [split] = _texts(["06:15-08:00 17:00-20:30", *[NORMAL] * 6])
    assert split.startswith("Monday: ") and "8:00 AM to 5:00 PM and 8:30 PM to 6:15 AM" in split
    [swapped] = _texts(["00:00-06:15 20:30-24:00"] * 7, "de")
    assert swapped.startswith("Jeden Tag: Schlaf 6:15 bis 20:30") or "06:15 bis 20:30" in swapped
    assert "3 hours" in _texts(["00:00-24:00"] * 7)[0]
    assert i18n.render(own_times_msg(375, 1230), "en").startswith("Turned off: 6:15 AM and 8:30 PM.")


ONE_OF_EACH = [
    aw.WeekFinding("plain_day", (5, 6), ()),
    aw.WeekFinding("extra_sleep", (0,), ((480, 1020), (1230, 1815))),
    aw.WeekFinding("long_sleep", EVERY_DAY, ((375, 1230),)),
    aw.WeekFinding("midnight_end", (4,), ()),
    aw.WeekFinding("no_sleep", (), ()),
]


@pytest.mark.parametrize("lang", i18n.LANGUAGES)
def test_every_sentence_exists_in_every_language(lang):
    catalog = json.loads((i18n.default_i18n_dir() / "dashboard" / f"{lang}.json").read_text(encoding="utf-8"))
    messages = [*map(finding_msg, ONE_OF_EACH), own_times_msg(375, 1230)]
    for msg in messages:
        assert msg.key in catalog
        text = i18n.render(msg, lang)
        assert text and i18n.BAD_PARAM not in text and "{" not in text
        wire = json.loads(json.dumps(msg.to_wire()))
        assert i18n.Msg.from_wire(wire).to_wire() == wire and i18n.render(i18n.Msg.from_wire(wire), lang) == text
    assert len({i18n.render(finding_msg(aw.WeekFinding("plain_day", (d,), ())), lang) for d in range(7)}) == 7


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_the_dashboard_shows_the_same_sentence_whatever_the_viewers_time_zone(tmp_path):
    """The times are the household's wall clock: a phone set to another time zone still reads 6:15."""
    wires = [m.to_wire() for m in (*map(finding_msg, ONE_OF_EACH), own_times_msg(375, 1230))]
    (tmp_path / "wires.json").write_text(json.dumps(wires), encoding="utf-8")
    script = tmp_path / "run.mjs"
    script.write_text(
        f"""
import fs from 'node:fs';
import {{ loadRuntime }} from {json.dumps((ROOT / "tests" / "i18n_node_shim.mjs").as_uri())};
const hass = {{ language: 'en', locale: {{ language: 'en', time_zone: 'local', time_format: 'language' }},
  config: {{ time_zone: 'Asia/Tokyo' }} }};
const {{ CAI18N }} = loadRuntime({{ hass }});
await CAI18N.init({{ base: 'i18n/', areas: ['dashboard', 'common'], language: 'en' }});
const wires = JSON.parse(fs.readFileSync({json.dumps(str(tmp_path / "wires.json"))}, 'utf8'));
console.log(JSON.stringify(wires.map((w) => CAI18N.tw(w))));
""",
        encoding="utf-8",
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [i18n.render(i18n.Msg.from_wire(w), "en") for w in wires]
