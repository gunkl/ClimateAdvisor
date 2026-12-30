"""What changes for a home that updates (Issues #2054 and #2055): when it wakes up, goes to sleep and starts heating.

Occupant view: somebody updates from v1.0.66 or v1.0.115. Their house must wake up and go to sleep exactly when it did
before, and the thermostat must be told the same temperatures at the same times. The only homes that may notice
anything are the ones in ``MAY_START_EARLY`` below, and the release notes must name exactly those.

How it works: ``homes.json`` and ``zone_files.json.xz`` in ``tests_ha/upgrade_2055`` hold each home as the OLD
release really saved it (settings entry and zone files) and the week the OLD release then gave it, both made by running
that release (``tests_ha/upgrade_2055/make_saved_homes.py``). Here the current code starts from the same saved home and
lives the same week on a simulated clock.

**A failure here is a breaking change for people who update.** Do not make those files again to get past it: either
fix the change, or take it to the owner, who decides whether the release notes announce it.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta

import pytest

from tests_ha.upgrade_2055 import homes as h
from tests_ha.upgrade_2055.homes import quick  # noqa: F401 - a fixture

pytestmark = [pytest.mark.house, pytest.mark.slow]

NO_SCHEDULE = "Start early was on without an Awake Schedule and did nothing; it now starts before the wake-up time"
UNREADABLE = "Start early was on and the schedule is gone; it now starts before the normal wake-up time"

# THE ONLY HOMES ALLOWED TO DIFFER (Issues #2054 and #2055), and the only way they may: heating or cooling for a
# wake-up may start 30 minutes to 4 hours before it. Their wake-ups and bedtimes may not move, nor may the temperature
# at any other time. Every other home must not notice the update at all.
MAY_START_EARLY: dict[str, str] = {
    "plain times, start early": NO_SCHEDULE,
    "plain times, start early, summer": NO_SCHEDULE,
    "plain times, start early, radiators": NO_SCHEDULE,
    "plain times, start early, clocks go forward": NO_SCHEDULE,
    "plain times, start early, clocks go back": NO_SCHEDULE,
    "automation sets the times, start early": NO_SCHEDULE,
    "deleted schedule, start early": UNREADABLE,
}
EARLIEST = timedelta(minutes=240)
LATEST = timedelta(minutes=30)


def _moment(text: str) -> datetime:
    """A ``homes.clock`` text as a moment; EST and EDT tell the hour the clocks repeat apart."""
    stamp, _, zone = text.rpartition(" ")
    offset = {"EST": "-0500", "EDT": "-0400"}[zone]
    return datetime.strptime(f"{stamp} {offset}", "%Y-%m-%d %a %H:%M %z")


def _told(week: dict, at: datetime) -> str:
    """What the thermostat was set to at ``at``."""
    return [setting for when, setting in week["thermostat"] if _moment(when) <= at][-1]


def early_starts(old: dict, new: dict) -> list[tuple[str, timedelta]]:
    """The wake-ups that ``new`` prepares ahead of time and ``old`` did not, and how long ahead.

    Fails when the two weeks differ in any other way.
    """
    changes = sorted({_moment(when) for week in (old, new) for when, _setting in week["thermostat"]})
    found: dict[str, timedelta] = {}
    for at in changes:
        before, now = _told(old, at), _told(new, at)
        if before == now:
            continue
        wake = next((w for w in new["wakes"] if at < _moment(w)), None)
        assert wake is not None, f"{h.clock(at)}: {before} became {now}, with no wake-up ahead"
        ahead = _moment(wake) - at
        assert ahead <= EARLIEST, f"{h.clock(at)}: {before} became {now}, {ahead} before the wake-up at {wake}"
        assert now == _told(new, _moment(wake)), f"{h.clock(at)}: {now} is not what the wake-up at {wake} sets"
        found.setdefault(wake, ahead)
    for wake, ahead in found.items():
        assert ahead >= LATEST, f"only {ahead} before {wake}"
        start = _moment(wake) - ahead
        assert {_told(new, at) for at in changes if start <= at < _moment(wake)} == {_told(new, start)}, (
            f"the start before {wake} was given up again"
        )
    return list(found.items())


def _day(*thermostat: tuple[str, str]) -> dict:
    """One made-up day: up at 6:30, bed at 20:30."""
    day = "2027-01-18 Mon"
    return {
        "wakes": [f"{day} 06:30 EST"],
        "beds": [f"{day} 20:30 EST"],
        "thermostat": [["2027-01-17 Sun 20:30 EST", "heat 64"], *([f"{day} {at} EST", to] for at, to in thermostat)],
    }


_OLD_DAY = _day(("06:30", "heat 68"), ("20:30", "heat 64"))


@pytest.mark.parametrize(
    ("new", "minutes"),
    [
        (_OLD_DAY, None),
        (_day(("06:00", "heat 68"), ("20:30", "heat 64")), 30),
        (_day(("02:30", "heat 68"), ("20:30", "heat 64")), 240),
    ],
)
def test_an_early_start_is_told_from_no_change(new, minutes) -> None:
    found = [ahead for _wake, ahead in early_starts(_OLD_DAY, new)]
    assert found == ([] if minutes is None else [timedelta(minutes=minutes)])


@pytest.mark.parametrize(
    "new",
    [
        pytest.param(_day(("02:00", "heat 68"), ("20:30", "heat 64")), id="more than 4 hours ahead"),
        pytest.param(_day(("06:15", "heat 68"), ("20:30", "heat 64")), id="less than 30 minutes ahead"),
        pytest.param(_day(("05:30", "heat 70"), ("06:30", "heat 68"), ("20:30", "heat 64")), id="another temperature"),
        pytest.param(
            _day(("05:00", "heat 68"), ("05:30", "heat 64"), ("06:30", "heat 68"), ("20:30", "heat 64")),
            id="given up again",
        ),
        pytest.param(_day(("06:30", "heat 68"), ("20:00", "heat 64")), id="an early night"),
        pytest.param(_day(("06:30", "heat 67"), ("20:30", "heat 64")), id="a cooler day"),
    ],
)
def test_any_other_difference_is_refused(new) -> None:
    with pytest.raises(AssertionError):
        early_starts(_OLD_DAY, new)


def _mornings_ready(week: dict) -> int:
    """How many wake-ups found the thermostat already on that wake-up's temperature."""
    return sum(_told(week, _moment(w) - timedelta(minutes=1)) == _told(week, _moment(w)) for w in week["wakes"])


def test_the_table_names_exactly_the_homes_whose_start_early_did_nothing() -> None:
    """The two groups of the release notes, and proof from the old weeks that Start early was idle in them."""
    kept = h.load()
    assert list(kept) == list(h.HOMES)
    ready = {name: _mornings_ready(kept[name]["week"]) for name, home in h.HOMES.items() if home.start_early}
    assert {name for name, mornings in ready.items() if mornings == 0} == set(MAY_START_EARLY)
    assert all(h.HOMES[name].week is None or h.HOMES[name].schedule_deleted for name in MAY_START_EARLY)
    # The simulation does show an early start: this home had it working before the update.
    assert ready["every day drawn, start early"] == 7


@pytest.mark.parametrize("name", h.HOMES)
def test_the_saved_homes_are_what_the_old_release_writes(name) -> None:
    home, data = h.HOMES[name], h.load()[name]["saved"]["entry"]["data"]
    awake = {key: value for key, value in data.items() if key.startswith("awake_")}
    if home.release == h.V66:
        assert awake == {}, "v1.0.66 has no Awake Schedule and no Start early"
    elif home.week is None:
        assert awake in ({}, {"awake_start_early": home.start_early})
    else:
        assert awake == {"awake_schedule_entity": h.SCHEDULE, "awake_start_early": home.start_early}
    assert (data["wake_time"], data["sleep_time"]) == (h.WAKE, h.BED)
    removed = {key: data[key] for key in ("adaptive_setback_enabled", "max_setback_depth_f") if key in data}
    assert removed == ({"adaptive_setback_enabled": True, "max_setback_depth_f": 4.0} if home.learning_page else {})


@pytest.mark.parametrize("name", [n for n, home in h.HOMES.items() if home.learning_page])
async def test_the_day_under_way_is_kept(hass, freezer, tmp_path, quick, name) -> None:  # noqa: F811
    """Settings and a day's record with the removed Adaptive Setback in them (Issue #2058) load, and the day goes on."""
    saved = h.load()[name]["saved"]
    state = next(f for n, f in saved["files"].items() if n.startswith("climate_advisor_state_"))
    before = state["today_record"]
    assert "setback_was_adaptive" in before
    freezer.move_to(h.HOMES[name].start)
    house = await h.start_house(hass, freezer, tmp_path, h.HOMES[name], saved, h.HOMES[name].start)
    try:
        after = asdict(house.coordinator.day_record.record)  # noqa: SLF001
    finally:
        await house.close()
    assert after["date"] == before["date"]
    assert before["hvac_runtime_minutes"] > 0, "nothing to lose: the home had not heated yet"
    lost = {k: v for k, v in before.items() if k in after and isinstance(v, int | float) and after[k] < v}
    assert not lost, "the day started again from nothing"
    assert set(before) - set(after) == {"setback_was_adaptive"}


@pytest.mark.timeout(900)  # a loaded machine; 5 s alone, radiators 25 s
@pytest.mark.parametrize("name", h.HOMES)
async def test_the_week_after_the_update(hass, freezer, tmp_path, hass_storage, quick, name) -> None:  # noqa: F811
    kept = h.load()[name]
    old = kept["week"]
    new = await h.live_a_week(hass, freezer, tmp_path, hass_storage, h.HOMES[name], kept["saved"])

    assert new["wakes"] == old["wakes"], "a wake-up moved: nobody's may"
    assert new["beds"] == old["beds"], "a bedtime moved: nobody's may"
    assert new["refused"] == old["refused"]
    if name in MAY_START_EARLY:
        assert early_starts(old, new), "Start early is on and still does nothing"
    else:
        assert new["thermostat"] == old["thermostat"], "the thermostat was told something else, or at another time"
