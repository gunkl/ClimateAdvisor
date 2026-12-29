"""The homes of the Issue #2055 upgrade test, and one way to live a week in each (real Home Assistant, simulated clock).

Used twice with exactly the same code: ``make_saved_homes.py`` runs it on an OLD release to make the saved homes,
``tests_ha/test_upgrade_schedule_2055.py`` runs it on the current code from that saved data and compares.

A home is saved on a Saturday at 14:00, after a day and a night on the old release, and its week runs from there to
the next Saturday 14:00. ``live_a_week`` returns what the people in it notice, on the house's own clock:

* ``wakes`` / ``beds``: every wake-up and bedtime Climate Advisor acted on;
* ``thermostat``: every change of the thermostat's mode or set temperature ("heat 68"), whoever caused it;
* ``refused``: the automation's changes of the Wake-up time entity that were refused.
"""

from __future__ import annotations

import json
import logging
import lzma
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from tests_ha.house import builder
from tests_ha.house.sim_profile import SimProfile

HOMES_FILE = Path(__file__).with_name("homes.json")  # settings, room, thermostat and the old release's week
ZONE_FILES = Path(__file__).with_name("zone_files.json.xz")  # the zone files the old release left (5 MB unpacked)
TZ = ZoneInfo("America/New_York")
STEP_S = 1800
ENTRY_ID = "upgraded_home"
SCHEDULE = "schedule.family_awake"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WAKE, BED = "06:30:00", "20:30:00"  # the plain times every home has saved

V66, V115 = "v1.0.66", "v1.0.115"
WINTER = datetime(2027, 1, 16, 14, tzinfo=TZ)
SUMMER = datetime(2027, 7, 17, 14, tzinfo=TZ)
CLOCK_FORWARD = datetime(2027, 3, 13, 14, tzinfo=TZ)  # the clocks jump the night after
CLOCK_BACK = datetime(2027, 11, 6, 14, tzinfo=TZ)

Week = dict[str, list[tuple[str, str]]]


def _week(every: list[tuple[str, str]], **own: list[tuple[str, str]]) -> Week:
    return {day: own.get(day, every) for day in DAYS}


_DAY = [("06:30:00", "20:30:00")]
WEEKDAY_WEEKEND = _week(_DAY, saturday=[("08:00:00", "23:00:00")], sunday=[("08:00:00", "21:30:00")])
MISSING_SUNDAY = _week([("05:30:00", "21:30:00")], sunday=[])
EMPTY = _week([])
SLEEP_HOURS = _week([("00:00:00", "06:30:00"), ("20:30:00", "24:00:00")])
TWO_SLEEPS = _week([("06:30:00", "08:00:00"), ("17:00:00", "20:30:00")])
# Friday runs to 0:30; Saturday holds only that half hour, so its own day is on the plain times.
AFTER_MIDNIGHT_ONLY = _week(_DAY, friday=[("06:30:00", "24:00:00")], saturday=[("00:00:00", "00:30:00")])
# PLAN-schedule.md 3c: at work Monday to Thursday nights, a normal weekend.
_NIGHT = [("00:00:00", "08:00:00"), ("16:00:00", "24:00:00")]
NIGHT_SHIFT = {
    "monday": [("08:00:00", "24:00:00")],
    "tuesday": _NIGHT,
    "wednesday": _NIGHT,
    "thursday": _NIGHT,
    "friday": [("00:00:00", "08:00:00"), ("14:00:00", "23:00:00")],
    "saturday": [("08:00:00", "23:00:00")],
    "sunday": [("08:00:00", "23:00:00")],
}
# A Saturday bedtime at 1:30, a time the autumn clock change shows twice.
LATE_SATURDAY = _week(
    _DAY, saturday=[("08:00:00", "24:00:00")], sunday=[("00:00:00", "01:30:00"), ("08:00:00", "21:30:00")]
)

# (days after the Saturday the week starts, time, entity, new value): what the household's own automation sets.
AUTOMATION = (
    (1, "19:00", "wake_time", "07:30:00"),  # Sunday evening, for Monday
    (3, "07:00", "wake_time", "06:30:00"),  # Tuesday, still asleep by the old time and awake by the new one
    (4, "12:00", "sleep_time", "22:00:00"),
    (5, "21:00", "wake_time", "05:30:00"),
)


@dataclass(frozen=True)
class Home:
    """One household that updates."""

    release: str
    week: Week | None = None
    start_early: bool = False
    schedule_deleted: bool = False
    start: datetime = WINTER
    radiators: bool = False
    automation: tuple[tuple[int, str, str, str], ...] = field(default=())
    learning_page: bool = False  # the learning settings page was saved once: Adaptive Setback on, depth 4 (Issue #2058)


HOMES: dict[str, Home] = {
    # v1.0.66 has no Awake Schedule and no Start Early.
    "v66 plain times": Home(V66, learning_page=True),
    "v66 plain times, summer": Home(V66, start=SUMMER),
    "v66 plain times, radiators": Home(V66, radiators=True),
    "v66 automation sets the times": Home(V66, automation=AUTOMATION),
    "v66 clocks go forward": Home(V66, start=CLOCK_FORWARD),
    "v66 clocks go back": Home(V66, start=CLOCK_BACK),
    # v1.0.115, no Awake Schedule.
    "plain times": Home(V115, learning_page=True),
    "plain times, start early": Home(V115, start_early=True),
    "plain times, start early, summer": Home(V115, start_early=True, start=SUMMER),
    "plain times, start early, radiators": Home(V115, start_early=True, radiators=True),
    "plain times, start early, clocks go forward": Home(V115, start_early=True, start=CLOCK_FORWARD),
    "plain times, start early, clocks go back": Home(V115, start_early=True, start=CLOCK_BACK),
    "automation sets the times": Home(V115, automation=AUTOMATION),
    "automation sets the times, start early": Home(V115, start_early=True, automation=AUTOMATION),
    # v1.0.115, Awake Schedule.
    "every day drawn": Home(V115, WEEKDAY_WEEKEND, automation=AUTOMATION[:1]),  # which is refused
    "every day drawn, start early": Home(V115, WEEKDAY_WEEKEND, start_early=True, learning_page=True),
    "every day drawn, start early, summer": Home(V115, WEEKDAY_WEEKEND, start_early=True, start=SUMMER),
    "missing day": Home(V115, MISSING_SUNDAY),
    "missing day, start early": Home(V115, MISSING_SUNDAY, start_early=True),
    "empty schedule": Home(V115, EMPTY),
    "empty schedule, start early": Home(V115, EMPTY, start_early=True),
    "deleted schedule": Home(V115, WEEKDAY_WEEKEND, schedule_deleted=True),
    "deleted schedule, start early": Home(V115, WEEKDAY_WEEKEND, start_early=True, schedule_deleted=True),
    "sleep hours drawn by mistake": Home(V115, SLEEP_HOURS),
    "two sleeps a day": Home(V115, TWO_SLEEPS),
    "day with only an after-midnight piece": Home(V115, AFTER_MIDNIGHT_ONLY),
    "night shift": Home(V115, NIGHT_SHIFT),
    "night shift, start early": Home(V115, NIGHT_SHIFT, start_early=True),
    "late Saturday, clocks go forward": Home(V115, LATE_SATURDAY, start=CLOCK_FORWARD),
    "late Saturday, clocks go back": Home(V115, LATE_SATURDAY, start=CLOCK_BACK),
}


def load() -> dict[str, Any]:
    """Every home that was made: ``{name: {"saved": what the old release left, "week": what it then did}}``."""
    if not HOMES_FILE.exists():
        return {}
    homes = json.loads(HOMES_FILE.read_text(encoding="utf-8"))
    files = json.loads(lzma.decompress(ZONE_FILES.read_bytes()))
    return {n: {**home, "saved": {**home["saved"], "files": files[n]}} for n, home in homes.items()}


def store(homes: dict[str, Any]) -> None:
    """Write what ``load`` reads, in the order of ``HOMES``."""
    homes = {name: homes[name] for name in HOMES if name in homes}
    files = {name: home["saved"]["files"] for name, home in homes.items()}
    ZONE_FILES.write_bytes(lzma.compress(json.dumps(files).encode("utf-8")))
    plain = {
        n: {**home, "saved": {k: v for k, v in home["saved"].items() if k != "files"}} for n, home in homes.items()
    }
    HOMES_FILE.write_text(json.dumps(plain, indent=1) + "\n", encoding="utf-8")


def clock(at: datetime) -> str:
    """The moment as the house's clock shows it, to the minute (the zone's abbreviation tells a repeated hour apart)."""
    return at.astimezone(TZ).strftime("%Y-%m-%d %a %H:%M %Z")


def _thermostat(state: Any) -> str:
    """``heat 68``, ``off``, ``heat_cool 64-78``."""
    if state is None or state.state in ("off", "unavailable", "unknown"):
        return "off" if state is None else state.state
    a = state.attributes
    if a.get("temperature") is not None:
        return f"{state.state} {a['temperature']:g}"
    return f"{state.state} {a.get('target_temp_low')}-{a.get('target_temp_high')}"


async def _nothing(_self: Any) -> None:
    """In place of record keeping."""


@contextmanager
def without_record_keeping() -> Any:
    """Leave out what only shows or records things: the entities' states, the plan drawn on the dashboard, the check
    that Climate Advisor kept its promises, the archive of the shadow predictions, and saving files during the week.
    None of it decides anything: all 30 weeks came out the same with it left in, on the old releases and on 1.0.120."""
    from custom_components.climate_advisor.chart_log import ChartStateLog
    from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator as Coordinator
    from custom_components.climate_advisor.learning import LearningEngine

    if hasattr(Coordinator, "watch"):
        from custom_components.climate_advisor.watch_live import WatchLive

        promises = (WatchLive, "tick")
    else:  # an old release: the coordinator had the check itself
        promises = (Coordinator, "_tick_household_promises")
    if hasattr(Coordinator, "v4"):
        from custom_components.climate_advisor.v4_live import V4Live

        model = (V4Live, "shadow_cycle")
    else:
        model = (Coordinator, "_v4_shadow_cycle")
    if hasattr(Coordinator, "timeline"):
        from custom_components.climate_advisor.timeline_live import TimelineLive

        plan = (TimelineLive, "run")
    else:
        plan = (Coordinator, "_timeline_shadow_run")
    with (
        patch.object(Coordinator, "async_update_listeners", lambda _self: None),
        patch.object(*plan, lambda _self, _trigger: None),
        patch.object(Coordinator, "_async_save_state", _nothing),
        patch.object(ChartStateLog, "save", lambda _self: None),
        patch.object(LearningEngine, "save_state", lambda _self: None),
        patch.object(*promises, lambda _self: None),
        patch.object(*model, _nothing),
    ):
        yield


@pytest.fixture
def quick() -> Any:
    """What a simulated week can do without: debug lines and record keeping."""
    logging.disable(logging.INFO)
    with without_record_keeping():
        yield
    logging.disable(logging.NOTSET)


async def add_schedule(hass: Any, hass_storage: dict[str, Any], week: Week) -> None:
    """Home Assistant's own schedule helper, as its editor saves it."""
    items = [
        {
            "id": "family_awake",
            "name": "Family awake",
            **{day: [{"from": a, "to": b} for a, b in week[day]] for day in DAYS},
        }
    ]
    hass_storage["schedule"] = {"key": "schedule", "version": 1, "minor_version": 1, "data": {"items": items}}
    assert await async_setup_component(hass, "schedule", {})
    await hass.async_block_till_done()
    assert hass.states.get(SCHEDULE) is not None


async def remove_schedule(hass: Any) -> None:
    component = hass.data.get("entity_components", {}).get("schedule")
    for entity in list(component.entities) if component is not None else []:
        await entity.async_remove()


async def start_house(hass: Any, freezer: Any, tmp_path: Path, home: Home, saved: dict[str, Any], start: datetime):
    """The house with Climate Advisor running on ``saved`` (settings entry, zone files, room and thermostat)."""
    summer = (
        home.start == SUMMER
    )  # warm nights, but no day hot enough for an overnight pre-cool, which outranks Start early
    number_timers(hass.loop)
    hass.bus._debug = False  # noqa: SLF001 - read once, before ``quick`` switched debug lines off
    hass.loop.set_debug(False)  # a traceback per callback doubles the run time
    async_mock_service(hass, "notify", "send_email")
    entry = saved["entry"]
    for name, content in saved["files"].items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")

    async def _thermostat_as_left(house: Any) -> None:
        sim = hass.data[builder.SIM_DOMAIN][house.sim_entry.entry_id]["thermostat_entity"]
        if saved["thermostat"] is not None:
            sim._target_temp = saved["thermostat"]  # noqa: SLF001
            sim.async_write_ha_state()

    def _entry(**kwargs: Any) -> MockConfigEntry:
        if kwargs["domain"] == builder.CA_DOMAIN:
            kwargs |= {"entry_id": ENTRY_ID, "title": entry["title"], "unique_id": entry["unique_id"]}
        return MockConfigEntry(**kwargs)

    sim_config = (SimProfile.radiators() if home.radiators else SimProfile.preset("normal")).to_sim_config()
    with (
        patch.object(builder, "_seed_entry", lambda: entry),
        patch.object(builder, "MockConfigEntry", _entry),
    ):
        return await builder.build_house(
            hass,
            freezer,
            tmp_path,
            units="us",
            time_zone=str(TZ),
            start=start,
            initial_indoor_f=saved["indoor"],
            initial_hvac_mode=saved["mode"],
            before_ca_setup=_thermostat_as_left,
            ca_config=entry["data"],
            sim_config={"tick_seconds": STEP_S, **sim_config},
            outdoor_f=77.5 if summer else 30.0,
            high_f=86.0 if summer else 34.0,
            low_f=70.0 if summer else 24.0,
        )


def number_timers(loop: Any) -> None:
    """Remember the order in which timers are set, for ``_fire_in_order``."""
    if hasattr(loop, "_timer_order"):
        return
    loop._timer_order = {}
    call_at = loop.call_at

    def _call_at(*args: Any, **kwargs: Any) -> Any:
        handle = call_at(*args, **kwargs)
        loop._timer_order[id(handle)] = (len(loop._timer_order), handle)
        return handle

    loop.call_at = _call_at


def _fire_in_order(hass: Any) -> None:
    """Fire what is due, earliest first, as a real clock does.

    ``async_fire_time_changed`` takes the loop's timers in the order of its heap, so with half an hour in one step any
    extra timer (a Repairs notice saved later, say) would reshuffle the thermostat's and Climate Advisor's own checks.
    """
    order = hass.loop._timer_order  # noqa: SLF001
    hass.loop._scheduled.sort(key=lambda h: (h.when(), order.get(id(h), (-1,))[0]))  # noqa: SLF001 - sorted is a heap
    async_fire_time_changed(hass)


async def advance_to(house: Any, when: datetime) -> None:
    """Turn the clock on to ``when`` in steps of half an hour, one second past it.

    Every schedule time here is on a half hour, so wake-ups and bedtimes are met to the second; anything else (an early
    start) is met within 30 minutes. A week is 336 steps instead of the 20,000 of ``House.advance``. Longer steps do not
    work: the simulated heating runs for a whole step and overshoots, which changes what the home does.
    """
    while (now := dt_util.utcnow()) < when:
        mark = datetime.fromtimestamp((now.timestamp() // STEP_S + 1) * STEP_S + 1, UTC)
        house.freezer.move_to(min(mark, when))
        _fire_in_order(house.hass)
        await house._drain()  # noqa: SLF001


async def _set_time(house: Any, key: str, value: str) -> bool:
    """The household's automation sets the Wake-up time or Bedtime entity; False when it is refused."""
    entity = er.async_get(house.hass).async_get_entity_id("time", builder.CA_DOMAIN, f"{ENTRY_ID}_{key}")
    assert entity is not None
    try:
        await house.hass.services.async_call("time", "set_value", {"entity_id": entity, "time": value}, blocking=True)
    except ServiceValidationError:
        return False
    await house._drain()  # noqa: SLF001
    return True


async def live_a_week(
    hass: Any, freezer: Any, tmp_path: Path, hass_storage: Any, home: Home, saved: dict, days: int = 7
) -> dict:
    """Start Climate Advisor from ``saved`` on ``home.start`` and return the week (see the module docstring)."""
    from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator as Coordinator

    seen: dict[str, list[Any]] = {"wakes": [], "beds": [], "thermostat": [], "refused": []}

    def _noting(name: str, into: str) -> Any:
        original = getattr(Coordinator, name)

        async def _noted(self: Any, now: datetime) -> None:
            seen[into].append(clock(dt_util.utcnow()))
            await original(self, now)

        return patch.object(Coordinator, name, _noted)

    def _note_thermostat(event: Any) -> None:
        if event.data["entity_id"] != builder.CLIMATE_ENTITY:
            return
        settings, now = seen["thermostat"], clock(dt_util.utcnow())
        if len(settings) > 1 and settings[-1][0] == now:
            settings.pop()  # of several commands in one minute only the last counts
        shown = _thermostat(event.data["new_state"])
        if shown != settings[-1][1]:
            settings.append([now, shown])

    if home.week is not None and not home.schedule_deleted:
        freezer.move_to(home.start)
        await hass.config.async_set_time_zone(str(TZ))
        await add_schedule(hass, hass_storage, home.week)
    with _noting("_async_morning_wakeup", "wakes"), _noting("_async_bedtime", "beds"):
        house = await start_house(hass, freezer, tmp_path, home, saved, home.start)
        try:
            seen["thermostat"].append([clock(dt_util.utcnow()), _thermostat(hass.states.get(builder.CLIMATE_ENTITY))])
            unsub = hass.bus.async_listen("state_changed", _note_thermostat)
            for day, at, key, value in home.automation:
                hour, minute = map(int, at.split(":"))
                await advance_to(house, (home.start + timedelta(days=day)).replace(hour=hour, minute=minute))
                if not await _set_time(house, key, value):
                    seen["refused"].append([clock(dt_util.utcnow()), key, value])
            await advance_to(house, home.start + timedelta(days=days))
            unsub()
        finally:
            await house.close()
            await remove_schedule(hass)
    return seen
