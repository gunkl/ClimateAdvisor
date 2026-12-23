"""Issue #1984 (part C): a high-cost period whose schedule says "During the period: Off".

Occupant view: comfort 68-75 °F, a 14:00-19:00 high-cost period set to Off, lowest safe temperature 61 °F. On a heating
day, from 14:00 the thermostat is set to heat at 61 °F: heating stays off while the house coasts down, and if it gets
to 61 °F the thermostat itself heats (even with Wi-Fi or Home Assistant down). At 19:00 it goes back to 68 °F on time.
On a cooling day the cooling edge is held at the highest safe temperature instead. With no safe temperatures set, the
Vacation temperatures are used (never the Away ones). Off never makes the house warmer (or cooler in summer) than it
would be anyway: while away it only changes anything when the safe temperature is further out than the Away edge.
The Activity log records once per period when the room reaches the safe temperature; no notification.
"""

from __future__ import annotations

import asyncio
import itertools
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import i18n  # noqa: E402
from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS  # noqa: E402
from custom_components.climate_advisor.automation import (  # noqa: E402
    BAND_CONTEXT_SAFETY_HOLD,
    BAND_CONTEXT_TOU_PEAK_OFF,
    BAND_CONTEXTS,
    AutomationEngine,
    ComfortBand,
    CurrentHold,
    apply_tou_peak,
    band_resolver_for,
    hold_band_label_msg,
    resolve_active_band,
    safety_hold_sentence_msg,
    select_comfort_band,
    tou_peak_off_hold,
)
from custom_components.climate_advisor.engine_inputs import (  # noqa: E402
    DURING_LOWER,
    DURING_NORMAL,
    DURING_OFF,
    TOU_AV_INACTIVE,
    TOU_PEAK_NONE,
    TouAvWindow,
    TouPeak,
)
from custom_components.climate_advisor.operation_timeline import StepKind, build_timeline  # noqa: E402
from custom_components.climate_advisor.safety_hold import (  # noqa: E402
    HOLD_AWAY_OFF,
    HOLD_PEAK_OFF,
    SafetyHold,
    peak_off_hold,
)
from custom_components.climate_advisor.scheduler import (  # noqa: E402
    DURING_PERIOD_VALUES,
    peak_at,
    peak_edges,
    schedule_from_dict,
    schedule_to_dict,
)
from custom_components.climate_advisor.timeline_surfaces import next_automation_label  # noqa: E402
from tests.test_config_flow import FULL_CONFIG, _make_options_flow  # noqa: E402
from tests.test_tou_schedule_gates_1558_1565 import BASE, IN_WINDOW, _classification, _coord  # noqa: E402

pytestmark = pytest.mark.unit_sensitive

OFF = {**BASE, "during_period": "off"}  # Monday 14:00-19:00
MON = datetime(2026, 8, 31)  # a Monday (naive, as the gates fixture)
_CFG = {"comfort_heat": 68.0, "comfort_cool": 75.0, "setback_heat": 60.0, "setback_cool": 82.0}
_SAFE = {**_CFG, "safety_heat": 61.0, "safety_cool": 86.0}
_PEAK = TouPeak(during=DURING_OFF, schedule_id="s1")


def _band(c, cfg, occ="home", **kw):
    return select_comfort_band(c, cfg, occupancy_mode=occ, in_sleep_window=False, aggressive_savings=False, **kw)


# ── Storage and the pure hold ────────────────────────────────────────────────────────────────────────────────────
class TestStorage:
    def test_off_round_trips_and_is_offered(self):
        parsed = schedule_from_dict(OFF)
        assert parsed is not None and parsed.during_period == DURING_OFF
        assert schedule_to_dict(parsed) == OFF
        assert DURING_OFF in DURING_PERIOD_VALUES

    def test_an_off_schedule_arms_the_edge_timer(self):
        parsed = schedule_from_dict(OFF)
        assert peak_edges([parsed], MON.replace(hour=10), timedelta(hours=24)) == (
            MON.replace(hour=14),
            MON.replace(hour=19),
        )
        peak = peak_at([parsed], MON.replace(hour=15))
        assert peak.during == DURING_OFF and peak.adjusts and peak.end == MON.replace(hour=19)


class TestPeakOffHold:
    def test_only_the_days_own_edge_is_held(self):
        assert peak_off_hold("heat") == SafetyHold(heat=True, reasons=(HOLD_PEAK_OFF,))
        assert peak_off_hold("cool") == SafetyHold(cool=True, reasons=(HOLD_PEAK_OFF,))
        assert peak_off_hold("off") is None and peak_off_hold(None) is None

    def test_a_hold_that_would_not_move_the_edge_is_none(self):
        assert tou_peak_off_hold(68.0, 75.0, _PEAK, day_mode="heat", config=_SAFE) is not None
        assert tou_peak_off_hold(60.0, 75.0, _PEAK, day_mode="heat", config=_SAFE) is None  # already below 61
        assert tou_peak_off_hold(68.0, 75.0, TouPeak(during=DURING_LOWER), day_mode="heat", config=_SAFE) is None


# ── The band ─────────────────────────────────────────────────────────────────────────────────────────────────────
class TestBand:
    def test_heating_day_holds_the_floor_at_the_lowest_safe_temperature(self):
        band = _band(_classification("heat"), _SAFE, tou_peak=_PEAK)
        assert (band.floor, band.ceiling, band.active) == (61.0, 75.0, "floor")
        assert band.context == BAND_CONTEXT_TOU_PEAK_OFF and BAND_CONTEXT_TOU_PEAK_OFF in BAND_CONTEXTS

    def test_cooling_day_holds_the_ceiling_at_the_highest_safe_temperature(self):
        band = _band(_classification("cool"), _SAFE, occ="guest", tou_peak=_PEAK)
        assert (band.floor, band.ceiling, band.active) == (68.0, 86.0, "ceiling")

    def test_with_no_safe_temperatures_the_vacation_temperatures_never_the_away_ones(self):
        band = _band(_classification("heat"), _CFG, tou_peak=_PEAK)
        assert band.floor == 57.0  # Vacation unset: Away 60 - 3, not the Away 60
        assert _band(_classification("heat"), {**_CFG, "vacation_heat": 55.0}, tou_peak=_PEAK).floor == 55.0

    def test_normal_lower_and_a_day_with_no_direction_are_unaffected(self):
        c = _classification("heat")
        assert _band(c, _SAFE, tou_peak=TouPeak(during=DURING_NORMAL)) == _band(c, _SAFE)
        mild = _classification("off")
        assert _band(mild, _SAFE, tou_peak=_PEAK) == _band(mild, _SAFE)

    def test_away_is_unchanged_unless_the_safe_temperature_is_lower_than_the_widened_floor(self):
        c = _classification("heat")
        # Away 60 widened by 2 to 58 for the period; the lowest safe temperature 61 is warmer: nothing changes.
        widened = _band(c, _SAFE, occ="away", tou_expansion_f=2.0)
        assert _band(c, _SAFE, occ="away", tou_expansion_f=2.0, tou_peak=_PEAK) == widened
        # A lowest safe temperature of 55 is colder than 58: the floor goes to 55.
        cfg = {**_SAFE, "safety_heat": 55.0}
        band = _band(c, cfg, occ="away", tou_expansion_f=2.0, tou_peak=_PEAK)
        assert band.floor == 55.0 and band.context == BAND_CONTEXT_TOU_PEAK_OFF

    def test_merged_with_a_thermostat_set_to_off_while_away_the_hold_is_the_safety_hold(self):
        c = _classification("heat")
        away = SafetyHold(heat=True, cool=True, reasons=(HOLD_AWAY_OFF,))
        band = _band(c, _SAFE, occ="vacation", safety_hold=away, tou_peak=_PEAK)
        assert (band.floor, band.ceiling) == (61.0, 86.0) and band.context == BAND_CONTEXT_SAFETY_HOLD

    @pytest.mark.parametrize(
        ("mode", "occ", "sleep", "savings"),
        list(itertools.product(("heat", "cool"), ("home", "guest", "away", "vacation"), (False, True), (False, True))),
    )
    def test_off_never_heats_or_cools_more_than_the_band_it_replaces(self, mode, occ, sleep, savings):
        c = _classification(mode)
        for cfg in (_SAFE, _CFG, {**_CFG, "safety_heat": 70.0, "safety_cool": 72.0}):  # the last: bad settings
            kw = {"occupancy_mode": occ, "in_sleep_window": sleep, "aggressive_savings": savings}
            normal = select_comfort_band(c, cfg, **kw)
            off = select_comfort_band(c, cfg, tou_peak=_PEAK, **kw)
            assert off.floor <= normal.floor and off.ceiling >= normal.ceiling, (cfg, off, normal)

    def test_apply_tou_peak_gives_the_chart_the_same_numbers(self):
        c = _classification("heat")
        base = ComfortBand(floor=68.0, ceiling=75.0, active="floor", reason="x", context="comfort")
        chart = apply_tou_peak(base, _PEAK, day_mode="heat", occupancy_mode="home", config=_SAFE)
        band = _band(c, _SAFE, tou_peak=_PEAK)
        assert (chart.floor, chart.ceiling, chart.context) == (band.floor, band.ceiling, band.context)
        assert apply_tou_peak(base, _PEAK, day_mode="off", occupancy_mode="home", config=_SAFE) is base

    def test_resolve_active_band_applies_it_only_inside_the_period(self):
        c = _classification("heat")
        peak = peak_at([schedule_from_dict(OFF)], MON.replace(hour=15))
        inside = resolve_active_band(c, _SAFE, occupancy_mode="home", now=MON.replace(hour=15), tou_peak=peak)
        after = resolve_active_band(c, _SAFE, occupancy_mode="home", now=MON.replace(hour=19), tou_peak=peak)
        assert (inside.floor, after.floor) == (61.0, 68.0)

    def test_the_band_label_is_the_high_cost_period_band(self):
        band = _band(_classification("heat"), _SAFE, tou_peak=_PEAK)
        assert hold_band_label_msg(band, "home").key == "status.hold.band_tou_peak"


# ── The engine's hold (safety_hold_now / planned_safety_hold) ────────────────────────────────────────────────────
def _engine(mode="heat", occ="home", peak=_PEAK, cfg=_SAFE):
    ae = object.__new__(AutomationEngine)
    ae.config = dict(cfg)
    ae._current_classification = _classification(mode)
    ae._occupancy_mode = occ
    ae._active_tou_peak = lambda at=None: peak if peak.covers(at) else TOU_PEAK_NONE
    ae._active_tou_av_window = lambda: TOU_AV_INACTIVE
    ae._away_off_hold_for = MagicMock(return_value=None)
    return ae


class TestEngineHold:
    def test_the_hold_is_in_force_during_an_off_period(self):
        ae = _engine()
        assert ae._peak_off_hold() == SafetyHold(heat=True, reasons=(HOLD_PEAK_OFF,))
        assert ae.safety_hold_now() == SafetyHold(heat=True, reasons=(HOLD_PEAK_OFF,))
        assert ae.planned_safety_hold("home") == SafetyHold(heat=True, reasons=(HOLD_PEAK_OFF,))

    def test_no_hold_outside_an_off_period_or_when_nothing_moves(self):
        assert _engine(peak=TouPeak(during=DURING_LOWER, lower_by_f=4.0))._peak_off_hold() is None
        assert _engine(peak=TOU_PEAK_NONE).safety_hold_now() is None
        assert _engine(mode="off")._peak_off_hold() is None
        widened = _engine(occ="away")
        widened._active_tou_av_window = lambda: TouAvWindow(active=True, expansion_f=2.0)
        assert widened._peak_off_hold() is None  # Away 58 after the widening is already below 61

    def test_a_broken_read_is_no_hold(self):
        ae = _engine()
        ae._active_tou_peak = MagicMock(side_effect=RuntimeError("boom"))
        assert ae._peak_off_hold() is None


# ── The hold sentence (briefing, Status) ─────────────────────────────────────────────────────────────────────────
class TestSentence:
    def _hold(self, band, held):
        return CurrentHold(band=band, schedule_band=band, safety_hold=held)

    def test_heating_and_cooling_variants(self):
        i18n.load_catalogs()
        heat = _band(_classification("heat"), _SAFE, tou_peak=_PEAK)
        msg = safety_hold_sentence_msg(self._hold(heat, peak_off_hold("heat")), "fahrenheit")
        assert i18n.render(msg, "en") == (
            "Heating off for the high-cost period, down to the lowest safe temperature, 61°F"
        )
        cool = _band(_classification("cool"), _SAFE, tou_peak=_PEAK)
        msg = safety_hold_sentence_msg(self._hold(cool, peak_off_hold("cool")), "celsius", lowercase=True)
        assert (
            i18n.render(msg, "en") == "cooling off for the high-cost period, up to the highest safe temperature, 30°C"
        )

    def test_the_away_sentence_wins_when_both_hold(self):
        i18n.load_catalogs()
        held = SafetyHold(heat=True, reasons=(HOLD_AWAY_OFF, HOLD_PEAK_OFF))
        band = _band(_classification("heat"), _SAFE, occ="vacation", safety_hold=held)
        assert safety_hold_sentence_msg(self._hold(band, held), "fahrenheit").key == "status.hold.safety_heat"
        assert safety_hold_sentence_msg(self._hold(band, SafetyHold(heat=True)), "fahrenheit") is None


# ── Coordinator: the readers, the on-time checks, the floor-reached record ───────────────────────────────────────
_NOW = "custom_components.climate_advisor.coordinator.dt_util.now"


def _resolve(c, now):
    with patch(_NOW, return_value=now):
        c._resolve_tou_schedule_state()


def _off_coord(mode="heat", **kw):
    c = _coord(mode, {**OFF, **kw})
    c.config.update({"safety_heat": 61.0, "safety_cool": 86.0, "setback_heat": 60.0, "setback_cool": 82.0})
    c._tou_peak_timer_cancel = None
    c._tou_peak_timer_key = None
    c._suppress_during_startup_coalescing = MagicMock(return_value=False)
    c.automation_engine.stop_early_active = MagicMock(return_value=False)
    c.automation_engine.zone_hvac_action = MagicMock(return_value="heating")
    with patch("custom_components.climate_advisor.coordinator._call_later", return_value=MagicMock()):
        _resolve(c, IN_WINDOW)
    return c


class TestCoordinator:
    def test_status_and_promise_read_the_held_edge(self):
        c = _off_coord()
        with patch(_NOW, return_value=IN_WINDOW):
            assert c._tou_peak_off_edge("heat") == 61.0
            assert c._tou_peak_lowered_edge("heat") is None
            assert c._promise_tou_peak_adjusted() is True
        with patch(_NOW, return_value=MON.replace(hour=20)):
            assert c._tou_peak_off_edge("heat") is None and c._promise_tou_peak_adjusted() is False

    def test_the_check_rewrites_when_an_off_period_starts_and_ends(self):
        c = _off_coord()
        c._reapply_classification_after_tou_change = AsyncMock()
        held = ComfortBand(61.0, 75.0, "floor", "x", context=BAND_CONTEXT_TOU_PEAK_OFF)
        normal = ComfortBand(68.0, 75.0, "floor", "x", context="comfort")
        c._tou_peak_band_pair = MagicMock(return_value=(held, normal))
        with patch(_NOW, return_value=IN_WINDOW):
            assert asyncio.run(c._async_tou_peak_check(source="edge timer")) is True
        c._tou_peak_band_pair = MagicMock(return_value=(normal, held))
        assert asyncio.run(c._async_tou_peak_check(source="edge timer")) is True
        assert c._reapply_classification_after_tou_change.await_count == 2

    def test_the_room_reaching_the_safe_temperature_is_recorded_once_per_period(self):
        c = _off_coord()
        c._async_tou_peak_check = AsyncMock(return_value=False)
        c._emit_event = MagicMock()
        c._get_indoor_temp = MagicMock(return_value=63.0)
        with patch(_NOW, return_value=IN_WINDOW):
            asyncio.run(c._async_tou_peak_backstop())  # 63 °F: not there yet
            c._emit_event.assert_not_called()
            c._get_indoor_temp.return_value = 61.4
            asyncio.run(c._async_tou_peak_backstop())
            asyncio.run(c._async_tou_peak_backstop())  # the same period: once
        ((event, payload),) = [call.args for call in c._emit_event.call_args_list]
        assert event == "tou_peak_floor_reached"
        assert payload == {
            "schedule_id": "s1",
            "mode": "heat",
            "limit_f": 61.0,
            "indoor_f": 61.4,
            "hvac_action": "heating",
        }

    def test_cooling_mirror_and_nothing_outside_an_off_period(self):
        c = _off_coord("cool")
        c._emit_event = MagicMock()
        c._get_indoor_temp = MagicMock(return_value=85.6)
        with patch(_NOW, return_value=IN_WINDOW):
            c._note_tou_peak_floor_reached()
        assert c._emit_event.call_args.args[1]["limit_f"] == 86.0
        c = _off_coord()
        c._emit_event = MagicMock()
        c._get_indoor_temp = MagicMock(return_value=50.0)
        with patch(_NOW, return_value=MON.replace(hour=20)):
            c._note_tou_peak_floor_reached()
        c._emit_event.assert_not_called()


def test_status_and_activity_wording():
    i18n.load_catalogs()
    msg = i18n.Msg("status.auto.tou_high_cost_off", ends="", mode="heat", temp=i18n.Temp(61.0, "fahrenheit"))
    assert i18n.render(msg, "en") == "TOU high-cost period active — heating off down to 61°F"
    label, settings = EVENT_RENDERERS["tou_peak_floor_reached"](
        {"schedule_id": "s1", "mode": "heat", "limit_f": 60.8, "indoor_f": 61.0}, "celsius"
    )
    assert i18n.render(label, "en") == (
        "High-cost period: the room reached the lowest safe temperature, 16°C; the thermostat heats from here (s1)"
    )
    assert i18n.render(settings, "en") == "indoor 16.1°C"


# ── The plan: start and end steps, Next Automation labels ────────────────────────────────────────────────────────
def test_the_plan_names_the_start_and_the_end():
    from tests.timeline_fixtures import CONFIG, TZ, classification, make_snapshot  # noqa: PLC0415

    now = datetime(2026, 11, 4, 12, 0, tzinfo=TZ)
    start, end = now + timedelta(hours=3), now + timedelta(hours=6)
    peak = TouPeak(during=DURING_OFF, schedule_id="s", start=start, end=end)
    c = classification("cold")
    snap = make_snapshot(
        "cold",
        now=now,
        band_at=band_resolver_for(c, dict(CONFIG), peak_at=lambda at: peak if peak.covers(at) else TOU_PEAK_NONE),
        tou_peaks=((start, end),),
    )
    steps = [s for s in build_timeline(snap).steps if s.kind == StepKind.SETPOINT_CHANGE and "tou_peak" in s.reason]
    assert [s.reason for s in steps] == [
        "setpoint_change.tou_peak_off_heat_start",
        "setpoint_change.tou_peak_heat_end",
    ]
    assert [s.ts for s in steps] == [start, end]
    # No safe temperatures in the fixture: the Vacation heating temperature (Away 62 - 3 = 59 °F)
    assert "turns heating off down to 59" in steps[0].text and "sets heating back to 68" in steps[1].text
    assert next_automation_label(steps[0], "fahrenheit") == "High-cost period starts — heating off down to 59°F"
    for label in (next_automation_label(s, "fahrenheit") for s in steps):
        assert not any(w in label.lower() for w in ("waiting", "paused", "grace", "window"))


# ── The chart: the Target band drops to the safe temperature for the period's hours ──────────────────────────────
def test_the_chart_band_follows_the_period():
    from datetime import UTC  # noqa: PLC0415

    from custom_components.climate_advisor.coordinator import _compute_target_band_schedule  # noqa: PLC0415

    day = datetime(2025, 6, 15, tzinfo=UTC)
    cfg = {**_SAFE, "sleep_heat": 66.0, "sleep_cool": 78.0, "wake_time": "07:00", "sleep_time": "22:00"}
    peak = TouPeak(during=DURING_OFF, schedule_id="s", start=day.replace(hour=14), end=day.replace(hour=17))
    hours = [day.replace(hour=h) for h in (13, 14, 16, 17)]
    rows = _compute_target_band_schedule(
        hours, cfg, "home", day.replace(hour=8), classification=SimpleNamespace(hvac_mode="heat"), tou_peaks=(peak,)
    )
    assert [r["lower"] for r in rows] == [68.0, 61.0, 61.0, 68.0]
    assert [r["upper"] for r in rows] == [75.0, 75.0, 75.0, 75.0]


# ── The schedule editor (REAL handler) ───────────────────────────────────────────────────────────────────────────
def test_the_editor_saves_off():
    flow, captured = _make_options_flow({**FULL_CONFIG, "schedules": []})

    async def _run():
        await flow.async_step_scheduler({"manage": "add_new"})
        await flow.async_step_scheduler_edit(
            {"name": "Evening peak", "days": ["mon"], "start": "17:00:00", "end": "20:00:00", "during_period": "off"}
            | {"on_arrival": "stay"}
        )

    asyncio.run(_run())
    (saved,) = captured["data"]["schedules"]
    assert saved["during_period"] == "off" and "lower_by_f" not in saved


# ── The period start also ends an Away / Vacation bank on time ───────────────────────────────────────────────────
@pytest.mark.parametrize(("occ", "due", "ran"), [("away", True, True), ("vacation", True, True), ("home", True, False)])
def test_the_edge_timer_runs_the_bank_end_it_cancels(occ, due, ran):
    """Before: the period's edge timer re-resolved the schedule first, which cancelled the bank-end timer due at the
    same instant, so the Away pre-heat bank was held until the next 30-minute cycle, into the high-cost period."""
    c = _off_coord()
    c._occupancy_mode = occ
    c._tou_av_stop_timer_schedule_start = IN_WINDOW if due else None

    def _resolve_cancels():
        c._tou_av_stop_timer_schedule_start = None

    c._resolve_tou_schedule_state = MagicMock(side_effect=_resolve_cancels)
    c._fire_tou_av_window_start = AsyncMock()
    c._async_tou_peak_check = AsyncMock(return_value=False)
    c._push_tou_bank_card_status = MagicMock()
    with patch(_NOW, return_value=IN_WINDOW):
        asyncio.run(c._fire_tou_peak_edge())
    assert c._fire_tou_av_window_start.await_count == (1 if ran else 0)
    c._async_tou_peak_check.assert_awaited_once()


def test_the_edge_timer_leaves_a_bank_end_still_ahead_alone():
    c = _off_coord()
    c._occupancy_mode = "away"
    c._tou_av_stop_timer_schedule_start = IN_WINDOW + timedelta(hours=1)  # not due yet: its own timer fires it
    c._resolve_tou_schedule_state = MagicMock()
    c._fire_tou_av_window_start = AsyncMock()
    c._async_tou_peak_check = AsyncMock(return_value=False)
    c._push_tou_bank_card_status = MagicMock()
    with patch(_NOW, return_value=IN_WINDOW):
        asyncio.run(c._fire_tou_peak_edge())
    c._fire_tou_av_window_start.assert_not_awaited()


def test_a_floor_reached_record_without_its_temperature_uses_the_fallback_label():
    with pytest.raises(ValueError):
        EVENT_RENDERERS["tou_peak_floor_reached"].msg({"mode": "heat"}, "fahrenheit")


def test_no_floor_reached_record_on_a_day_with_no_direction_or_without_a_reading():
    c = _off_coord()
    c._emit_event = MagicMock()
    c._get_indoor_temp = MagicMock(return_value=None)
    with patch(_NOW, return_value=IN_WINDOW):
        c._note_tou_peak_floor_reached()  # no indoor reading
        c._current_classification = _classification("off")
        c._note_tou_peak_floor_reached()  # a mild day: nothing is held
    c._emit_event.assert_not_called()
    assert getattr(c, "_tou_peak_floor_noted", None) is None
