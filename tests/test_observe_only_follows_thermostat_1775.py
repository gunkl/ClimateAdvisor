"""Issue #1775: observe-only (automation off) follows the real thermostat.

(a) The display forecasts (v4 and v3) use the thermostat's own mode and setpoint, not Climate Advisor's plan band,
    which it never wrote. Automation on is unchanged.
(b) A thermostat setpoint step in observe-only is not a manual override: no confirmation, no grace, no
    ``manual_overrides`` count; one ``thermostat_setpoint_changed`` Activity row. Automation on is unchanged.
"""

from __future__ import annotations

import asyncio
import dataclasses
import types
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from custom_components.climate_advisor import coordinator as coord_mod
from custom_components.climate_advisor import v4_shadow
from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS
from custom_components.climate_advisor.coordinator import _build_predicted_indoor_future
from tests.test_heat_cool_override import (
    _NOW_BASE,
    _PATCH_CALLBACK,
    _PATCH_DT_UTIL,
    _get_coordinator_class,
    _make_coordinator_stub,
    _make_event,
)

_T0 = datetime(2026, 1, 10, 6, 0, tzinfo=UTC)
_PLAN_FLOOR = 63.5  # 17.5 C
_THERMOSTAT_SP = 68.0  # 20 C


@dataclasses.dataclass
class _In:
    """Minimal forecast step (a stand-in for ``V4Input``)."""

    ts: datetime
    heat_sp_f: float | None
    cool_sp_f: float | None


def _steps(n: int = 400):
    # every 30 min, past the 30 min / a day / the whole horizon
    return [_In(_T0 + timedelta(minutes=30 * k), _PLAN_FLOOR, 78.0) for k in range(1, n)]


class _Band:
    context = "comfort"
    floor = _PLAN_FLOOR
    ceiling = 78.0


def _armed(inputs, hold):
    return v4_shadow.with_armed_band(inputs, band_at=lambda _ts, _mode: _Band(), occupancy_mode="home", hold=hold)


# ── (a) forecast ─────────────────────────────────────────────────────────────


def _coord(*, enabled: bool, mode: str = "heat", setpoint: float | None = 68.0):
    coord = object.__new__(_get_coordinator_class())
    coord._automation_enabled = enabled
    coord.config = {"climate_entity": "climate.t", "temp_unit": "fahrenheit"}
    state = MagicMock()
    state.state = mode
    state.attributes = {"temperature": setpoint}
    coord.hass = MagicMock()
    coord.hass.states.get = MagicMock(return_value=state)
    coord.automation_engine = MagicMock(_manual_override_active=False, _grace_end_time=None)
    return coord


class TestV4ObserveOnlyHold:
    def test_observe_only_thermostat_holds_for_the_whole_horizon(self):
        hold = v4_shadow.observe_hold(mode="heat", setpoint_f=_THERMOSTAT_SP)
        out = _armed(_steps(), hold)
        assert all(i.heat_sp_f == _THERMOSTAT_SP and i.cool_sp_f is None for i in out)
        assert out[-1].ts - _T0 > timedelta(days=7)

    def test_plan_band_without_a_hold_is_the_floor(self):
        # the premise: without the hold the plan's floor is what the forecast chases
        out = _armed(_steps(), None)
        assert out[0].heat_sp_f == _PLAN_FLOOR

    def test_mode_off_holds_nothing_on_and_cool_holds_only_the_ceiling(self):
        off = _armed(_steps(4), v4_shadow.observe_hold(mode="off", setpoint_f=None))
        assert all(i.heat_sp_f is None and i.cool_sp_f is None for i in off)
        cool = _armed(_steps(4), v4_shadow.observe_hold(mode="cool", setpoint_f=74.0))
        assert all(i.heat_sp_f is None and i.cool_sp_f == 74.0 for i in cool)

    def test_unpinned_modes_follow_the_plan(self):
        assert v4_shadow.observe_hold(mode="heat_cool", setpoint_f=None) is None
        assert v4_shadow.observe_hold(mode="heat", setpoint_f=None) is None
        assert v4_shadow.observe_hold(mode="unavailable", setpoint_f=70.0) is None

    def test_coordinator_uses_the_thermostat_when_automation_is_off(self):
        coord = _coord(enabled=False)
        coord._read_chart_setpoint = types.MethodType(_get_coordinator_class()._read_chart_setpoint, coord)
        hold = _get_coordinator_class()._v4_override_hold(coord)
        assert hold is not None and hold.heat_sp_f == 68.0 and hold.cool_sp_f is None
        assert hold.holds(_T0 + timedelta(days=6, hours=23))

    def test_automation_on_keeps_the_override_rule(self):
        coord = _coord(enabled=True)
        coord._read_chart_setpoint = types.MethodType(_get_coordinator_class()._read_chart_setpoint, coord)
        # no occupant override in force -> no hold: the forecast follows the plan, exactly as before
        assert _get_coordinator_class()._v4_override_hold(coord) is None
        assert _get_coordinator_class()._observe_only_thermostat(coord) is None

    def test_heat_only_zone_gets_no_emulated_cooling(self):
        masked = v4_shadow.mask_sides(_steps(3), can_heat=True, can_cool=False)
        assert all(i.heat_sp_f == _PLAN_FLOOR and i.cool_sp_f is None for i in masked)
        both = _steps(3)
        assert v4_shadow.mask_sides(both, can_heat=True, can_cool=True) == both


_V3_NOW = datetime(2026, 1, 10, 5, 0, tzinfo=UTC)
_V3_CONFIG = {
    "comfort_heat": 63.5,
    "comfort_cool": 78,
    "setback_heat": 60,
    "setback_cool": 80,
    "wake_time": "06:30",
    "sleep_time": "22:30",
}
_V3_MODEL = {"confidence": "low", "k_passive": -0.05, "k_active_heat": 3.0, "k_active_cool": -2.5}


def _v3(observed, model=_V3_MODEL):
    entries = [{"datetime": (_V3_NOW + timedelta(hours=i + 1)).isoformat(), "temperature": 35.0} for i in range(10)]
    band = [{"ts": e["datetime"], "lower": _PLAN_FLOOR, "upper": 78.0} for e in entries]
    dtm = MagicMock()
    dtm.now.return_value = _V3_NOW
    dtm.as_local.side_effect = lambda dt: dt
    with patch.object(coord_mod, "dt_util", dtm):
        out = _build_predicted_indoor_future(
            entries,
            _V3_CONFIG,
            _V3_NOW,
            current_indoor_temp=68.0,
            thermal_model=model,
            band_schedule=band,
            observed=observed,
        )
    return [p["temp"] for p in out]


class TestV3ObserveOnly:
    def test_v3_holds_the_thermostat_setpoint(self):
        plan = _v3(None)
        held = _v3(("heat", _THERMOSTAT_SP))
        assert plan[-1] < 66.0, "premise: the plan band lets the house sink to its floor"
        assert abs(held[-1] - _THERMOSTAT_SP) < 2.0 and min(held) > 65.0
        assert held[-1] > plan[-1] + 2.0

    def test_v3_fallback_path_holds_it_too(self):
        held = _v3(("heat", _THERMOSTAT_SP), model=None)
        assert all(abs(t - _THERMOSTAT_SP) < 0.01 for t in held)

    def test_v3_thermostat_off_drifts_and_other_modes_are_the_plan(self):
        off = _v3(("off", None))
        assert off[-1] < off[0]
        assert _v3(("heat_cool", 70.0)) == _v3(None)
        assert _v3(("heat", None)) == _v3(None)


# ── (b) setpoint changes ─────────────────────────────────────────────────────


def _setpoint_change(*, enabled: bool):
    coord = _make_coordinator_stub(
        last_commanded_hvac_mode="heat",
        last_commanded_hvac_time=_NOW_BASE - timedelta(minutes=30),
        classification=None,
    )
    coord._current_classification.hvac_mode = "heat"
    coord._automation_enabled = enabled
    event = _make_event(old_hvac_mode="heat", new_hvac_mode="heat", old_temp=68.0, new_temp=71.0)
    mock_dt = MagicMock()
    mock_dt.now.return_value = _NOW_BASE
    with patch(_PATCH_CALLBACK, side_effect=lambda fn: fn), patch(_PATCH_DT_UTIL, mock_dt):
        asyncio.run(coord._async_thermostat_changed(event))
    return coord


class TestObserveOnlySetpointChange:
    def test_observe_only_records_one_activity_row_and_no_override(self):
        coord = _setpoint_change(enabled=False)
        assert coord.automation_engine.handle_manual_override.call_count == 0
        assert coord._today_record.manual_overrides == 0
        assert coord._today_record.override_details == []
        rows = [c for c in coord._emit_event.call_args_list if c.args[0] == "thermostat_setpoint_changed"]
        assert len(rows) == 1
        payload = rows[0].args[1]
        assert payload["old_setpoint_f"] == 68.0 and payload["new_setpoint_f"] == 71.0 and payload["mode"] == "heat"

    def test_automation_on_still_registers_the_override(self):
        coord = _setpoint_change(enabled=True)
        assert coord.automation_engine.handle_manual_override.call_count == 1
        assert coord._today_record.manual_overrides == 1
        assert not [c for c in coord._emit_event.call_args_list if c.args[0] == "thermostat_setpoint_changed"]

    def test_the_row_renders_in_activity(self):
        label, settings = EVENT_RENDERERS["thermostat_setpoint_changed"](
            {"old_setpoint_f": 68.0, "new_setpoint_f": 71.0}, "fahrenheit"
        )
        assert "not an override" in label
        assert "68" in settings and "71" in settings


# ── review follow-ups ────────────────────────────────────────────────────────


class TestDisplayInputsWiring:
    def _coord(self, *, enabled, mode, classification=None):
        coord = _coord(enabled=enabled, mode=mode)
        coord._read_chart_setpoint = types.MethodType(_get_coordinator_class()._read_chart_setpoint, coord)
        coord._current_classification = classification
        coord._occupancy_mode = "home"
        return coord

    def test_heat_cool_observe_only_masks_the_side_the_zone_cannot_serve(self):
        coord = self._coord(enabled=False, mode="heat_cool")
        hold = _get_coordinator_class()._v4_override_hold(coord)
        assert hold is None
        with patch.object(coord_mod, "_zone_service_of", return_value=MagicMock(heat=True, cool=False)):
            out = _get_coordinator_class()._v4_observe_inputs(coord, _steps(3), hold)
        assert all(i.heat_sp_f == _PLAN_FLOOR and i.cool_sp_f is None for i in out)

    def test_automation_on_is_not_masked(self):
        coord = self._coord(enabled=True, mode="heat_cool")
        with patch.object(coord_mod, "_zone_service_of", return_value=MagicMock(heat=True, cool=False)):
            out = _get_coordinator_class()._v4_observe_inputs(coord, _steps(3), None)
        assert all(i.cool_sp_f == 78.0 for i in out)

    def test_hold_applies_before_a_day_classification_exists(self):
        coord = self._coord(enabled=False, mode="heat", classification=None)
        hold = _get_coordinator_class()._v4_override_hold(coord)
        out = _get_coordinator_class()._v4_observe_inputs(coord, _steps(3), hold)
        assert all(i.heat_sp_f == 68.0 and i.cool_sp_f is None for i in out)


class TestObserveOnlyEventRules:
    def test_own_setpoint_reference_is_forgotten(self):
        coord = _setpoint_change(enabled=False)
        assert coord.automation_engine.forget_held_own_setpoint.call_count == 1

    def test_mode_and_setpoint_in_one_event_emit_no_setpoint_row(self):
        coord = _make_coordinator_stub(
            last_commanded_hvac_mode="heat",
            last_commanded_hvac_time=_NOW_BASE - timedelta(minutes=30),
        )
        coord._automation_enabled = False
        event = _make_event(old_hvac_mode="heat", new_hvac_mode="cool", old_temp=68.0, new_temp=74.0)
        mock_dt = MagicMock()
        mock_dt.now.return_value = _NOW_BASE
        with patch(_PATCH_CALLBACK, side_effect=lambda fn: fn), patch(_PATCH_DT_UTIL, mock_dt):
            asyncio.run(coord._async_thermostat_changed(event))
        assert not [c for c in coord._emit_event.call_args_list if c.args[0] == "thermostat_setpoint_changed"]

    def test_the_row_is_not_deduplicated_and_is_not_ca_sourced(self):
        from custom_components.climate_advisor import ai_skills_context as ctx

        assert "thermostat_setpoint_changed" in ctx._NO_DEDUP
        assert ctx._event_source_label("thermostat_setpoint_changed", {}) == "manual"
