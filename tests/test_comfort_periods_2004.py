"""Issue #2004: comfort periods, other comfort temperatures while a Home Assistant schedule is on.

Occupant view: "Morning, 6:00 to 8:30, heat 71 / cool 77". While its schedule is on and somebody is home and
awake, those two temperatures replace the comfort temperatures everywhere Climate Advisor decides or shows something.
The saved settings never change, and a zone without periods reads exactly what it read before.
"""

from __future__ import annotations

import ast
import asyncio
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

if "homeassistant" not in sys.modules:
    from conftest import install_ha_stubs

    install_ha_stubs()

from custom_components.climate_advisor import assistant_helper as ah  # noqa: E402
from custom_components.climate_advisor import comfort_period_runtime as runtime  # noqa: E402
from custom_components.climate_advisor import zone_capability as zc  # noqa: E402
from custom_components.climate_advisor.automation import (  # noqa: E402
    awake_comfort_edges,
    band_resolver_for,
    resolve_active_band,
)
from custom_components.climate_advisor.briefing import generate_briefing  # noqa: E402
from custom_components.climate_advisor.comfort_periods import (  # noqa: E402
    EARLY_KEY,
    LIVE_KEY,
    LivePeriods,
    active_period,
    comfort_setting,
    period_from_dict,
    placed,
    saved_config,
    stored_periods,
)
from custom_components.climate_advisor.coordinator import _compute_target_band_schedule  # noqa: E402
from custom_components.climate_advisor.dashboard_api import build_settings_extra  # noqa: E402
from custom_components.climate_advisor.diagnostics import _config_for_diagnostics  # noqa: E402
from custom_components.climate_advisor.entity_health import run_entity_health_sweep  # noqa: E402
from custom_components.climate_advisor.invariant_watchdog import PromiseConfig  # noqa: E402
from custom_components.climate_advisor.operation_timeline import build_timeline  # noqa: E402
from custom_components.climate_advisor.timeline_surfaces import next_automation_label  # noqa: E402
from custom_components.climate_advisor.week_schedule import week_from_response  # noqa: E402
from tests.test_config_flow import FULL_CONFIG, _make_options_flow  # noqa: E402
from tests.timeline_fixtures import CONFIG, TZ, classification, make_snapshot  # noqa: E402

pytestmark = pytest.mark.unit_sensitive

MORNING = {"id": "m", "name": "Morning", "entity": "schedule.morning", "heat": 71.0, "cool": 77.0}
OFFICE = {"id": "o", "name": "Office", "entity": "input_boolean.office", "heat": 69.0, "cool": 75.0}
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
NOON = datetime(2026, 11, 4, 12, 0, tzinfo=TZ)  # a Wednesday


def _week(start: str, end: str):
    return week_from_response({d: [{"from": start, "to": end}] for d in DAYS})


def _live(*stored, now=NOON, on=None, weeks=None, applies=lambda _at: True, since=None) -> LivePeriods:
    return LivePeriods(
        stored_periods({"comfort_periods": list(stored)}),
        clock=lambda: now,
        applies=applies,
        on=on or {},
        weeks=weeks or {},
        since=since or {},
    )


def _config(live: LivePeriods, **kw) -> dict:
    return {**CONFIG, "comfort_heat": 68.0, "comfort_cool": 75.0, LIVE_KEY: live, **kw}


class TestStored:
    def test_unusable_periods_are_left_out_and_unknown_fields_are_tolerated(self):
        good = {**MORNING, "start_early": True}
        bad = [
            {**MORNING, "heat": 77.0},
            {**MORNING, "entity": ""},
            {"id": "x"},
            {**MORNING, "heat": "warm"},
            "junk",
        ]
        assert [p.id for p in stored_periods({"comfort_periods": [*bad, good]})] == ["m"]
        assert stored_periods({}) == () and period_from_dict(None) is None

    def test_a_period_is_added_moved_and_replaced_without_losing_other_fields(self):
        items = [{**MORNING, "start_early": True}, OFFICE]
        moved = placed(items, {**MORNING, "heat": 72.0}, 2)
        assert [i["id"] for i in moved] == ["o", "m"]
        assert moved[1]["heat"] == 72.0 and moved[1]["start_early"] is True
        assert [i["id"] for i in placed(items, {**MORNING, "id": "n"}, 99)] == ["m", "o", "n"]


class TestInForce:
    def test_without_periods_the_setting_is_read_as_before(self):
        config = {"comfort_heat": 68}
        assert comfort_setting(config, "comfort_heat") == 68
        assert comfort_setting(config, "comfort_cool", 75) == 75
        assert active_period(config) is None and active_period(None) is None

    def test_the_first_in_the_list_wins(self):
        live = _live(MORNING, OFFICE, on={"schedule.morning": True, "input_boolean.office": True})
        assert comfort_setting(_config(live), "comfort_heat") == 71.0
        live = _live(OFFICE, MORNING, on={"schedule.morning": True, "input_boolean.office": True})
        assert comfort_setting(_config(live), "comfort_cool") == 75.0

    def test_off_unreadable_or_not_applying_means_the_normal_temperature(self):
        for reading in (False, None):
            assert comfort_setting(_config(_live(MORNING, on={"schedule.morning": reading})), "comfort_heat") == 68.0
        away = _live(MORNING, on={"schedule.morning": True}, applies=lambda _at: False)
        assert comfort_setting(_config(away), "comfort_heat") == 68.0
        assert away.scheduled() is not None  # who is home is a separate question (a start planned ahead asks it)

    def test_a_schedule_answers_for_a_future_time(self):
        live = _live(MORNING, on={"schedule.morning": False}, weeks={"schedule.morning": _week("06:00:00", "08:30:00")})
        config = _config(live)
        tomorrow = NOON + timedelta(hours=19)  # 07:00
        assert comfort_setting(config, "comfort_heat", at=tomorrow) == 71.0
        assert comfort_setting(config, "comfort_heat", at=tomorrow + timedelta(hours=2)) == 68.0

    def test_a_plain_entity_that_is_on_is_taken_to_stay_on_today_only(self):
        live = _live(OFFICE, on={"input_boolean.office": True}, since={"input_boolean.office": NOON})
        config = _config(live)
        assert comfort_setting(config, "comfort_heat", at=NOON + timedelta(hours=5)) == 69.0
        assert comfort_setting(config, "comfort_heat", at=NOON + timedelta(hours=13)) == 68.0
        assert comfort_setting(config, "comfort_heat", at=NOON - timedelta(hours=1)) == 68.0  # it was off before

    def test_windows_resolve_overlaps_and_skip_entities_without_times(self):
        late = {**OFFICE, "entity": "schedule.day"}
        live = _live(
            MORNING,
            late,
            on={"schedule.morning": False, "schedule.day": False},
            weeks={"schedule.morning": _week("14:00:00", "15:00:00"), "schedule.day": _week("13:00:00", "16:00:00")},
        )
        got = [(a.hour, b.hour, p.id) for a, b, p in live.windows(NOON, NOON + timedelta(hours=12))]
        assert got == [(13, 14, "o"), (14, 15, "m"), (15, 16, "o")]
        plain = _live(OFFICE, on={"input_boolean.office": True})
        assert plain.windows(NOON, NOON + timedelta(days=7)) == []


def test_the_band_the_savings_margin_and_the_plan_follow_the_period():
    live = _live(MORNING, on={"schedule.morning": False}, weeks={"schedule.morning": _week("15:00:00", "18:00:00")})
    config = _config(live)
    during = NOON + timedelta(hours=4)
    c = classification("cold")
    assert awake_comfort_edges(config, aggressive_savings=False, at=during) == (71.0, 77.0)
    lo, hi = awake_comfort_edges(config, aggressive_savings=True, at=during)
    assert lo < 71.0 and hi > 77.0  # Prefer savings widens the period's range, as it does the normal one
    assert resolve_active_band(c, config, occupancy_mode="home", now=during).floor == 71.0
    assert resolve_active_band(c, config, occupancy_mode="home", now=NOON).floor == 68.0

    start, end = NOON + timedelta(hours=3), NOON + timedelta(hours=6)
    snap = make_snapshot(
        "cold", now=NOON, band_at=band_resolver_for(c, config), comfort_periods=((start, end, "Morning"),)
    )
    steps = [s for s in build_timeline(snap).steps if "comfort_period" in s.reason]
    assert [(s.ts, s.reason) for s in steps] == [
        (start, "setpoint_change.comfort_period_start"),
        (end, "setpoint_change.comfort_period_end"),
    ]
    assert "between 71" in steps[0].text and "goes back to 68" in steps[1].text
    assert next_automation_label(steps[0], "fahrenheit") == "Comfort period Morning starts — 71°F to 77°F"


def test_the_plan_names_no_period_while_asleep_or_away():
    start = NOON + timedelta(hours=11)  # 23:00
    snap = make_snapshot("cold", now=NOON, comfort_periods=((start, start + timedelta(hours=1), "Night"),))
    assert not [s for s in build_timeline(snap).steps if "comfort_period" in s.reason]
    noon = NOON + timedelta(hours=2)
    snap = make_snapshot("cold", now=NOON, occupancy="away", comfort_periods=((noon, noon + timedelta(hours=1), "A"),))
    assert not [s for s in build_timeline(snap).steps if "comfort_period" in s.reason]


def test_the_chart_band_steps_at_the_periods_hours():
    live = _live(MORNING, on={"schedule.morning": False}, weeks={"schedule.morning": _week("14:00:00", "16:00:00")})
    hours = [NOON + timedelta(hours=h) for h in range(1, 6)]
    with_it = _compute_target_band_schedule(hours, _config(live), "home", None)
    assert [e["lower"] for e in with_it] == [68.0, 71.0, 71.0, 68.0, 68.0]
    assert [e["upper"] for e in with_it] == [75.0, 77.0, 77.0, 75.0, 75.0]


def test_the_household_promise_judges_the_period_and_both_sides_of_its_edges():
    live = _live(MORNING, on={"schedule.morning": False}, weeks={"schedule.morning": _week("14:00:00", "18:00:00")})
    config = _config(live)
    cfg = PromiseConfig.from_config(config)
    inside, edge, outside = NOON + timedelta(hours=4), NOON + timedelta(hours=2, minutes=10), NOON
    assert (cfg.floor_lo(inside), cfg.floor_hi(inside), cfg.ceiling_hi(inside)) == (71.0, 71.0, 77.0)
    assert (cfg.floor_lo(edge), cfg.floor_hi(edge)) == (68.0, 71.0)
    assert (cfg.ceiling_lo(edge), cfg.ceiling_hi(edge)) == (75.0, 77.0)
    plain = PromiseConfig.from_config(saved_config(config))
    assert plain.period_at is None
    assert (cfg.floor_lo(outside), cfg.ceiling_hi(outside)) == (plain.floor_lo(outside), plain.ceiling_hi(outside))


# ── Settings pages, Settings tab, assistant, diagnostics, health ─────────────────────────────────────────────────
def _fields(**kw) -> dict:
    return {"period_name": "Morning", "period_entity": "schedule.morning", "period_heat": 71, "period_cool": 77, **kw}


def _flow(config, pick, *inputs):
    flow, captured = _make_options_flow({**FULL_CONFIG, "comfort_heat": 68.0, "comfort_cool": 75.0, **config})

    async def _run():
        result = await flow.async_step_comfort_periods({"period_manage": pick})
        for user_input in inputs:
            result = await flow.async_step_comfort_periods_edit(user_input)
        return result

    return asyncio.run(_run()), captured


class TestEditor:
    def test_add_edit_move_and_delete(self):
        _, captured = _flow({}, "add_new", _fields())
        (saved,) = captured["data"]["comfort_periods"]
        assert (saved["name"], saved["entity"], saved["heat"], saved["cool"]) == (
            "Morning",
            "schedule.morning",
            71.0,
            77.0,
        )
        assert captured["data"]["comfort_heat"] == 68.0  # the setting is never written over
        stored = {"comfort_periods": [MORNING, OFFICE]}
        _, captured = _flow(stored, "o", _fields(period_name="Office", period_position=1))
        assert [p["id"] for p in captured["data"]["comfort_periods"]] == ["o", "m"]
        _, captured = _flow(stored, "m", _fields(delete_period=True))
        assert [p["id"] for p in captured["data"]["comfort_periods"]] == ["o"]

    def test_heat_must_be_below_cool_and_a_narrow_gap_is_confirmed(self):
        result, captured = _flow({}, "add_new", _fields(period_heat=77))
        assert result["errors"] == {"period_heat": "period_heat_not_below_cool"} and "data" not in captured
        narrow = _fields(period_heat=74, period_cool=76)
        result, captured = _flow({}, "add_new", narrow)
        assert result["errors"] == {"period_heat": "setpoint_band_narrow_warning"} and "data" not in captured
        _, captured = _flow({}, "add_new", narrow, narrow)
        assert captured["data"]["comfort_periods"][0]["heat"] == 74.0

    def test_start_early_needs_a_schedule_helper_and_is_saved_only_when_asked_for(self):
        _, captured = _flow({}, "add_new", _fields())
        assert "start_early" not in captured["data"]["comfort_periods"][0]
        early = _fields(period_start_early=True)
        result, captured = _flow({}, "add_new", {**early, "period_entity": "input_boolean.office"})
        assert (
            result["errors"] == {"period_start_early": "period_start_early_needs_schedule"} and "data" not in captured
        )
        _, captured = _flow({}, "add_new", early)
        (saved,) = captured["data"]["comfort_periods"]
        assert saved["start_early"] is True
        stored = {"comfort_periods": [saved]}
        form, _ = _flow(stored, saved["id"])
        shown = {str(k): k.default() if callable(k.default) else k.default for k in form["data_schema"].schema}
        assert shown["period_start_early"] is True
        _, captured = _flow(stored, saved["id"], _fields(period_start_early=False))
        assert captured["data"]["comfort_periods"][0]["start_early"] is False

    def test_no_sixth_period(self):
        five = [{**MORNING, "id": str(i)} for i in range(5)]
        _, captured = _flow({"comfort_periods": five}, "add_new", _fields())
        assert "data" not in captured

    def test_celsius_is_shown_and_never_drifts(self):
        config = {"temp_unit": "celsius", "comfort_periods": [{**MORNING, "heat": 70.7, "cool": 76.9}]}
        form, _ = _flow(config, "m")
        shown = {str(k): k.default() if callable(k.default) else k.default for k in form["data_schema"].schema}
        assert shown["period_heat"] == pytest.approx(21.5) and shown["period_cool"] == pytest.approx(25.0, abs=0.1)
        same = _fields(period_heat=shown["period_heat"], period_cool=shown["period_cool"])
        _, captured = _flow(config, "m", same)
        assert captured["data"]["comfort_periods"][0]["heat"] == 70.7
        _, captured = _flow(config, "m", {**same, "period_heat": 22})
        assert captured["data"]["comfort_periods"][0]["heat"] == pytest.approx(71.6)


def test_settings_tab_assistant_and_diagnostics():
    config = {"temp_unit": "celsius", "comfort_periods": [{**MORNING, "heat": 71.6}, OFFICE]}
    live = _live(MORNING, on={"schedule.morning": False}, weeks={"schedule.morning": _week("14:00:00", "16:00:00")})
    extra = build_settings_extra({**config, LIVE_KEY: live})
    assert extra["comfort_periods"][0] == {
        "name": "Morning",
        "entity": "schedule.morning",
        "heat": 22.0,
        "cool": 25.0,
        "unit": "°C",
        "start_early": False,
    }
    assert len(extra["schedule_week"]["days"]) == 7
    assert build_settings_extra({})["comfort_periods"] == [] and build_settings_extra({})["schedule_week"] is None

    heat = ah.current_fields("period_heat", config)
    assert heat["current_value"]["Morning"] == 22.0 and heat["current_unit"] == "celsius"
    assert ah.current_fields("period_position", config)["current_value"] == {"Morning": 1, "Office": 2}
    assert "none" in ah.current_fields("period_name", {})["current_value_note"]

    shared = _config_for_diagnostics({**config, LIVE_KEY: live, EARLY_KEY: object()})
    assert LIVE_KEY not in shared and EARLY_KEY not in shared
    assert [(p["name"], p["entity"]) for p in shared["comfort_periods"]] == [
        ("period_1", "schedule.period_1"),
        ("period_2", "input_boolean.period_2"),
    ]


def test_an_unreadable_schedule_is_reported_with_its_consequence():
    states = {"schedule.morning": SimpleNamespace(state="unavailable", attributes={})}
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    issues = [
        i
        for i in run_entity_health_sweep(hass, {"comfort_periods": [MORNING, OFFICE]})
        if i.config_key == "comfort_periods.entity"
    ]
    assert {i.entity_id for i in issues} == {"schedule.morning", "input_boolean.office"}


class TestWatch:
    """The live side: who is home, unreadable entities, and when a change reaches the thermostat."""

    def _watch(self, monkeypatch, occupancy="home", *, coalescing=False, classification="cold"):
        monkeypatch.setattr(runtime.dt_util, "now", lambda: NOON)
        monkeypatch.setattr(runtime.dt_util, "as_local", lambda t: t)
        applied: list[str] = []
        states: dict[str, SimpleNamespace] = {}

        async def _reapply():
            applied.append("band")

        coordinator = SimpleNamespace(
            config={**CONFIG, "comfort_periods": [MORNING, OFFICE]},
            hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
            automation_engine=SimpleNamespace(_occupancy_mode=occupancy),
            _current_classification=classification,
            _startup_coalesce_active=coalescing,
            _suppress_during_startup_coalescing=lambda _what: coalescing,
            _reapply_classification_after_tou_change=_reapply,
            async_request_refresh=lambda: "refresh",
            _spawn=applied.append,
        )
        watch = runtime.ComfortPeriodWatch(coordinator)
        watch._live.periods = stored_periods(coordinator.config)
        coordinator.config[LIVE_KEY] = watch._live

        def _set(entity, state):
            states[entity] = SimpleNamespace(state=state, last_changed=NOON)
            asyncio.run(watch._async_entity_changed(SimpleNamespace(data={"entity_id": entity})))

        return watch, coordinator, applied, _set

    def test_a_start_reaches_the_thermostat_at_once_and_a_lower_period_changes_nothing(self, monkeypatch):
        _w, c, applied, turn = self._watch(monkeypatch)
        turn("schedule.morning", "on")
        assert applied == ["band", "refresh"] and comfort_setting(c.config, "comfort_heat") == 71.0
        turn("input_boolean.office", "on")  # lower in the list
        assert applied == ["band", "refresh"]
        turn("schedule.morning", "unavailable")
        assert applied == ["band", "refresh"] * 2 and comfort_setting(c.config, "comfort_heat") == 69.0

    @pytest.mark.parametrize(("occupancy", "tomorrow"), [("away", 71.0), ("vacation", CONFIG["comfort_heat"])])
    def test_nobody_home_writes_nothing(self, monkeypatch, occupancy, tomorrow):
        watch, c, applied, turn = self._watch(monkeypatch, occupancy)
        turn("schedule.morning", "on")
        assert applied == [] and comfort_setting(c.config, "comfort_heat") == CONFIG["comfort_heat"]
        watch._live.weeks["schedule.morning"] = _week("11:00:00", "14:00:00")
        assert comfort_setting(c.config, "comfort_heat", at=NOON + timedelta(days=1)) == tomorrow

    def test_an_edited_schedule_refreshes_the_plan_once_running(self, monkeypatch):
        watch, c, applied, turn = self._watch(monkeypatch)
        turn("schedule.morning", "off")
        watch._on_week("schedule.morning", _week("13:00:00", "14:00:00"))
        assert applied == []  # the first read, still setting up
        watch._started = True
        watch._on_week("schedule.morning", _week("15:00:00", "16:00:00"))
        assert applied == ["refresh"]
        assert comfort_setting(c.config, "comfort_heat", at=NOON + timedelta(hours=3, minutes=5)) == 71.0
        turn("schedule.morning", "off")  # a helper reporting again without a change does nothing
        assert applied == ["refresh"]

    def test_asleep_or_starting_up_writes_nothing(self, monkeypatch):
        for kw in ({"coalescing": True}, {"classification": None}):
            _w, _c, applied, turn = self._watch(monkeypatch, **kw)
            turn("schedule.morning", "on")
            assert applied == []
        watch, _c, _applied, _turn = self._watch(monkeypatch)
        assert watch._applies(NOON) and not watch._applies(NOON.replace(hour=3))


# ── Every reader has decided ─────────────────────────────────────────────────────────────────────────────────────
# Functions of the engine, coordinator and scheduler that read the SAVED comfort setting on purpose. A new reader must
# use comfort_periods.comfort_setting (the temperature in force), or be added here with the reason.
SAVED_READS = {
    "automation.py:compute_bedtime_setback": "the night's setback is counted from the normal temperature",
    "automation.py:fallback_edges_without_classification": "only the fallback for unset sleep temperatures",
    "automation.py:handle_bedtime": "the logged setback depth, from the normal temperature",
    "coordinator.py:__init__": "startup log line",
    "coordinator.py:_bedtime_window_advice": "overnight advice; no period applies while asleep",
    "coordinator.py:_build_briefing_text": "the briefing's summary; its steps show the periods",
    "coordinator.py:_build_predicted_indoor_future": "only the fallback for unset sleep temperatures",
    "coordinator.py:_classify_kwargs": "the day type is about the whole day",
    "coordinator.py:async_restore_state": "the day type again, after a restart",
    "coordinator.py:_compute_and_cache_nat_vent_plan": "the base temperatures; each hour reads its own",
    "coordinator.py:_compute_target_band_schedule": "only the fallback for unset sleep temperatures",
    "coordinator.py:_tick_bedtime_windows_notice": "only the fallback for an unset sleep temperature",
    "coordinator.py:_timeline_snapshot": "the fallback cooling limit; the plan reads comfort_cool_at and band_at",
    "coordinator.py:_walk_forward_regime": "the base the hourly ceiling is counted from; each hour reads its own",
    "coordinator.py:get_chart_data": "the day-level window forecast",
    "scheduler.py:schedule_limit_warnings": "a warning about the saved settings",
}


def _saved_reads(module: str) -> set[str]:
    path = Path(__file__).resolve().parents[1] / "custom_components" / "climate_advisor" / module
    found: set[str] = set()

    def walk(node, name):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else name
            key = None
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == "get":
                key = child.args[0] if child.args else None
            elif isinstance(child, ast.Subscript):
                key = child.slice
            if isinstance(key, ast.Constant) and key.value in ("comfort_heat", "comfort_cool"):
                found.add(f"{module}:{inner}")
            walk(child, inner)

    walk(ast.parse(path.read_text(encoding="utf-8")), "<module>")
    return found


def test_every_reader_of_the_saved_comfort_setting_is_a_decision():
    found = set().union(*(_saved_reads(m) for m in ("automation.py", "coordinator.py", "scheduler.py")))
    assert found == set(SAVED_READS), sorted(found ^ set(SAVED_READS))


# ------------------------------------------------------------------------------------------- the daily briefing
def _briefing(live, *, occupancy="home", verbosity="normal", service=None, day="cold", units="fahrenheit", **config):
    full = {"comfort_heat": 68.0, "comfort_cool": 75.0, **config}
    return generate_briefing(
        classification=classification(day),
        comfort_heat=68.0,
        comfort_cool=75.0,
        setback_heat=60.0,
        setback_cool=80.0,
        wake_time=time(6, 30),
        sleep_time=time(22, 30),
        occupancy_mode=occupancy,
        verbosity=verbosity,
        temp_unit=units,
        runtime_config=full,
        now=NOON,
        zone_service=service,
        comfort_periods=live,
    )


def _afternoon(**kw):
    """Morning (71-77) 3 to 6 PM today, and Office (69-75), a plain switch that is on now."""
    on = {"schedule.morning": False, "input_boolean.office": True}
    weeks = {"schedule.morning": _week("15:00:00", "18:00:00")}
    return _live(MORNING, OFFICE, on=on, weeks=weeks, **kw)


class TestBriefing:
    def test_the_summary_says_what_each_period_holds_and_when(self):
        for verbosity in ("tldr_only", "normal"):
            text = _briefing(_afternoon(), verbosity=verbosity)
            rows = "Comfort Period Office: 69–75°F, on now\n"
            rows += "  Comfort Period Morning: 71–77°F, 3:00 PM to 6:00 PM\n"
            assert f"HVAC Mode: Heat at 68°F\n  {rows}" in text
        assert "I'll hold its temperatures instead" in _briefing(_afternoon())

    def test_a_period_in_force_says_until_when(self):
        live = _live(MORNING, on={"schedule.morning": True}, weeks={"schedule.morning": _week("11:00:00", "13:30:00")})
        assert "Comfort Period Morning: 71–77°F, until 1:30 PM" in _briefing(live)

    def test_without_periods_today_nothing_changes(self):
        plain = _briefing(None)
        assert "omfort Period" not in plain
        assert _briefing(_live(MORNING, on={"schedule.morning": None})) == plain  # unreadable: normal temperatures
        assert _briefing(_afternoon(), occupancy="away") == _briefing(None, occupancy="away")

    def test_the_sleep_hours_cut_a_period(self):
        weeks = {"schedule.morning": _week("21:00:00", "23:30:00")}
        awake = lambda at: 6.5 <= at.hour + at.minute / 60 < 22.5  # noqa: E731
        live = _live(MORNING, on={"schedule.morning": False}, weeks=weeks, applies=awake)
        assert "Morning: 71–77°F, 9:00 PM to 10:30 PM" in _briefing(live)

    def test_prefer_savings_the_safe_limits_and_one_family_shape_the_range(self):
        live = _live(MORNING, on={"schedule.morning": False}, weeks={"schedule.morning": _week("15:00:00", "18:00:00")})
        assert "Morning: 71–77°F" not in _briefing(live, aggressive_savings=True)
        assert "Morning: 71–74°F" in _briefing(live, safety_cool=74.0)
        heat_only = zc.ZoneService(heat=True, cool=False)
        assert "Morning: at least 71°F" in _briefing(live, service=heat_only)


def test_the_phone_layout_check_runs_in_ci():
    workflow = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "validate.yml").read_text()
    assert "node tests/settings_periods_2004.cjs" in workflow
