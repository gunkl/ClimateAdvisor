"""Issue #1984 (part B): what happens DURING a high-cost period, per schedule: Normal or Lower.

Occupant view: comfort 68-75 °F on a heating day, a 14:00-19:00 high-cost period whose schedule says "During the
period: Lower", "Lower by 4 °F". From 14:00 heating is set to 64 °F, never below the lowest safe temperature (when none
is set, the Vacation heating temperature; never the Away one), and at 19:00 it goes back to 68 °F on time. Status, the
plan, Next Automation, the chart and the assistant say so. Normal (the default, every schedule saved before) changes
nothing. Away / Vacation are unchanged (their band is already widened for the period). Off: test_tou_peak_1984c.py.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import assistant_helper as ah  # noqa: E402
from custom_components.climate_advisor import i18n  # noqa: E402
from custom_components.climate_advisor.automation import (  # noqa: E402
    BAND_CONTEXT_TOU_PEAK_LOWER,
    ComfortBand,
    apply_tou_peak,
    band_resolver_for,
    resolve_active_band,
    select_comfort_band,
)
from custom_components.climate_advisor.dashboard_api import build_settings_extra  # noqa: E402
from custom_components.climate_advisor.engine_inputs import (  # noqa: E402
    DURING_LOWER,
    DURING_NORMAL,
    TOU_PEAK_NONE,
    TouPeak,
)
from custom_components.climate_advisor.invariant_watchdog import PromiseConfig, check_p7_comfort_kept  # noqa: E402
from custom_components.climate_advisor.operation_timeline import StepKind, build_timeline  # noqa: E402
from custom_components.climate_advisor.promise_journal import PromiseJournal, Reading  # noqa: E402
from custom_components.climate_advisor.scheduler import (  # noqa: E402
    DURING_PERIOD_VALUES,
    LOWER_BY_DEFAULT_F,
    peak_at,
    peak_edges,
    peak_windows,
    schedule_from_dict,
    schedule_to_dict,
)
from custom_components.climate_advisor.timeline_surfaces import next_automation_label  # noqa: E402
from tests.test_config_flow import FULL_CONFIG, _make_options_flow  # noqa: E402
from tests.test_tou_schedule_gates_1558_1565 import BASE, IN_WINDOW, _classification, _coord  # noqa: E402

pytestmark = pytest.mark.unit_sensitive

LOWER = {**BASE, "during_period": "lower"}  # Monday 14:00-19:00, Lower by the default 4 °F
MON = datetime(2026, 8, 31)  # a Monday (naive, as the gates fixture)


def _s(**kw):
    parsed = schedule_from_dict({**BASE, **kw})
    assert parsed is not None
    return parsed


def _peak(lower_by: float = 4.0) -> TouPeak:
    return TouPeak(during=DURING_LOWER, schedule_id="s1", lower_by_f=lower_by)


_CFG = {"comfort_heat": 68.0, "comfort_cool": 75.0, "setback_heat": 60.0, "setback_cool": 82.0}
_BAND = ComfortBand(floor=68.0, ceiling=75.0, active="floor", reason="comfort", context="comfort")


# ── Storage ──────────────────────────────────────────────────────────────────────────────────────────────────────
class TestStorage:
    def test_a_schedule_saved_before_reads_as_normal_and_is_stored_byte_identically(self):
        parsed = _s()
        assert parsed.during_period == DURING_NORMAL and parsed.lower_by_f == LOWER_BY_DEFAULT_F
        assert schedule_to_dict(parsed) == BASE

    def test_lower_and_its_amount_round_trip(self):
        assert schedule_to_dict(_s(during_period="lower", lower_by_f=3.0)) == {
            **BASE,
            "during_period": "lower",
            "lower_by_f": 3.0,
        }
        assert schedule_to_dict(_s(during_period="lower")) == LOWER  # the default amount is not stored

    def test_unknown_choice_reads_normal_and_the_amount_is_clamped(self):
        assert _s(during_period="later_choice").during_period == DURING_NORMAL  # a later build's choice
        assert _s(during_period="lower", lower_by_f=50).lower_by_f == 10.0
        assert _s(during_period="lower", lower_by_f=0.1).lower_by_f == 1.0
        assert _s(during_period="lower", lower_by_f="junk").lower_by_f == LOWER_BY_DEFAULT_F
        assert DURING_PERIOD_VALUES == ("normal", "lower", "off")  # Off: part C


# ── The period in force (scheduler) ──────────────────────────────────────────────────────────────────────────────
class TestPeakAt:
    def test_inside_the_period_a_lower_schedule_is_in_force_with_its_edges(self):
        peak = peak_at([_s(during_period="lower", lower_by_f=3.0)], MON.replace(hour=15))
        assert peak.during == DURING_LOWER and peak.lower_by_f == 3.0 and peak.schedule_id == "s1"
        assert (peak.start, peak.end) == (MON.replace(hour=14), MON.replace(hour=19))

    def test_outside_the_period_or_a_normal_schedule_changes_nothing(self):
        assert peak_at([_s(during_period="lower")], MON.replace(hour=19)) == TOU_PEAK_NONE  # the end is exclusive
        assert peak_at([_s(during_period="lower")], MON.replace(hour=13, minute=59)) == TOU_PEAK_NONE
        assert peak_at([_s()], MON.replace(hour=15)) == TOU_PEAK_NONE

    def test_a_period_across_midnight_belongs_to_the_day_it_starts(self):
        s = _s(during_period="lower", start="22:00", end="02:00")
        peak = peak_at([s], MON.replace(day=1, month=9, hour=1))  # Tuesday 01:00, Monday's period
        assert peak.adjusts and peak.start == MON.replace(hour=22) and peak.end == datetime(2026, 9, 1, 2)
        assert not peak_at([s], datetime(2026, 9, 2, 1)).adjusts  # Wednesday 01:00: Tuesday has no period

    def test_the_first_schedule_wins_as_for_the_bank(self):
        normal_first = [_s(), _s(id="s2", during_period="lower")]
        assert peak_at(normal_first, MON.replace(hour=15)) == TOU_PEAK_NONE

    def test_edges_and_windows(self):
        now = MON.replace(hour=10)
        edges = peak_edges([_s(during_period="lower")], now, timedelta(hours=24))
        assert edges == (MON.replace(hour=14), MON.replace(hour=19))
        assert peak_edges([_s()], now, timedelta(hours=24)) == ()  # no Lower schedule: no timer at all
        (window,) = peak_windows([_s(during_period="lower")], now, timedelta(hours=24))
        assert (window.start, window.end) == (MON.replace(hour=14), MON.replace(hour=19))
        under_way = peak_windows([_s(during_period="lower")], MON.replace(hour=15), timedelta(hours=1))
        assert [p.start for p in under_way] == [MON.replace(hour=14)]


# ── The band (automation.apply_tou_peak, inside select_comfort_band) ─────────────────────────────────────────────
class TestApplyTouPeak:
    def test_heat_day_lowers_heating_only(self):
        band = apply_tou_peak(_BAND, _peak(), day_mode="heat", occupancy_mode="home", config=_CFG)
        assert (band.floor, band.ceiling) == (64.0, 75.0)
        assert band.context == BAND_CONTEXT_TOU_PEAK_LOWER and band.active == "floor"

    def test_cool_day_raises_cooling_only(self):
        band = apply_tou_peak(_BAND, _peak(), day_mode="cool", occupancy_mode="guest", config=_CFG)
        assert (band.floor, band.ceiling) == (68.0, 79.0) and band.active == "ceiling"

    def test_never_past_the_lowest_safe_temperature(self):
        band = apply_tou_peak(
            _BAND, _peak(10.0), day_mode="heat", occupancy_mode="home", config={**_CFG, "safety_heat": 62.0}
        )
        assert band.floor == 62.0
        band = apply_tou_peak(
            _BAND, _peak(10.0), day_mode="cool", occupancy_mode="home", config={**_CFG, "safety_cool": 78.0}
        )
        assert band.ceiling == 78.0

    def test_with_no_safety_minimum_the_vacation_temperature_bounds_it_never_the_away_one(self):
        # Away heating 60 °F; Vacation heating 59 °F (set): the floor may go to 59, not stop at 60.
        cfg = {**_CFG, "vacation_heat": 59.0}
        band = apply_tou_peak(_BAND, _peak(10.0), day_mode="heat", occupancy_mode="home", config=cfg)
        assert band.floor == 59.0

    def test_a_band_already_at_the_limit_is_never_raised(self):
        low = ComfortBand(floor=58.0, ceiling=75.0, active="floor", reason="x", context="comfort")
        assert (
            apply_tou_peak(low, _peak(), day_mode="heat", occupancy_mode="home", config={**_CFG, "safety_heat": 62.0})
            is low
        )

    @pytest.mark.parametrize("occ", ["away", "vacation"])
    def test_away_and_vacation_are_unchanged(self, occ):
        assert apply_tou_peak(_BAND, _peak(), day_mode="heat", occupancy_mode=occ, config=_CFG) is _BAND

    def test_normal_and_a_day_with_no_direction_are_unchanged(self):
        normal = TouPeak(during=DURING_NORMAL, lower_by_f=4.0)
        assert apply_tou_peak(_BAND, normal, day_mode="heat", occupancy_mode="home", config=_CFG) is _BAND
        assert apply_tou_peak(_BAND, _peak(), day_mode="off", occupancy_mode="home", config=_CFG) is _BAND

    def test_reason_renders_in_the_zone_unit(self):
        band = apply_tou_peak(
            _BAND, _peak(), day_mode="heat", occupancy_mode="home", config={**_CFG, "temp_unit": "celsius"}
        )
        i18n.load_catalogs()
        assert "heating lowered by 2.2" in str(band.reason)

    def test_select_comfort_band_applies_it_before_the_safety_clamp(self):
        c = _classification("heat")
        cfg = {**_CFG, "safety_heat": 66.0}
        band = select_comfort_band(
            c, cfg, occupancy_mode="home", in_sleep_window=False, aggressive_savings=False, tou_peak=_peak()
        )
        assert band.floor == 66.0 and band.context == BAND_CONTEXT_TOU_PEAK_LOWER
        assert (
            select_comfort_band(c, cfg, occupancy_mode="home", in_sleep_window=False, aggressive_savings=False).floor
            == 68.0
        )

    def test_resolve_active_band_applies_it_only_inside_the_period(self):
        c = _classification("heat")
        peak = peak_at([_s(during_period="lower")], MON.replace(hour=15))
        inside = resolve_active_band(c, _CFG, occupancy_mode="home", now=MON.replace(hour=15), tou_peak=peak)
        after = resolve_active_band(c, _CFG, occupancy_mode="home", now=MON.replace(hour=19), tou_peak=peak)
        assert (inside.floor, after.floor) == (64.0, 68.0)


# ── Coordinator: the period reader, the on-time checks, the promise reading ──────────────────────────────────────
def _resolve(c, now):
    with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=now):
        c._resolve_tou_schedule_state()


def _lower_coord(**kw):
    c = _coord("heat", {**LOWER, **kw})
    c._tou_peak_timer_cancel = None
    c._tou_peak_timer_key = None
    c._suppress_during_startup_coalescing = MagicMock(return_value=False)
    return c


class TestCoordinator:
    def test_the_period_reader_sees_only_schedules_that_apply(self):
        c = _lower_coord()
        with patch("custom_components.climate_advisor.coordinator._call_later", return_value=MagicMock()):
            _resolve(c, IN_WINDOW)
        assert c._tou_peak_now(IN_WINDOW).during == DURING_LOWER
        c2 = _lower_coord(applies_to="cool")  # a heating day: the schedule does not apply
        with patch("custom_components.climate_advisor.coordinator._call_later", return_value=MagicMock()):
            _resolve(c2, IN_WINDOW)
        assert c2._tou_peak_now(IN_WINDOW) == TOU_PEAK_NONE

    def test_the_edge_timer_is_armed_for_the_period_end(self):
        c = _lower_coord()
        calls = []

        def _later(_self, delay, _fn):
            calls.append(delay)
            return MagicMock()

        with patch("custom_components.climate_advisor.coordinator._call_later", side_effect=_later):
            _resolve(c, IN_WINDOW)
            _resolve(c, IN_WINDOW)  # the same edge: not re-armed
        assert calls == [4 * 3600.0] and c._tou_peak_timer_key == MON.replace(hour=19)

    def test_no_timer_for_a_normal_schedule(self):
        c = _coord("heat", BASE)
        c._tou_peak_timer_cancel = None
        with patch("custom_components.climate_advisor.coordinator._call_later") as later:
            _resolve(c, IN_WINDOW)
        later.assert_not_called()

    def test_the_check_rewrites_once_when_the_period_band_changes(self):
        c = _lower_coord()
        c._reapply_classification_after_tou_change = AsyncMock()
        lowered = ComfortBand(64.0, 75.0, "floor", "x", context=BAND_CONTEXT_TOU_PEAK_LOWER)
        normal = ComfortBand(68.0, 75.0, "floor", "x", context="comfort")
        c._tou_peak_band_pair = MagicMock(return_value=(lowered, normal))
        with patch("custom_components.climate_advisor.coordinator._call_later", return_value=MagicMock()):
            _resolve(c, IN_WINDOW)
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=IN_WINDOW):
            assert asyncio.run(c._async_tou_peak_check(source="test")) is True
            assert asyncio.run(c._async_tou_peak_check(source="test")) is False  # a deferred write is not retried
        assert c._reapply_classification_after_tou_change.await_count == 1
        c._tou_peak_band_pair = MagicMock(return_value=(normal, normal))  # in step: nothing to do
        assert asyncio.run(c._async_tou_peak_check(source="test")) is False

    def test_the_period_end_restores_the_normal_band(self):
        c = _lower_coord()
        c._reapply_classification_after_tou_change = AsyncMock()
        lowered = ComfortBand(64.0, 75.0, "floor", "x", context=BAND_CONTEXT_TOU_PEAK_LOWER)
        normal = ComfortBand(68.0, 75.0, "floor", "x", context="comfort")
        c._tou_peak_band_pair = MagicMock(return_value=(normal, lowered))  # the end passed, the thermostat still low
        assert asyncio.run(c._async_tou_peak_check(source="5-minute check")) is True

    def test_the_backstop_is_a_no_op_without_a_lower_schedule(self):
        c = _coord("heat", BASE)
        c._tou_kept_schedules = (_s(),)
        c._async_tou_peak_check = AsyncMock()
        asyncio.run(c._async_tou_peak_backstop())
        c._async_tou_peak_check.assert_not_awaited()

    def test_status_and_promise_read_the_lowered_edge(self):
        c = _lower_coord()
        c.automation_engine.stop_early_active = MagicMock(return_value=False)
        with patch("custom_components.climate_advisor.coordinator._call_later", return_value=MagicMock()):
            _resolve(c, IN_WINDOW)
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=IN_WINDOW):
            assert c._tou_peak_lowered_edge("heat") == 64.0
            assert c._promise_tou_peak_adjusted() is True
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=MON.replace(hour=20)):
            assert c._tou_peak_lowered_edge("heat") is None
            assert c._promise_tou_peak_adjusted() is False


def test_status_line_wording():
    i18n.load_catalogs()
    msg = i18n.Msg("status.auto.tou_high_cost_lower", ends="", mode="heat", temp=i18n.Temp(64.0, "fahrenheit"))
    assert i18n.render(msg, "en") == "TOU high-cost period active — heating lowered to 64°F"
    msg = i18n.Msg("status.auto.tou_high_cost_lower", ends="", mode="cool", temp=i18n.Temp(79.0, "celsius"))
    assert "cooling raised to 26" in i18n.render(msg, "en")


# ── The plan: start and end steps, Next Automation labels ────────────────────────────────────────────────────────
def test_the_plan_names_the_start_and_the_end():
    from tests.timeline_fixtures import CONFIG, TZ, classification, make_snapshot  # noqa: PLC0415

    now = datetime(2026, 11, 4, 12, 0, tzinfo=TZ)
    start, end = now + timedelta(hours=3), now + timedelta(hours=6)
    peak = TouPeak(during=DURING_LOWER, schedule_id="s", start=start, end=end, lower_by_f=4.0)
    c = classification("cold")
    snap = make_snapshot(
        "cold",
        now=now,
        band_at=band_resolver_for(c, dict(CONFIG), peak_at=lambda at: peak if peak.covers(at) else TOU_PEAK_NONE),
        tou_peaks=((start, end),),
    )
    steps = [s for s in build_timeline(snap).steps if s.kind == StepKind.SETPOINT_CHANGE and "tou_peak" in s.reason]
    assert [s.reason for s in steps] == ["setpoint_change.tou_peak_heat_start", "setpoint_change.tou_peak_heat_end"]
    assert [s.ts for s in steps] == [start, end]
    assert "lowers heating to 64" in steps[0].text and "sets heating back to 68" in steps[1].text
    assert next_automation_label(steps[0], "fahrenheit") == "High-cost period starts — heating lowered to 64°F"
    for label in (next_automation_label(s, "fahrenheit") for s in steps):
        assert not any(w in label.lower() for w in ("waiting", "paused", "grace", "window"))


# ── The promise: P7 does not judge a Lower period ────────────────────────────────────────────────────────────────
def test_comfort_kept_excuses_a_lower_period():
    cfg = PromiseConfig.from_config({"comfort_heat": 68, "comfort_cool": 76})
    t0 = datetime(2026, 1, 12, 14, 0)

    def hits(adjusted):
        j = PromiseJournal()
        for m in range(5, 161, 5):  # held at 64 °F, 4 °F under the home floor
            j.record_reading(
                Reading(
                    ts=t0 + timedelta(minutes=m),
                    hvac_mode="heat",
                    hvac_action="idle",
                    indoor_f=64.0,
                    outdoor_f=30.0,
                    forecast_high_f=40.0,
                    setpoint_f=64.0,
                    occupancy="home",
                    tou_peak_adjusted=adjusted,
                )
            )
        return check_p7_comfort_kept(j.window(t0 + timedelta(minutes=160)), cfg)

    assert hits(True) == []
    assert len(hits(False)) == 1 and len(hits(None)) == 1


# ── The schedule editor (REAL handler), the Settings tab, the assistant ──────────────────────────────────────────
def _fields(**kw) -> dict:
    return {"name": "Evening peak", "days": ["mon"], "start": "17:00:00", "end": "20:00:00", **kw}


def _drive(flow, pick, *inputs):
    async def _run():
        await flow.async_step_scheduler({"manage": pick})
        for user_input in inputs:
            await flow.async_step_scheduler_edit(user_input)

    asyncio.run(_run())


class TestEditor:
    def test_lower_and_its_amount_are_saved_and_normal_stores_nothing(self):
        flow, captured = _make_options_flow({**FULL_CONFIG, "schedules": []})
        _drive(flow, "add_new", _fields(during_period="lower", on_arrival="stay", lower_by_f=5))
        (saved,) = captured["data"]["schedules"]
        assert saved["during_period"] == "lower" and saved["lower_by_f"] == 5.0
        flow, captured = _make_options_flow({**FULL_CONFIG, "schedules": []})
        _drive(flow, "add_new", _fields(during_period="normal", lower_by_f=4))
        (saved,) = captured["data"]["schedules"]
        assert "during_period" not in saved and "lower_by_f" not in saved

    @pytest.mark.tz_sensitive
    def test_celsius_shows_the_difference_in_the_zone_unit_and_never_drifts(self):
        stored = {"id": "s", **_fields(), "cost_tag": "high", "during_period": "lower", "lower_by_f": 3.0}
        cfg = {**FULL_CONFIG, "schedules": [stored], "temp_unit": "celsius", "comfort_heat": 69.8, "comfort_cool": 75.2}
        flow, captured = _make_options_flow(cfg)
        form = asyncio.run(flow.async_step_scheduler({"manage": "s"}))
        key = next(k for k in form["data_schema"].schema if str(k) == "lower_by_f")
        shown = key.default() if callable(key.default) else key.default
        assert shown == pytest.approx(1.7)
        flow, captured = _make_options_flow(cfg)
        _drive(flow, "s", _fields(during_period="lower", on_arrival="stay", lower_by_f=shown))
        assert captured["data"]["schedules"][0]["lower_by_f"] == 3.0  # left as shown: the stored °F exactly
        flow, captured = _make_options_flow(cfg)
        _drive(flow, "s", _fields(during_period="lower", on_arrival="stay", lower_by_f=2.5))
        assert captured["data"]["schedules"][0]["lower_by_f"] == pytest.approx(4.5)


_CONFIG_C = {
    "temp_unit": "celsius",
    "comfort_heat": 69.8,
    "comfort_cool": 75.2,
    "schedules": [
        {"id": "s", "name": "Peak", "days": ["mon"], "start": "17:00", "end": "20:00", "cost_tag": "high"},
        {
            "id": "t",
            "name": "Morning",
            "days": ["mon"],
            "start": "07:00",
            "end": "09:00",
            "cost_tag": "high",
            "during_period": "lower",
        },
    ],
}


def test_settings_tab_rows_show_the_choice_and_the_amount_in_the_zone_unit():
    rows = build_settings_extra(_CONFIG_C)["schedules"]
    assert rows[0].get("during_period") is None and "lower_by" not in rows[0]
    assert rows[1]["during_period"] == "lower" and rows[1]["lower_by"] == pytest.approx(2.2)
    assert rows[1]["unit"] == "°C" and "lower_by_f" not in rows[1]


def test_explain_setting_gives_each_schedule_its_choice_and_amount():
    during = ah.current_fields("during_period", _CONFIG_C)["current_value"]
    assert during == {"Peak": "normal", "Morning": "lower"}
    lower_by = ah.current_fields("lower_by_f", _CONFIG_C)
    assert lower_by["current_value"]["Morning"] == pytest.approx(2.2) and lower_by["current_unit"] == "celsius"


# ── The chart: the Target band dips for the period's hours ───────────────────────────────────────────────────────
def test_the_chart_band_follows_the_period():
    from datetime import UTC  # noqa: PLC0415
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.climate_advisor.coordinator import _compute_target_band_schedule  # noqa: PLC0415

    day = datetime(2025, 6, 15, tzinfo=UTC)
    cfg = {**_CFG, "sleep_heat": 66.0, "sleep_cool": 78.0, "wake_time": "07:00", "sleep_time": "22:00"}
    peak = TouPeak(
        during=DURING_LOWER, schedule_id="s", start=day.replace(hour=14), end=day.replace(hour=17), lower_by_f=4.0
    )
    hours = [day.replace(hour=h) for h in (13, 14, 16, 17)]
    rows = _compute_target_band_schedule(
        hours, cfg, "home", day.replace(hour=8), classification=SimpleNamespace(hvac_mode="heat"), tou_peaks=(peak,)
    )
    assert [r["lower"] for r in rows] == [68.0, 64.0, 64.0, 68.0]
    away = _compute_target_band_schedule(
        hours[1:2],
        cfg,
        "away",
        day.replace(hour=8),
        classification=SimpleNamespace(hvac_mode="heat"),
        tou_peaks=(peak,),
    )
    assert away[0]["lower"] == 60.0  # Away: unchanged (the Away band)
