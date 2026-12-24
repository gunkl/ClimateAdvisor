"""Issue #2008: each day's own wake-up and bedtime from a schedule helper, in every place that asks about a night."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import awake_schedule as aw
from custom_components.climate_advisor import awake_schedule_live as live
from custom_components.climate_advisor import night_replay, v4_shadow
from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor import schedule_times as st
from custom_components.climate_advisor.automation import _in_sleep_window, compute_bedtime_setback, pre_cool_waking_date
from custom_components.climate_advisor.coordinator import _compute_target_band_schedule
from custom_components.climate_advisor.invariant_watchdog import PromiseConfig
from custom_components.climate_advisor.prediction_accuracy import _sleep_boundaries

TZ = ZoneInfo("America/Los_Angeles")
ENTITY = "schedule.awake"
H = 3600


def _h(text: str) -> int:
    hour, minute = text.split(":")
    return int(hour) * H + int(minute) * 60


def _days(*days: str) -> aw.Days:
    """One text per weekday from Monday: "06:30-21:30", "" or several separated by a space."""
    return tuple(tuple(tuple(_h(t) for t in b.split("-")) for b in day.split()) for day in days)


# The request of Issue #2008.
FAMILY = _days(*["06:30-21:30"] * 4, "06:30-21:45", "07:15-21:45", "07:15-21:30")


def _at(day: int, clock: str) -> datetime:
    """December 2026: the 21st is a Monday."""
    hour, minute = clock.split(":")
    return datetime(2026, 12, day, int(hour), int(minute), tzinfo=TZ)


def _plan(days: aw.Days, wake: str = "06:30", bed: str = "22:30") -> aw.SleepPlan:
    return aw.build_plan(days, _h(wake) // 60, _h(bed) // 60)


def _nights(plan: aw.SleepPlan, first: int = 21) -> list[str]:
    out, night = [], plan.night(_at(first, "12:00"))
    for _ in range(7):
        assert night is not None
        out.append(f"{night[0]:%a %H:%M}-{night[1]:%a %H:%M}")
        night = plan.night(night[1])
    return out


# ---- the plan ----


def test_each_night_has_its_own_times():
    assert _nights(_plan(FAMILY)) == [
        "Mon 21:30-Tue 06:30",
        "Tue 21:30-Wed 06:30",
        "Wed 21:30-Thu 06:30",
        "Thu 21:30-Fri 06:30",
        "Fri 21:45-Sat 07:15",
        "Sat 21:45-Sun 07:15",
        "Sun 21:30-Mon 06:30",
    ]


def test_bedtime_after_midnight_belongs_to_the_evening_before():
    plan = _plan(
        _days(
            "06:30-22:00",
            "06:30-22:00",
            "06:30-22:00",
            "06:30-22:00",
            "06:30-24:00",
            "00:00-00:45 09:00-24:00",
            "00:00-01:00 09:00-22:00",
        )
    )
    assert _nights(plan)[4:6] == ["Sat 00:45-Sat 09:00", "Sun 01:00-Sun 09:00"]
    assert not plan.in_sleep(_at(26, "00:30"))
    assert plan.in_sleep(_at(26, "00:45"))


def test_a_night_shift_sleeps_by_day():
    plan = _plan(_days(*["00:00-08:00 16:00-24:00"] * 7))
    assert _nights(plan)[0] == "Mon 08:00-Mon 16:00"  # at noon it is asleep
    assert plan.in_sleep(_at(21, "12:00")) and not plan.in_sleep(_at(21, "03:00"))


def test_a_short_hole_is_not_a_night():
    plan = _plan(_days(*["06:30-13:00 15:59-22:00"] * 7))
    assert not plan.in_sleep(_at(21, "14:00"))
    assert _plan(_days(*["06:30-13:00 16:00-22:00"] * 7)).in_sleep(_at(21, "14:00"))


def test_a_day_without_a_block_uses_the_normal_times():
    days = _days("06:00-21:00", "", "06:00-21:00", "06:00-21:00", "06:00-24:00", "00:00-01:00", "08:00-21:00")
    nights = _nights(_plan(days))
    assert nights[0] == "Mon 21:00-Tue 06:30" and nights[1] == "Tue 22:30-Wed 06:00"
    assert nights[4:6] == ["Sat 01:00-Sat 06:30", "Sat 22:30-Sun 08:00"]  # Friday's late evening is not Saturday's day


def test_an_empty_schedule_is_the_normal_times_and_always_on_never_sleeps():
    assert _nights(_plan(_days(*[""] * 7)))[0] == "Mon 22:30-Tue 06:30"
    always = _plan(_days(*["00:00-24:00"] * 7))
    assert always == aw.SleepPlan(()) and not always.in_sleep(_at(21, "03:00"))
    assert always.night(_at(21, "03:00")) is None and always.next_event(_at(21, "03:00")) is None
    assert always.events(_at(21, "00:00"), _at(28, "00:00")) == [] and always.awake_share(_at(21, "3:00"), 2, 1) == 1.0
    assert always.last_bed(_at(21, "03:00")) is None


@pytest.mark.parametrize(
    ("wake", "bed"), [("06:30", "22:30"), ("09:00", "01:00"), ("16:00", "08:00"), ("07:00", "07:00")]
)
def test_without_any_block_the_plan_is_exactly_the_fixed_window(wake, bed):
    """The fallback behind an unreadable schedule, and what the hold rule compares with."""
    plan = _plan(_days(*[""] * 7), wake, bed)
    for minute in range(0, 7 * 1440, 5):
        at = _at(21, "00:00") + timedelta(minutes=minute)
        assert plan.in_sleep(at) == _in_sleep_window(at, {"wake_time": wake, "sleep_time": bed}), at


def test_clock_changes_keep_the_wall_clock():
    plan = _plan(_days(*["06:30-21:30"] * 7))
    for day in (date(2027, 3, 13), date(2026, 10, 31)):
        night = plan.night(datetime(day.year, day.month, day.day, 12, tzinfo=TZ))
        assert (night[0].hour, night[0].minute, night[1].hour, night[1].minute) == (21, 30, 6, 30)


def test_token_round_trip_and_rejects():
    plan = _plan(FAMILY)
    assert aw.plan_from_token(plan.token()) == plan
    assert [aw.plan_from_token(x) for x in ("22:30", None, "week:a-b", "week:1")] == [None] * 4
    assert aw.days_from_stored([list(map(list, d)) for d in FAMILY]) == FAMILY
    assert aw.days_from_stored(None) is None and aw.days_from_stored([[]]) is None


# ---- readers ----


def _config(**over):
    return {"wake_time": "06:30", "sleep_time": "22:30", aw.AWAKE_WEEK_KEY: FAMILY, **over}


def test_engine_asks_that_dates_night(monkeypatch):
    now = _at(26, "06:45")  # Saturday: the family sleeps until 7:15
    monkeypatch.setattr(st.dt_util, "as_local", lambda at: at.astimezone(TZ))
    monkeypatch.setattr(st.dt_util, "now", lambda *_: now)
    config = _config()
    assert _in_sleep_window(now, config) and not _in_sleep_window(_at(25, "06:45"), config)
    assert st.schedule_time(config, "wake_time") == "07:15:00" and st.schedule_time(config, "sleep_time") == "21:45:00"
    assert st.time_for_next_event("wake_time", config, {"wake_time": "05:00"}, now) == "07:15:00"
    assert pre_cool_waking_date(now, config) == date(2026, 12, 26)
    assert pre_cool_waking_date(_at(26, "07:15"), config) == date(2026, 12, 27)


def test_models_and_chart_line_use_the_same_nights():
    bed, wake = st.sleep_window_times(_config())
    for minute in range(0, 7 * 1440, 15):
        at = _at(21, "00:00") + timedelta(minutes=minute)
        assert p4.in_sleep_window(at, bed, wake) == _in_sleep_window(at, _config())
    window = v4_shadow.jsonable_window([bed, wake])
    assert v4_shadow.sleep_predicate(window)(_at(26, "07:00"))
    edges = _sleep_boundaries(_at(25, "12:00").timestamp(), _at(26, "12:00").timestamp(), TZ, bed, wake)
    assert edges == [_at(25, "21:45").timestamp(), _at(26, "07:15").timestamp()]
    assert st.sleep_window_times({"wake_time": "06:30", "sleep_time": "22:30"}) == ("22:30", "06:30")


def test_night_views_use_that_nights_times():
    plan = _plan(FAMILY)
    fixed = (datetime(2026, 1, 1, 22, 30).time(), datetime(2026, 1, 1, 6, 30).time())
    assert v4_shadow.night_window(_at(25, "19:00"), *fixed, plan) == (_at(25, "21:45"), _at(26, "07:15"))
    assert v4_shadow.night_window(_at(25, "19:00"), *fixed, aw.SleepPlan(())) is None
    spans = night_replay._night_spans(date(2026, 12, 25), date(2026, 12, 26), TZ, (22, 30), (6, 30), plan)
    assert spans == [(_at(25, "21:45"), _at(26, "07:15")), (_at(26, "21:45"), _at(27, "07:15"))]
    assert night_replay._night_spans(date(2026, 12, 25), date(2026, 12, 25), TZ, (22, 30), (6, 30), None) == [
        (_at(25, "22:30"), _at(26, "06:30"))
    ]


def test_watchdog_judges_that_dates_night():
    cfg = PromiseConfig.from_config(_config())
    assert cfg.in_sleep(_at(26, "07:00")) and not cfg.in_sleep(_at(25, "07:00"))
    assert cfg.in_transition(_at(26, "07:15")) and not cfg.in_transition(_at(26, "10:00"))


def test_chart_band_opens_at_each_days_wake_up():
    config = _config(comfort_heat=70, comfort_cool=76, sleep_heat=64, sleep_cool=80)
    hours = [_at(26, "07:00"), _at(26, "07:15"), _at(26, "09:15"), _at(26, "21:45"), _at(26, "22:45"), _at(27, "03:00")]
    band = _compute_target_band_schedule(
        hours, config, "home", _at(25, "12:00"), pre_cool_trigger_h=2.5, pre_cool_target=75.0
    )
    assert [b["lower"] for b in band] == [64, 64, 70, 70, 64, 64]
    assert [b["upper"] for b in band] == [75, 80, 76, 76, 80, 75]


def test_chart_band_with_an_empty_schedule_matches_the_fixed_times():
    config = {"wake_time": "06:30", "sleep_time": "22:30", "comfort_heat": 70, "comfort_cool": 76, "sleep_heat": 64}
    hours = [_at(21, "00:00") + timedelta(minutes=30 * i) for i in range(96)]
    fixed = _compute_target_band_schedule(hours, config, "home", _at(21, "12:00"))
    empty = {**config, aw.AWAKE_WEEK_KEY: _days(*[""] * 7)}
    assert _compute_target_band_schedule(hours, empty, "home", _at(21, "12:00")) == fixed


def test_setback_depth_uses_the_coming_nights_length(monkeypatch):
    model = {"confidence": "high", "heating_rate_f_per_hour": 0.6, "observation_count_heat": 50}
    plan = SimpleNamespace(hvac_mode="heat", setback_modifier=0.0)
    short = _days(*["06:30-24:00"] * 7)
    monkeypatch.setattr(st.dt_util, "now", lambda *_: _at(21, "18:00"))
    base = {"comfort_heat": 70, "comfort_cool": 76, "setback_heat": 55}
    long_night = compute_bedtime_setback({**base, **_config()}, model, plan)
    short_night = compute_bedtime_setback({**base, **_config(**{aw.AWAKE_WEEK_KEY: short})}, model, plan)
    assert short_night >= long_night


# ---- the running zone ----


class Reader:
    """Stands in for ``WeekScheduleReader``."""

    def __init__(self, _hass, on_change):
        self.on_change, self.watched, self.answer, self.closed = on_change, [], None, False

    def watch(self, ids):
        self.watched = list(ids)

    async def async_load(self):
        self.on_change(self.watched[0])

    def week(self, _entity):
        return None if self.answer is None else SimpleNamespace(days=self.answer)

    def unload(self):
        self.closed = True

    def says(self, days):
        self.answer = days
        self.on_change(ENTITY)


class Zone:
    """A coordinator's face, a clock and the one armed timer."""

    def __init__(self, monkeypatch, start: datetime, week=None, state=None, **config):
        self.now, self.rang, self.due, self.daily = start, [], None, None
        self.config = {"wake_time": "06:30", "sleep_time": "22:30", **config}
        self.hass = SimpleNamespace(is_running=True)
        self._pending_schedule_times: dict[str, str] = {}
        self.replanned: list[str] = []
        self._async_bedtime = AsyncMock(side_effect=lambda at: self.rang.append(f"bed {at:%a %H:%M}"))
        self._async_morning_wakeup = AsyncMock(side_effect=lambda at: self.rang.append(f"wake {at:%a %H:%M}"))
        self._async_save_state = MagicMock()
        self._spawn = MagicMock()
        self.async_update_listeners = MagicMock()
        self._zone_scoped = lambda fn: fn
        monkeypatch.setattr(live.dt_util, "now", lambda *_: self.now)
        monkeypatch.setattr(live, "async_track_point_in_time", self._track)
        self.reader = Reader(None, None)
        self.reader.answer = week

        def make(_hass, on_change):
            self.reader.on_change = on_change
            return self.reader

        self.awake = live.AwakeScheduleLive(self, make)
        self.awake.restore(state)
        asyncio.run(self.awake.async_setup())

    def _track(self, _hass, fn, when):
        self.due = (when, fn)

        def cancel():
            self.due = None

        return cancel

    def arm_daily_schedule_timers(self, on):
        self.daily = on

    def replan_for_schedule_change(self, how):
        self.replanned.append(how)

    def run_until(self, end: datetime) -> list[str]:
        self.rang.clear()
        while self.due is not None and self.due[0] <= end:
            self.now, fn = self.due
            asyncio.run(fn(self.now))
        self.now = end
        return list(self.rang)


def test_no_schedule_changes_nothing(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "12:00"))
    assert zone.config == {"wake_time": "06:30", "sleep_time": "22:30"}
    assert zone.daily is True and zone.due is None and zone.awake.to_state() is None
    assert not zone.awake.managing and not zone.awake.sets_the_times
    zone.awake.tick(zone.now)
    zone.awake.unload()


def test_the_week_rings_at_each_days_times(monkeypatch):
    zone = Zone(monkeypatch, _at(24, "12:00"), FAMILY, awake_schedule_entity=ENTITY)
    assert zone.daily is False and zone.awake.sets_the_times
    assert zone.run_until(_at(27, "12:00")) == [
        "bed Thu 21:30",
        "wake Fri 06:30",
        "bed Fri 21:45",
        "wake Sat 07:15",
        "bed Sat 21:45",
        "wake Sun 07:15",
    ]
    zone.awake.unload()
    assert zone.due is None and zone.reader.closed


def test_a_later_bedtime_drawn_after_bedtime_waits_and_does_not_repeat_it(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "12:00"), FAMILY, awake_schedule_entity=ENTITY)
    assert zone.run_until(_at(21, "22:00")) == ["bed Mon 21:30"]
    zone.reader.says(_days(*["06:30-23:00"] * 7))
    assert _in_sleep_window(zone.now, zone.config)  # still tonight's sleep
    assert zone.run_until(_at(22, "23:30")) == ["wake Tue 06:30", "bed Tue 23:00"]


def test_an_earlier_bedtime_drawn_after_it_passed_waits_for_tonight(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "21:00"), FAMILY, awake_schedule_entity=ENTITY)
    zone.reader.says(_days(*["06:30-20:30"] * 7))
    assert not _in_sleep_window(zone.now, zone.config)
    assert zone.run_until(_at(22, "21:00")) == ["bed Mon 21:30", "wake Tue 06:30", "bed Tue 20:30"]


def test_a_later_wake_up_drawn_after_waking_does_not_put_the_house_back_to_sleep(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "06:45"), FAMILY, awake_schedule_entity=ENTITY)
    zone.reader.says(_days(*["08:00-21:30"] * 7))
    assert not _in_sleep_window(zone.now, zone.config)
    assert zone.run_until(_at(22, "12:00")) == ["bed Mon 21:30", "wake Tue 08:00"]


def test_an_edit_for_another_day_applies_at_once(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "12:00"), FAMILY, awake_schedule_entity=ENTITY)
    zone.reader.says(_days(*["06:30-20:00"] * 7))
    assert zone.config[aw.AWAKE_WEEK_KEY][0] == ((_h("06:30"), _h("20:00")),)
    assert zone.run_until(_at(21, "23:00")) == ["bed Mon 20:00"]


def test_restart_during_a_waiting_change_does_not_repeat_bedtime(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "12:00"), FAMILY, awake_schedule_entity=ENTITY)
    zone.run_until(_at(21, "22:00"))
    later = _days(*["06:30-23:00"] * 7)
    zone.reader.says(later)
    state = zone.awake.to_state()
    back = Zone(monkeypatch, _at(21, "22:10"), later, state, awake_schedule_entity=ENTITY)
    assert back.run_until(_at(22, "12:00")) == ["wake Tue 06:30"]
    overnight = Zone(monkeypatch, _at(22, "09:00"), later, state, awake_schedule_entity=ENTITY)
    assert overnight.config[aw.AWAKE_WEEK_KEY] == later


def test_restart_before_the_schedule_loads_keeps_the_known_week(monkeypatch):
    zone = Zone(monkeypatch, _at(25, "12:00"), FAMILY, awake_schedule_entity=ENTITY)
    back = Zone(monkeypatch, _at(26, "07:00"), None, zone.awake.to_state(), awake_schedule_entity=ENTITY)
    back.awake.tick(back.now)
    assert _in_sleep_window(back.now, back.config)  # Saturday: not up at the normal 6:30
    back.reader.says(FAMILY)
    assert back.run_until(_at(26, "08:00")) == ["wake Sat 07:15"]


def test_unreadable_schedule_falls_back_after_the_grace_and_comes_back(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "12:00"), FAMILY, awake_schedule_entity=ENTITY)
    zone.reader.says(None)
    zone.awake.tick(zone.now)
    assert zone.config[aw.AWAKE_WEEK_KEY] == FAMILY
    zone.now += timedelta(minutes=6)
    zone.hass.is_running = False
    zone.awake.tick(zone.now)
    assert aw.AWAKE_WEEK_KEY in zone.config  # Home Assistant is still starting
    zone.hass.is_running = True
    zone.awake.tick(zone.now)
    assert aw.AWAKE_WEEK_KEY not in zone.config and zone.daily is True and not zone.awake.sets_the_times
    zone.reader.says(FAMILY)
    assert zone.config[aw.AWAKE_WEEK_KEY] == FAMILY and zone.daily is False


def test_choosing_and_clearing_the_schedule_applies_live(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "22:00"))
    zone.awake.apply_setting({"awake_schedule_entity": ENTITY})
    zone.awake.apply_setting({"awake_schedule_entity": ENTITY})
    zone.reader.says(FAMILY)  # by it the house slept from 21:30; the fixed bedtime of 22:30 still has to happen
    assert zone.awake.managing and aw.AWAKE_WEEK_KEY not in zone.config and zone.awake.sets_the_times
    assert zone.run_until(_at(22, "12:00")) == ["bed Mon 22:30", "wake Tue 06:30"]
    assert zone.config[aw.AWAKE_WEEK_KEY] == FAMILY
    zone.awake.apply_setting({})
    assert zone.daily is True and aw.AWAKE_WEEK_KEY not in zone.config and "awake_schedule_entity" not in zone.config
    assert zone.reader.watched == []


def test_schedule_cleared_while_home_assistant_was_down(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "12:00"), FAMILY, awake_schedule_entity=ENTITY)
    back = Zone(monkeypatch, _at(21, "13:00"), None, zone.awake.to_state())
    assert aw.AWAKE_WEEK_KEY not in back.config and back.daily is True


def test_normal_times_behind_the_schedule_can_change(monkeypatch):
    week = _days("06:30-21:30", *[""] * 6)
    zone = Zone(monkeypatch, _at(21, "12:00"), week, awake_schedule_entity=ENTITY)
    assert zone.awake.set_normal_time("wake_time", "08:00:00")
    assert not zone.awake.set_normal_time("wake_time", "08:00:00")
    assert zone.run_until(_at(22, "12:00")) == ["bed Mon 21:30", "wake Tue 08:00"]
    zone.now = _at(22, "22:00")
    assert zone.awake.set_normal_time("sleep_time", "21:00:00")
    assert zone.awake.saved_normal_times() == {"wake_time": "08:00:00", "sleep_time": "21:00:00"}
    assert zone.run_until(_at(23, "21:30")) == ["bed Tue 22:30", "wake Wed 08:00", "bed Wed 21:00"]
    assert zone.awake.saved_normal_times() == {}


def test_around_the_clock_rings_nothing(monkeypatch):
    zone = Zone(monkeypatch, _at(21, "12:00"), _days(*["00:00-24:00"] * 7), awake_schedule_entity=ENTITY)
    assert zone.due is None and zone.daily is False


@pytest.mark.parametrize("raw", [None, "x", {"week": None}, {"week": [[]] * 7, "wake": "x", "bed": "22:30"}])
def test_bad_stored_state_is_ignored(monkeypatch, raw):
    assert not Zone(monkeypatch, _at(21, "12:00"), None, raw).awake.managing


def test_without_a_schedule_the_next_event_is_the_fixed_clock_time():
    config = {"wake_time": "06:30:00", "sleep_time": "22:30:00"}
    now = _at(21, "12:00")
    assert st.sleep_plan(config) is None
    assert st.next_schedule_event(config, "wake_time", now) == _at(22, "06:30")
    assert st.next_schedule_event(config, "sleep_time", now) == _at(21, "22:30")
    assert st.sleep_window_times(config) == ("22:30:00", "06:30:00")
    assert st.next_schedule_event({}, "wake_time", now) is None


def test_a_comfort_period_shows_on_the_chart_inside_that_days_own_hours():
    """Issue #2004 with #2008: Saturday's period from 7:15 shows once the house is awake, not on the sleep band."""
    from custom_components.climate_advisor.comfort_periods import LIVE_KEY, ComfortPeriod, LivePeriods

    now = _at(25, "12:00")
    config = _config(comfort_heat=70, comfort_cool=76, sleep_heat=64, sleep_cool=80)
    period = ComfortPeriod("p", "", "switch.party", 73.0, 78.0)
    plan = st.sleep_plan(config)
    live_ = LivePeriods((period,), lambda: now, lambda t: not plan.in_sleep(t), on={"switch.party": True})
    hours = [_at(25, "14:00"), _at(25, "23:30"), _at(26, "14:00")]
    band = _compute_target_band_schedule(hours, {**config, LIVE_KEY: live_}, "home", now)
    assert [(b["lower"], b["upper"]) for b in band] == [(73, 78), (64, 80), (70, 76)]


@pytest.mark.parametrize(
    ("config", "says"),
    [
        ({"awake_schedule_entity": ENTITY}, "stays that way for 5 minutes, your own Wake-up Time and Bedtime are used"),
        (
            {"comfort_periods": [{"id": "m", "name": "Morning", "entity": ENTITY, "heat": 71, "cool": 77}]},
            "your normal comfort temperatures apply",
        ),
    ],
)
def test_an_unreadable_schedule_is_reported_with_what_applies_instead(config, says):
    from custom_components.climate_advisor import entity_health as eh

    gone = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: None))
    (issue,) = [i for i in eh.run_entity_health_sweep(gone, config) if i.entity_id == ENTITY]
    assert says in eh.entity_health_consequence(issue)
    ok = SimpleNamespace(states=SimpleNamespace(get=lambda _entity: SimpleNamespace(state="on", attributes={})))
    assert [i for i in eh.run_entity_health_sweep(ok, config) if i.entity_id == ENTITY] == []
