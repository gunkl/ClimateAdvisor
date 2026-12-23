"""Issue #1984 (part A): each time-of-use schedule may limit its own pre-heat and pre-cool.

Occupant view (Sergio's home, comfort 21-24 °C): before the 17:00 high-cost period the house used to pre-heat to the
top of the comfort range (24 °C). With "Pre-heat no higher than 22 °C" on that schedule it pre-heats to 22 °C, starts
later (the lead time is sized for the smaller rise) and Status / the plan say 22 °C. A limit at or below the heating
temperature in force at the period start means no pre-heat at all, and that is recorded. Cooling is the mirror
("Pre-cool no lower than"). A schedule with no limit (every schedule saved before this) behaves exactly as before.
The limits live on each schedule (owner decision 2026-12-22, reversing the #786 "no temperature fields" rule).
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import assistant_helper as ah  # noqa: E402
from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS  # noqa: E402
from custom_components.climate_advisor.const import OCCUPANCY_AWAY, OCCUPANCY_VACATION  # noqa: E402
from custom_components.climate_advisor.dashboard_api import build_settings_extra  # noqa: E402
from custom_components.climate_advisor.scheduler import (  # noqa: E402
    COST_TAG_HIGH,
    WARN_PRECOOL_LIMIT_HIGH,
    WARN_PREHEAT_LIMIT_LOW,
    Schedule,
    TOUPhase,
    cap_bank_target,
    resolve_tou_away_vacation_phase,
    resolve_tou_phase,
    schedule_from_dict,
    schedule_limit_warnings,
    schedule_to_dict,
    snap_to_step,
)
from tests.test_config_flow import FULL_CONFIG, _make_options_flow  # noqa: E402

pytestmark = pytest.mark.unit_sensitive

_CFG = {
    "comfort_heat": 70.0,
    "comfort_cool": 75.0,
    "sleep_heat": 64.0,
    "sleep_cool": 72.0,
    "sleep_time": "22:30",
    "wake_time": "06:30",
    "setback_heat": 60.0,
    "setback_cool": 80.0,
}
_MODEL = {"k_active_heat": 1.0, "k_active_cool": -1.0}  # 1 °F/h, no passive leak: lead = delta / rate x 1.3


def _sched(**kw) -> Schedule:
    base = {"id": "peak", "name": "Evening peak", "days": ["all"], "start": "17:00", "end": "20:00", "cost_tag": "high"}
    parsed = schedule_from_dict({**base, **kw})
    assert parsed is not None
    return parsed


def _at(h: int, m: int = 0) -> datetime:
    return datetime(2026, 1, 12, h, m, tzinfo=UTC)


def _home(schedule: Schedule, mode: str = "heat", indoor: float | None = None, now: datetime | None = None, **cfg):
    indoor = indoor if indoor is not None else (70.0 if mode == "heat" else 75.0)
    return resolve_tou_phase([schedule], now or _at(13), indoor, mode, _MODEL, {**_CFG, **cfg})


# ── Storage ──────────────────────────────────────────────────────────────────────────────────────────────────────
class TestStorage:
    def test_a_schedule_saved_before_1984_reads_with_no_limits_and_is_stored_byte_identically(self):
        raw = {"id": "a", "name": "A", "days": ["mon"], "start": "16:00", "end": "21:00", "cost_tag": "high"}
        parsed = schedule_from_dict(raw)
        assert parsed is not None and parsed.preheat_max is None and parsed.precool_min is None
        assert schedule_to_dict(parsed) == raw

    @pytest.mark.parametrize(("raw", "read"), [(72, 72.0), ("71.5", 71.5), ("x", None), (True, None), (None, None)])
    def test_an_unreadable_limit_means_no_limit(self, raw, read):
        assert _sched(preheat_max=raw).preheat_max == read

    def test_a_set_limit_is_stored(self):
        assert schedule_to_dict(_sched(preheat_max=72.0, precool_min=73.0))["preheat_max"] == 72.0


# ── Home / Guest bank ────────────────────────────────────────────────────────────────────────────────────────────
class TestHomeBank:
    def test_heat_bank_stops_at_the_limit_and_starts_later(self):
        plain = _home(_sched())
        limited = _home(_sched(preheat_max=72.0))
        assert plain.target == 75.0 and not plain.limited
        assert limited.target == 72.0 and limited.limited and limited.limit_f == 72.0
        # 5 °F at 1 °F/h (x1.3, capped at 240 min) vs 2 °F: the smaller pre-heat starts later
        assert limited.precondition_start > plain.precondition_start
        assert limited.schedule_start == plain.schedule_start

    def test_cool_bank_mirror(self):
        limited = _home(_sched(precool_min=72.0), mode="cool")
        assert limited.target == 72.0 and limited.mode == "cool" and limited.limited

    def test_a_limit_past_the_comfort_edge_changes_nothing(self):
        plain = _home(_sched())
        assert _home(_sched(preheat_max=80.0)) == plain  # never pre-heats further than the comfort range
        assert _home(_sched(precool_min=60.0), mode="cool") == _home(_sched(), mode="cool")

    def test_the_heat_limit_does_not_touch_a_cooling_day(self):
        assert _home(_sched(preheat_max=71.0), mode="cool") == _home(_sched(), mode="cool")

    @pytest.mark.parametrize("limit", [70.0, 68.0])
    def test_limit_at_or_below_the_heating_temperature_means_no_pre_heat(self, limit):
        res = _home(_sched(preheat_max=limit), now=_at(16, 30))
        assert res.phase is TOUPhase.NONE and res.target is None and res.precondition_start is None
        assert res.limited and res.limit_f == limit and res.schedule_id == "peak" and res.mode == "heat"

    def test_limit_at_or_above_the_cooling_temperature_means_no_pre_cool(self):
        res = _home(_sched(precool_min=75.0), mode="cool", now=_at(16, 30))
        assert res.phase is TOUPhase.NONE and res.target is None and res.limited

    def test_sleep_window_at_the_period_start_uses_the_sleep_edges(self):
        # A 23:00 period starts inside the sleep window (floor 64, ceiling 72): a 66 limit still pre-heats, to 66.
        res = _home(_sched(start="23:00", end="23:59", preheat_max=66.0), now=_at(20))
        assert res.target == 66.0 and res.limited
        assert _home(_sched(start="23:00", end="23:59", preheat_max=64.0), now=_at(20)).target is None

    def test_bank_runs_inside_its_shorter_lead_window(self):
        res = _home(_sched(preheat_max=72.0), now=_at(16, 0), indoor=70.0)
        assert res.phase is TOUPhase.PRECONDITIONING and res.target == 72.0


# ── Away / Vacation bank ─────────────────────────────────────────────────────────────────────────────────────────
def _away(schedule: Schedule, *, mode="heat", step=None, unit="fahrenheit", occ=OCCUPANCY_AWAY, frozen=None, **cfg):
    config = {**_CFG, "temp_unit": unit, **cfg}
    return resolve_tou_away_vacation_phase(
        [schedule], _at(15), None, None, mode, {}, config, occ, target_temp_step=step, frozen=frozen
    )


class TestAwayBank:
    def test_away_heat_bank_is_capped_and_the_widening_stays(self):
        plain = _away(_sched())  # no confident leak: the 6 °F cap, half each side: 60 + 3 = 63
        limited = _away(_sched(preheat_max=62.0))
        assert plain.target == 63.0 and plain.expansion_f == 3.0
        assert limited.target == 62.0 and limited.limited and limited.expansion_f == 3.0

    def test_away_cool_mirror(self):
        limited = _away(_sched(precool_min=78.0), mode="cool")
        assert limited.target == 78.0 and limited.expansion_f == 3.0 and limited.limited

    def test_limit_at_the_setback_edge_means_no_pre_heat_but_the_period_still_widens(self):
        res = _away(_sched(preheat_max=60.0), occ=OCCUPANCY_VACATION, vacation_heat=60.0, vacation_cool=80.0)
        assert res.target is None and res.precondition_start is None and res.phase is TOUPhase.NONE
        assert res.limited and res.expansion_f == 3.0 and res.window_end is not None

    @pytest.mark.tz_sensitive
    def test_celsius_limit_snaps_down_to_the_thermostat_step(self):
        # setback 16 °C (60.8 °F), 0.5 °C step: the plain bank is 17.5 °C. A 17.2 °C limit snaps DOWN to 17.0 °C.
        limited = _away(_sched(preheat_max=62.96), step=0.5, unit="celsius", setback_heat=60.8)
        assert limited.target == pytest.approx(62.6)  # 17.0 °C, never above the 17.2 °C limit
        assert limited.limit_f == pytest.approx(62.6)
        # 16.1 °C snaps down to 16.0 °C, the setback edge itself: no pre-heat
        assert _away(_sched(preheat_max=61.0), step=0.5, unit="celsius", setback_heat=60.8).target is None

    def test_a_changed_limit_reopens_a_frozen_window(self):
        opened = _away(_sched(preheat_max=62.0))
        again = _away(_sched(preheat_max=61.0), frozen=opened)
        assert again.frozen is False and again.target == 61.0
        assert _away(_sched(preheat_max=62.0), frozen=opened).frozen is True


# ── Pure helpers ─────────────────────────────────────────────────────────────────────────────────────────────────
class TestHelpers:
    def test_cap(self):
        assert cap_bank_target(75.0, "heat", 72.0) == 72.0
        assert cap_bank_target(68.0, "cool", 72.0) == 72.0
        assert cap_bank_target(75.0, "heat", None) == 75.0
        assert cap_bank_target(75.0, "off", 60.0) == 75.0

    def test_snap_directions(self):
        assert snap_to_step(62.5, 1.0, "fahrenheit", down=True) == 62.0
        assert snap_to_step(62.5, 1.0, "fahrenheit", down=False) == 63.0
        assert snap_to_step(62.0, 1.0, "fahrenheit", down=True) == 62.0  # on the grid: kept
        assert snap_to_step(62.5, 1.0, "fahrenheit") == 63.0  # nearest, half up (as before)

    def test_warnings(self):
        cfg = {"comfort_heat": 70.0, "comfort_cool": 75.0}
        assert schedule_limit_warnings(_sched(preheat_max=70.0), cfg) == {"preheat_max": WARN_PREHEAT_LIMIT_LOW}
        assert schedule_limit_warnings(_sched(precool_min=75.5), cfg) == {"precool_min": WARN_PRECOOL_LIMIT_HIGH}
        assert schedule_limit_warnings(_sched(preheat_max=72.0, precool_min=72.0), cfg) == {}


# ── Coordinator: logged and recorded once, no chart bank when there is no bank ───────────────────────────────────
class TestCoordinator:
    def _coord(self, schedule: dict):
        from tests.test_tou_schedule_gates_1558_1565 import BASE, _coord  # noqa: PLC0415

        c = _coord("heat", {**BASE, **schedule})
        return c

    def _resolve(self, c, now):
        from unittest.mock import patch  # noqa: PLC0415

        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=now):
            c._resolve_tou_schedule_state()

    def test_skip_is_recorded_once_and_draws_no_bank(self, caplog):
        from tests.test_tou_schedule_gates_1558_1565 import LEAD  # noqa: PLC0415

        c = self._coord({"preheat_max": 67.0})  # at or below the 68 °F comfort heating temperature
        with caplog.at_level("INFO"):
            self._resolve(c, LEAD)
            self._resolve(c, LEAD)
        events = [e for e in c._event_log if e.get("type") == "tou_bank_limited"]
        assert len(events) == 1 and events[0]["skipped"] is True and events[0]["target"] is None
        assert sum("TOU bank skipped" in r.message for r in caplog.records) == 1
        assert c._tou_precondition_window_tuple() is None

    def test_capped_bank_is_recorded_with_its_target(self):
        from tests.test_tou_schedule_gates_1558_1565 import LEAD  # noqa: PLC0415

        c = self._coord({"preheat_max": 72.0})
        self._resolve(c, LEAD)
        (event,) = [e for e in c._event_log if e.get("type") == "tou_bank_limited"]
        assert event["target"] == 72.0 and event["skipped"] is False and event["mode"] == "heat"
        assert c._tou_phase_resolution.phase is TOUPhase.PRECONDITIONING
        assert c._tou_precondition_window_tuple()[2] == 72.0  # the chart band and the prediction bank to 72

    def test_no_limit_records_nothing(self):
        from tests.test_tou_schedule_gates_1558_1565 import LEAD  # noqa: PLC0415

        c = self._coord({})
        self._resolve(c, LEAD)
        assert not [e for e in c._event_log if e.get("type") == "tou_bank_limited"]


class TestActivityRecord:
    def test_skipped_and_capped_wording(self):
        label, settings = EVENT_RENDERERS["tou_bank_limited"](
            {"schedule_id": "peak", "mode": "heat", "skipped": True, "target": None}, "celsius"
        )
        assert label == "Pre-heat before the high-cost period limited by the schedule (peak)"
        assert settings == "no pre-heat: the limit set on the schedule is at or below the heating temperature"
        _label, settings = EVENT_RENDERERS["tou_bank_limited"](
            {"schedule_id": "peak", "mode": "heat", "skipped": False, "target": 71.6}, "celsius"
        )
        assert "22" in settings


# ── Options flow: the schedule editor (REAL handler) ─────────────────────────────────────────────────────────────
def _fields(**kw) -> dict:
    return {"name": "Evening peak", "days": ["mon"], "start": "17:00:00", "end": "20:00:00", **kw}


def _drive(flow, *inputs):
    async def _run():
        await flow.async_step_scheduler({"manage": flow._pick})
        result = None
        for user_input in inputs:
            result = await flow.async_step_scheduler_edit(user_input)
        return result

    return asyncio.run(_run())


def _flow(schedules=None, **data):
    flow, captured = _make_options_flow({**FULL_CONFIG, "schedules": list(schedules or []), **data})
    flow._pick = schedules[0]["id"] if schedules else "add_new"
    return flow, captured


class TestScheduleEditor:
    def test_new_schedule_saves_the_limit_and_leaves_blank_out(self):
        flow, captured = _flow()
        _drive(flow, _fields(preheat_max=72))
        (saved,) = captured["data"]["schedules"]
        assert saved["preheat_max"] == 72.0 and "precool_min" not in saved

    def test_limit_at_or_below_comfort_heat_warns_then_saves_on_resubmit(self):
        flow, captured = _flow()  # comfort heat 70 °F
        first = _drive(flow, _fields(preheat_max=69))
        assert first["errors"] == {"preheat_max": "tou_preheat_limit_low"} and "data" not in captured
        _drive(flow, _fields(preheat_max=69))
        assert captured["data"]["schedules"][0]["preheat_max"] == 69.0

    def test_pre_cool_warning(self):
        flow, _captured = _flow()  # comfort cool 76 °F
        assert _drive(flow, _fields(precool_min=76))["errors"] == {"precool_min": "tou_precool_limit_high"}

    @pytest.mark.tz_sensitive
    def test_celsius_shows_the_zone_unit_and_never_drifts(self):
        stored = {"id": "s", **_fields(), "cost_tag": "high", "preheat_max": 72.0}
        flow, captured = _flow([stored], temp_unit="celsius", comfort_heat=69.8, comfort_cool=75.2)
        form = asyncio.run(flow.async_step_scheduler({"manage": "s"}))
        shown = next(k for k in form["data_schema"].schema if str(k) == "preheat_max")
        assert shown.description["suggested_value"] == pytest.approx(22.2222, abs=1e-4)
        _drive(flow, _fields(preheat_max=shown.description["suggested_value"]))
        assert captured["data"]["schedules"][0]["preheat_max"] == 72.0  # untouched: the stored °F exactly
        _drive(flow, _fields(preheat_max=22.5))
        assert captured["data"]["schedules"][0]["preheat_max"] == pytest.approx(72.5)

    def test_clearing_the_limit_removes_it(self):
        stored = {"id": "s", **_fields(), "cost_tag": "high", "preheat_max": 72.0}
        flow, captured = _flow([stored])
        _drive(flow, _fields())
        assert "preheat_max" not in captured["data"]["schedules"][0]


# ── Assistant (explain_setting) and the Settings tab (check_setup, describe_zone: tests_ha) ──────────────────────────
class TestAssistantAndSettingsTab:
    _CONFIG = {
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
                "preheat_max": 69.8,
            },
        ],
    }

    def test_explain_setting_gives_each_schedule_its_limit_in_the_zone_unit(self):
        out = ah.current_fields("preheat_max", self._CONFIG)
        assert out["current_value"]["Morning"] == pytest.approx(21.0)
        assert out["current_unit"] == "celsius"

    def test_settings_tab_rows_show_the_limit_in_the_zone_unit(self):
        rows = build_settings_extra(self._CONFIG)["schedules"]
        assert "preheat_max" not in rows[0] and "unit" not in rows[0]
        assert rows[1]["preheat_max"] == pytest.approx(21.0) and rows[1]["unit"] == "°C"


def test_schedule_dataclass_still_takes_its_required_fields_only():
    s = Schedule(id="x", name="x", days=("mon",), start="16:00", end="21:00", cost_tag=COST_TAG_HIGH)
    assert s.preheat_max is None and s.precool_min is None


# ── The lowest / highest safe temperatures (Issue #1983) bound the bank too ──────────────────────────────────────


@pytest.mark.parametrize(
    ("mode", "indoor", "cfg", "target"),
    [
        ("heat", 68.0, {"comfort_heat": 68.0, "comfort_cool": 78.0, "safety_cool": 74.0}, 74.0),
        ("cool", 74.0, {"comfort_heat": 66.0, "comfort_cool": 76.0, "safety_heat": 70.0}, 70.0),
    ],
)
def test_a_home_bank_stays_inside_the_safe_temperatures(mode, indoor, cfg, target):
    free = _home(_sched(), mode, indoor, **{k: v for k, v in cfg.items() if not k.startswith("safety")})
    res = _home(_sched(), mode, indoor, **cfg)
    assert res.target == target != free.target
    assert res.precondition_start >= free.precondition_start  # a smaller step never starts earlier
    assert not res.limited  # that names the schedule's own limit
    # the tighter of the two limits counts
    own = {"preheat_max": 72.0} if mode == "heat" else {"precool_min": 73.0}
    both = _home(_sched(**own), mode, indoor, **cfg)
    assert both.target == next(iter(own.values())) and both.limited


@pytest.mark.parametrize(
    ("mode", "cfg"), [("heat", {"safety_heat": 78.0}), ("cool", {"safety_cool": 68.0}), ("heat", {"safety_cool": 69.0})]
)
def test_no_home_bank_when_the_safe_temperatures_leave_nothing(mode, cfg):
    res = _home(_sched(), mode, now=_at(16, 30), **cfg)
    assert res.phase is TOUPhase.NONE and res.target is None and not res.limited


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize("occ", [OCCUPANCY_AWAY, OCCUPANCY_VACATION])
@pytest.mark.parametrize(
    ("mode", "cfg", "low", "high"),
    [
        ("cool", {"setback_cool": 86.0, "safety_cool": 80.0}, 0.0, 80.0),  # from the edge the thermostat is held at
        ("heat", {"setback_heat": 50.0, "safety_heat": 58.0}, 58.0, 99.0),
        ("heat", {"setback_heat": 60.0, "vacation_heat": 60.0, "safety_cool": 62.0}, 60.0, 62.0),
        ("cool", {"setback_cool": 80.0, "vacation_cool": 80.0, "safety_heat": 78.5}, 78.5, 80.0),
    ],
)
def test_an_empty_house_bank_stays_inside_the_safe_temperatures(unit, occ, mode, cfg, low, high):
    res = _away(_sched(), mode=mode, unit=unit, occ=occ, **cfg)
    assert low < res.target < high or res.target in (low, high)
    assert low <= res.target <= high
    free = _away(_sched(), mode=mode, unit=unit, occ=occ, **{k: v for k, v in cfg.items() if "safety" not in k})
    assert res.target != free.target and not res.limited


@pytest.mark.parametrize(("mode", "cfg"), [("heat", {"safety_cool": 60.0}), ("cool", {"safety_heat": 80.0})])
def test_no_empty_house_bank_when_the_safe_temperatures_leave_nothing(mode, cfg):
    res = _away(_sched(), mode=mode, **cfg)
    assert res.phase is TOUPhase.NONE and res.target is None and not res.limited
