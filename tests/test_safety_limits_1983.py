"""Issue #1983 (PR A): the zone's lowest and highest safe temperatures.

Occupant view: Configure > Temperature Setpoints has two optional settings, Lowest Safe Temperature and Highest Safe
Temperature. When set, no heating temperature Climate Advisor uses goes below the lowest one (comfort, away, sleep,
vacation, the time-of-use Away widening, the fireplace hold) and no cooling temperature goes above the highest one.
Left blank, nothing changes; where a later feature needs a limit (a backup thermostat's safety limit), the Vacation
temperature in force stands in (owner decision 2026-12-22). They apply at once, without a reload, and have no entity.

Layers tested: the one resolver and the clamp (``setpoint_combinations``), the engine's band (``select_comfort_band``
and the write point ``_apply_comfort_band`` through a real engine), the chart band, the thresholds, the live apply
(``temperature_settings.changes`` + ``apply_temperature_settings``), and the REAL options setpoints step.
"""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import setpoint_combinations as sc
from custom_components.climate_advisor.const import OCCUPANCY_AWAY, OCCUPANCY_HOME, OCCUPANCY_VACATION
from custom_components.climate_advisor.setpoint_combinations import (
    ERROR_SAFETY_COOL_NOT_ABOVE_HEAT,
    ERROR_SAFETY_HEAT_NOT_BELOW_COOL,
    WARN_OUTSIDE_THERMOSTAT,
    WARN_SAFETY_COOL_BELOW_COOL,
    WARN_SAFETY_HEAT_ABOVE_HEAT,
    WARN_SAFETY_HEAT_FREEZE,
    SafetyLimits,
    clamp_to_safety,
    safety_limit_errors,
    safety_limits,
    setpoint_combination_findings,
)

pytestmark = pytest.mark.unit_sensitive

# Home 68/74, away 62/80, sleep 64/76; vacation derives to 59/83.
_OK = {
    "comfort_heat": 68.0,
    "comfort_cool": 74.0,
    "setback_heat": 62.0,
    "setback_cool": 80.0,
    "sleep_heat": 64.0,
    "sleep_cool": 76.0,
}


def _classification(day_type: str = "cold", hvac_mode: str | None = None):
    from custom_components.climate_advisor.classifier import DayClassification

    c = DayClassification(
        day_type=day_type,
        trend_direction="stable",
        trend_magnitude=0.0,
        today_high=95.0 if day_type == "hot" else 35.0,
        today_low=70.0 if day_type == "hot" else 20.0,
        tomorrow_high=95.0 if day_type == "hot" else 35.0,
        tomorrow_low=70.0 if day_type == "hot" else 20.0,
    )
    if hvac_mode is not None:
        c.hvac_mode = hvac_mode
    return c


# ---------------------------------------------------------------------------
# The one resolver
# ---------------------------------------------------------------------------


class TestSafetyLimitsResolver:
    def test_unset_falls_back_to_the_vacation_temperatures_in_force_derived_from_away(self):
        """Owner decision 2026-12-22: blank means the Vacation temperatures (here Away -/+ 3 °F)."""
        assert safety_limits(_OK) == SafetyLimits(low_f=59.0, high_f=83.0, low_set=False, high_set=False)

    def test_unset_falls_back_to_the_separate_vacation_temperatures_when_set(self):
        limits = safety_limits({**_OK, "vacation_heat": 52.0, "vacation_cool": 88.0})
        assert (limits.low_f, limits.high_f) == (52.0, 88.0)
        assert not limits.low_set and not limits.high_set

    def test_never_falls_back_to_the_away_temperatures(self):
        limits = safety_limits(_OK)
        assert limits.low_f != _OK["setback_heat"] and limits.high_f != _OK["setback_cool"]

    def test_set_values_win_and_each_side_falls_back_on_its_own(self):
        limits = safety_limits({**_OK, "safety_heat": 50.0})
        assert limits == SafetyLimits(low_f=50.0, high_f=83.0, low_set=True, high_set=False)
        limits = safety_limits({**_OK, "safety_cool": 90.0})
        assert limits == SafetyLimits(low_f=59.0, high_f=90.0, low_set=False, high_set=True)

    @pytest.mark.parametrize("junk", [None, "", True, False, "warm", object(), MagicMock()])
    def test_only_a_real_number_counts_as_set(self, junk):
        limits = safety_limits({**_OK, "safety_heat": junk, "safety_cool": junk})
        assert not limits.low_set and not limits.high_set
        assert clamp_to_safety(40.0, 95.0, {"safety_heat": junk, "safety_cool": junk}) == (40.0, 95.0)

    def test_numeric_text_counts(self):
        assert safety_limits({**_OK, "safety_heat": "50"}).low_f == 50.0


class TestClamp:
    def test_unset_is_a_no_op(self):
        assert clamp_to_safety(40.0, 95.0, _OK) == (40.0, 95.0)

    def test_set_sides_bound_the_band(self):
        config = {**_OK, "safety_heat": 55.0, "safety_cool": 85.0}
        assert clamp_to_safety(50.0, 90.0, config) == (55.0, 85.0)
        assert clamp_to_safety(60.0, 80.0, config) == (60.0, 80.0)  # inside: untouched

    def test_only_the_set_side_moves(self):
        assert clamp_to_safety(50.0, 90.0, {"safety_heat": 55.0}) == (55.0, 90.0)
        assert clamp_to_safety(50.0, 90.0, {"safety_cool": 85.0}) == (50.0, 85.0)

    def test_a_band_never_inverts(self):
        """A band built elsewhere (a pre-cool ceiling) below the lowest safe temperature: the safe edge wins."""
        assert clamp_to_safety(60.0, 63.0, {"safety_heat": 65.0}) == (65.0, 65.0)
        assert clamp_to_safety(78.0, 82.0, {"safety_cool": 76.0}) == (76.0, 76.0)


# ---------------------------------------------------------------------------
# The engine's band
# ---------------------------------------------------------------------------


def _band(config, occupancy, *, day="cold", hvac_mode=None, sleep=False, tou=0.0):
    from custom_components.climate_advisor.comfort_band import select_comfort_band

    return select_comfort_band(
        _classification(day, hvac_mode),
        config,
        occupancy_mode=occupancy,
        in_sleep_window=sleep,
        aggressive_savings=False,
        tou_expansion_f=tou,
    )


class TestSelectComfortBand:
    @pytest.mark.parametrize("occupancy", [OCCUPANCY_HOME, OCCUPANCY_AWAY, OCCUPANCY_VACATION])
    @pytest.mark.parametrize("sleep", [False, True])
    def test_unset_is_byte_identical(self, occupancy, sleep):
        from custom_components.climate_advisor.comfort_band import ComfortBand

        band = _band(_OK, occupancy, sleep=sleep, tou=3.0, hvac_mode="heat")
        assert isinstance(band, ComfortBand)
        assert not band.floor_at_safety and not band.ceiling_at_safety
        assert band == _band({**_OK, "vacation_heat": None}, occupancy, sleep=sleep, tou=3.0, hvac_mode="heat")

    def test_tou_away_widening_stops_at_the_lowest_safe_temperature(self):
        """Away 62 widened by 6 °F for a high-cost period would arm 56 °F; with 59 °F set, 59 °F is armed."""
        plain = _band(_OK, OCCUPANCY_AWAY, hvac_mode="heat", tou=6.0)
        assert plain.floor == 56.0
        band = _band({**_OK, "safety_heat": 59.0}, OCCUPANCY_AWAY, hvac_mode="heat", tou=6.0)
        assert (band.floor, band.ceiling) == (59.0, 80.0)
        assert band.floor_at_safety and not band.ceiling_at_safety
        assert band.context == plain.context == "tou_expansion"  # the label is unchanged

    def test_tou_away_cool_widening_stops_at_the_highest_safe_temperature(self):
        band = _band({**_OK, "safety_cool": 82.0}, OCCUPANCY_AWAY, day="hot", hvac_mode="cool", tou=6.0)
        assert (band.floor, band.ceiling) == (62.0, 82.0)
        assert band.ceiling_at_safety and not band.floor_at_safety

    def test_vacation_band_is_raised_to_the_lowest_safe_temperature(self):
        band = _band({**_OK, "vacation_heat": 50.0, "safety_heat": 55.0}, OCCUPANCY_VACATION)
        assert band.floor == 55.0

    def test_a_safe_temperature_inside_the_band_changes_nothing(self):
        band = _band({**_OK, "safety_heat": 50.0, "safety_cool": 90.0}, OCCUPANCY_HOME)
        assert (band.floor, band.ceiling) == (68.0, 74.0)
        assert not band.floor_at_safety and not band.ceiling_at_safety

    def test_unset_never_uses_the_vacation_fallback_to_clamp(self):
        """Blank: the vacation fallback is a limit for later features, never a band clamp (Away 62 widened stays 56)."""
        assert _band(_OK, OCCUPANCY_AWAY, hvac_mode="heat", tou=6.0).floor == 56.0


class TestClampBandToSafety:
    def test_idempotent_and_keeps_its_flag(self):
        from custom_components.climate_advisor.comfort_band import ComfortBand, clamp_band_to_safety

        config = {"safety_heat": 60.0}
        band = ComfortBand(floor=55.0, ceiling=80.0, active="floor", reason="r", context="away")
        once = clamp_band_to_safety(band, config)
        twice = clamp_band_to_safety(once, config)
        assert once.floor == 60.0 and once.floor_at_safety
        assert twice is once

    def test_unset_returns_the_same_band(self):
        from custom_components.climate_advisor.comfort_band import ComfortBand, clamp_band_to_safety

        band = ComfortBand(floor=55.0, ceiling=80.0, active="floor", reason="r")
        assert clamp_band_to_safety(band, _OK) is band


def _engine(config):
    from custom_components.climate_advisor.automation import AutomationEngine

    def _close(coro):
        coro.close()

    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_close)
    state = MagicMock()
    state.state = "heat"
    state.attributes = {"hvac_modes": ["off", "heat", "cool"], "supported_features": 1}
    hass.states.get.return_value = state
    engine = AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.forecast_home",
        door_window_sensors=[],
        notify_service="notify.notify",
        config={**config, "notify_service": "notify.notify"},
    )
    return engine, hass


def _written(hass) -> list[float]:
    out = []
    for c in hass.services.async_call.await_args_list:
        data = c.args[2] if len(c.args) > 2 else c.kwargs.get("service_data", {})
        if c.args[1] == "set_temperature" and "temperature" in data:
            out.append(float(data["temperature"]))
    return out


class TestTheThermostatIsTold:
    def test_vacation_writes_the_lowest_safe_temperature_not_the_vacation_one(self):
        engine, hass = _engine({**_OK, "vacation_heat": 52.0, "safety_heat": 56.0})
        engine._current_classification = _classification("cold")
        engine.set_occupancy_mode(OCCUPANCY_VACATION)
        asyncio.run(engine.handle_occupancy_vacation())
        written = _written(hass)
        assert 56.0 in written
        assert 52.0 not in written

    def test_without_the_setting_vacation_writes_the_vacation_temperature(self):
        engine, hass = _engine({**_OK, "vacation_heat": 52.0})
        engine._current_classification = _classification("cold")
        engine.set_occupancy_mode(OCCUPANCY_VACATION)
        asyncio.run(engine.handle_occupancy_vacation())
        assert 52.0 in _written(hass)

    def test_the_write_point_clamps_a_band_built_elsewhere(self):
        """``_apply_comfort_band`` keeps a band that never went through select_comfort_band() (a pre-cool or fireplace
        band) inside the limits, and remembers the clamped band for the reactive comfort check."""
        from custom_components.climate_advisor.comfort_band import ComfortBand

        engine, hass = _engine({**_OK, "safety_heat": 60.0})
        engine._current_classification = _classification("cold", "heat")
        band = ComfortBand(floor=55.0, ceiling=80.0, active="floor", reason="test", context="away")
        asyncio.run(engine._apply_comfort_band(band, reason="test"))
        assert _written(hass) == [60.0]
        assert engine._last_comfort_band.floor == 60.0 and engine._last_comfort_band.floor_at_safety

    def test_the_restore_resolver_reads_the_clamped_band(self):
        engine, _hass = _engine({**_OK, "safety_heat": 64.0})
        engine.set_occupancy_mode(OCCUPANCY_AWAY)
        band = engine._resolved_comfort_band(_classification("cold", "heat"))
        assert band.floor == 64.0


class TestSurfaces:
    def test_chart_band_is_clamped(self):
        from custom_components.climate_advisor.target_band import compute_target_band_schedule

        now = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
        config = {**_OK, "vacation_heat": 50.0, "vacation_cool": 90.0, "safety_heat": 55.0, "safety_cool": 86.0}
        rows = compute_target_band_schedule([now], config, "vacation", now)
        assert (rows[0]["lower"], rows[0]["upper"]) == (55.0, 86.0)
        rows = compute_target_band_schedule([now], {**_OK, "vacation_heat": 50.0}, "vacation", now)
        assert rows[0]["lower"] == 50.0  # unset: unchanged

    def test_thresholds_name_the_clamped_edge(self):
        from custom_components.climate_advisor.current_hold import active_thresholds_for

        coord = MagicMock()
        coord.config = {**_OK, "safety_heat": 64.0}
        coord.current_classification = _classification("cold", "heat")
        coord._occupancy_mode = OCCUPANCY_AWAY
        coord.target_band.current_hold = MagicMock(return_value=None)
        coord.automation_engine = None
        out = active_thresholds_for(coord, now=datetime(2026, 1, 5, 12, 0, tzinfo=UTC))
        assert out["heat"] == 64.0 and out.get("heat_at_safety") is True
        assert "cool_at_safety" not in out
        coord.config = dict(_OK)
        out = active_thresholds_for(coord, now=datetime(2026, 1, 5, 12, 0, tzinfo=UTC))
        assert out["heat"] == 62.0 and "heat_at_safety" not in out

    def test_threshold_sensor_attribute(self):
        from custom_components.climate_advisor.sensor import ClimateAdvisorHeatThresholdSensor

        sensor = object.__new__(ClimateAdvisorHeatThresholdSensor)
        sensor._thresholds = lambda: {"heat": 64.0, "cool": 80.0, "context": "away", "provisional": False}
        assert "at_safety_limit" not in sensor.extra_state_attributes
        sensor._thresholds = lambda: {
            "heat": 64.0,
            "cool": 80.0,
            "context": "away",
            "provisional": False,
            "heat_at_safety": True,
        }
        assert sensor.extra_state_attributes["at_safety_limit"] is True


# ---------------------------------------------------------------------------
# Validation: two hard errors, three warnings, the thermostat-limit warning
# ---------------------------------------------------------------------------


class TestValidation:
    def test_coherent_limits_raise_nothing(self):
        values = {**_OK, "safety_heat": 50.0, "safety_cool": 88.0}
        assert safety_limit_errors(values) == {}
        assert setpoint_combination_findings(values) == {}

    def test_lowest_at_or_above_a_cooling_temperature_is_refused(self):
        assert safety_limit_errors({**_OK, "safety_heat": 74.0}) == {"safety_heat": ERROR_SAFETY_HEAT_NOT_BELOW_COOL}
        assert safety_limit_errors({**_OK, "safety_heat": 73.0}) == {}

    def test_highest_at_or_below_a_heating_temperature_is_refused(self):
        assert safety_limit_errors({**_OK, "safety_cool": 68.0}) == {"safety_cool": ERROR_SAFETY_COOL_NOT_ABOVE_HEAT}
        assert safety_limit_errors({**_OK, "safety_cool": 69.0}) == {}

    def test_the_pair_itself_must_not_cross(self):
        found = safety_limit_errors({"safety_heat": 70.0, "safety_cool": 70.0})
        assert found == {"safety_heat": ERROR_SAFETY_HEAT_NOT_BELOW_COOL}

    def test_a_blank_vacation_side_counts_as_in_force(self):
        """Away cool 80 -> vacation cool in force 83; a lowest safe temperature of 83 is refused through it."""
        assert safety_limit_errors({"setback_cool": 80.0, "safety_heat": 83.0}) == {
            "safety_heat": ERROR_SAFETY_HEAT_NOT_BELOW_COOL
        }

    def test_overriding_a_heating_temperature_warns(self):
        # vacation heat in force is 59 (away 62 - 3): a lowest safe temperature of 60 overrides it.
        assert setpoint_combination_findings({**_OK, "safety_heat": 60.0}) == {
            "safety_heat": WARN_SAFETY_HEAT_ABOVE_HEAT
        }
        assert setpoint_combination_findings({**_OK, "safety_heat": 59.0}) == {}  # equal is silent

    def test_overriding_a_cooling_temperature_warns(self):
        assert setpoint_combination_findings({**_OK, "safety_cool": 82.0}) == {
            "safety_cool": WARN_SAFETY_COOL_BELOW_COOL
        }
        assert setpoint_combination_findings({**_OK, "safety_cool": 83.0}) == {}

    def test_freeze_warning(self):
        values = {**_OK, "vacation_heat": 46.0, "safety_heat": 44.0}
        assert setpoint_combination_findings(values) == {"safety_heat": WARN_SAFETY_HEAT_FREEZE}

    def test_side_warnings_follow_the_thermostat(self):
        values = {**_OK, "safety_heat": 60.0, "safety_cool": 82.0}
        assert setpoint_combination_findings(values, supports_heat=False) == {
            "safety_cool": WARN_SAFETY_COOL_BELOW_COOL
        }
        assert setpoint_combination_findings(values, supports_cool=False) == {
            "safety_heat": WARN_SAFETY_HEAT_ABOVE_HEAT
        }

    def test_outside_the_thermostat_limits(self):
        values = {**_OK, "safety_heat": 41.0}
        found = setpoint_combination_findings(values, thermostat_min_f=45.0)
        assert found["safety_heat"] == WARN_OUTSIDE_THERMOSTAT  # ranks above the freeze advisory

    def test_every_new_key_has_a_priority(self):
        for key in (WARN_SAFETY_HEAT_ABOVE_HEAT, WARN_SAFETY_COOL_BELOW_COOL, WARN_SAFETY_HEAT_FREEZE):
            assert key in sc.WARNING_PRIORITY


# ---------------------------------------------------------------------------
# Live apply: saved like the temperatures, no reload, no entity
# ---------------------------------------------------------------------------


class TestLiveApply:
    def test_changes_cover_the_keys_and_a_missing_key_is_a_clear(self):
        from custom_components.climate_advisor.temperature_settings import changes

        assert changes(_OK, {**_OK, "safety_heat": 55.0}) == {"safety_heat": (None, 55.0)}
        assert changes({**_OK, "safety_cool": 88.0}, dict(_OK)) == {"safety_cool": (88.0, None)}
        assert changes({**_OK, "safety_heat": 55.0}, {**_OK, "safety_heat": 55.0}) == {}

    def test_no_new_entity(self):
        from custom_components.climate_advisor.temperature_settings import TEMPERATURE_SETTING_KEYS

        assert "safety_heat" not in TEMPERATURE_SETTING_KEYS and "safety_cool" not in TEMPERATURE_SETTING_KEYS

    def test_a_save_of_only_them_needs_no_reload(self):
        from custom_components.climate_advisor import config_flow as cf

        assert {"safety_heat", "safety_cool"} <= cf.LIVE_SETTING_KEYS
        hass = MagicMock()
        entry = MagicMock()
        entry.data = dict(_OK)
        entry.entry_id = "e1"
        created = MagicMock()
        orig = cf.ir.async_create_issue
        cf.ir.async_create_issue = created
        try:
            cf.commit_zone_settings(hass, entry, {**_OK, "safety_heat": 55.0})
        finally:
            cf.ir.async_create_issue = orig
        created.assert_not_called()

    def test_the_running_zone_takes_them_at_once(self):
        from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator

        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.config = dict(_OK)
        coord._entry_id = "e1"
        coord._spawn = MagicMock(side_effect=lambda coro: coro.close())
        coord.async_request_refresh = MagicMock(return_value=MagicMock())
        coord.async_update_listeners = MagicMock()
        coord._zone_log_id = MagicMock(return_value="z")
        coord.apply_temperature_settings = types.MethodType(ClimateAdvisorCoordinator.apply_temperature_settings, coord)
        coord._spawn = MagicMock()
        assert coord.apply_temperature_settings({**_OK, "safety_heat": 55.0}) is True
        assert coord.config["safety_heat"] == 55.0
        coord._spawn.assert_called_once()  # the plan is re-run now
        assert coord.apply_temperature_settings(dict(_OK)) is True  # cleared in Configure
        assert "safety_heat" not in coord.config


# ---------------------------------------------------------------------------
# The REAL options setpoints step
# ---------------------------------------------------------------------------

_ENTRY = {
    "weather_entity": "weather.forecast_home",
    "climate_entity": "climate.living_room",
    "notify_service": "notify.notify",
    "temp_unit": "fahrenheit",
    **_OK,
}


def _climate_state():
    state = MagicMock()
    state.attributes = {"hvac_modes": ["off", "heat", "cool"]}
    return state


def _options_flow(entry: dict):
    from custom_components.climate_advisor.config_flow import ClimateAdvisorOptionsFlow

    flow = object.__new__(ClimateAdvisorOptionsFlow)
    flow._updates, flow._removed, flow._editing_schedule_id = {}, set(), None
    flow._setpoints_acknowledged = {}
    entry_obj = MagicMock()
    entry_obj.data = dict(entry)
    entry_obj.entry_id = "e1"
    flow.config_entry = entry_obj
    captured: dict = {}

    def _update(e, data):
        captured["data"] = data
        e.data = data

    hass = MagicMock()
    hass.config_entries.async_update_entry = MagicMock(side_effect=_update)
    hass.states.get = MagicMock(return_value=_climate_state())
    hass.config.units.temperature_unit = "°F"
    flow.hass = hass
    flow.async_step_init = AsyncMock(return_value={"type": "menu", "step_id": "init"})
    return flow, captured


def _defaults(result) -> dict:
    import voluptuous as vol

    out = {}
    for k in result["data_schema"].schema:
        if k.default is not vol.UNDEFINED:
            out[str(k)] = k.default()
        elif isinstance(getattr(k, "description", None), dict):
            out[str(k)] = k.description.get("suggested_value")
    return out


class TestOptionsSetpointsStep:
    def test_fields_offered_blank_right_after_vacation(self):
        flow, _captured = _options_flow(_ENTRY)
        result = asyncio.run(flow.async_step_setpoints(None))
        keys = [str(k) for k in result["data_schema"].schema]
        assert keys.index("safety_heat") == keys.index("vacation_cool") + 1
        assert keys.index("safety_cool") == keys.index("safety_heat") + 1
        shown = _defaults(result)
        assert shown["safety_heat"] is None and shown["safety_cool"] is None

    def test_save_show_and_clear(self):
        flow, captured = _options_flow(_ENTRY)
        result = asyncio.run(flow.async_step_setpoints({**_OK, "safety_heat": 50.0, "safety_cool": 88.0}))
        assert result["step_id"] == "init", result.get("errors")
        assert (captured["data"]["safety_heat"], captured["data"]["safety_cool"]) == (50.0, 88.0)

        flow2, captured2 = _options_flow(captured["data"])
        shown = _defaults(asyncio.run(flow2.async_step_setpoints(None)))
        assert (shown["safety_heat"], shown["safety_cool"]) == (50.0, 88.0)
        asyncio.run(flow2.async_step_setpoints(dict(_OK)))  # both left blank
        assert "safety_heat" not in captured2["data"] and "safety_cool" not in captured2["data"]

    def test_a_crossing_limit_is_refused_every_time(self):
        flow, captured = _options_flow(_ENTRY)
        user = {**_OK, "safety_heat": 75.0}
        for _ in range(2):  # a hard error, not a warning: the resubmit is refused too
            result = asyncio.run(flow.async_step_setpoints(dict(user)))
            assert result["errors"] == {"safety_heat": ERROR_SAFETY_HEAT_NOT_BELOW_COOL}
        assert "data" not in captured

    def test_a_warning_saves_on_the_identical_resubmit(self):
        flow, captured = _options_flow(_ENTRY)
        user = {**_OK, "safety_heat": 60.0}
        first = asyncio.run(flow.async_step_setpoints(dict(user)))
        assert first["errors"] == {"safety_heat": WARN_SAFETY_HEAT_ABOVE_HEAT}
        assert "data" not in captured
        second = asyncio.run(flow.async_step_setpoints(dict(user)))
        assert second["step_id"] == "init"
        assert captured["data"]["safety_heat"] == 60.0

    def test_celsius_is_converted_and_a_resave_does_not_drift(self):
        from custom_components.climate_advisor.temperature import CELSIUS, to_fahrenheit

        entry = {**_ENTRY, "temp_unit": "celsius", "safety_heat": 50.0, "safety_cool": 89.0}
        flow, captured = _options_flow(entry)
        shown = _defaults(asyncio.run(flow.async_step_setpoints(None)))
        assert shown["safety_heat"] == pytest.approx(10.0)
        asyncio.run(flow.async_step_setpoints({k: v for k, v in shown.items() if v is not None}))
        assert captured["data"]["safety_heat"] == 50.0 and captured["data"]["safety_cool"] == 89.0
        flow2, captured2 = _options_flow(captured["data"])
        asyncio.run(
            flow2.async_step_setpoints({**{k: v for k, v in shown.items() if v is not None}, "safety_heat": 12.0})
        )
        assert captured2["data"]["safety_heat"] == pytest.approx(to_fahrenheit(12.0, CELSIUS))
