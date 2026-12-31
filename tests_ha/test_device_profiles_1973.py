"""Real-HA tier of the device profiles (Issue #1973): the dev thermostat and the fan fake behave as each profile says.

Occupant view: real thermostats and fans misbehave in ways an ideal fake does not.
``build_house(device_profiles=[...])`` asks for one by name (``tools/sim_harness/device_profiles.py``); each test here
pins that the real-HA fake really does it, and, where a historical issue exists, that Climate Advisor handles it end
to end:

* ``sensi_like`` / ``mode_kwarg_ignored`` / ``rejects_setpoint_while_off`` (#1048): HA-core and Sensi style.
* ``setpoint_quantized`` + ``native_celsius`` (#1973): the device rounds what it is written, in its own unit.
* ``setpoint_readback_drift`` + ``cloud_late_echo`` (#1397, #1232): 18.0 C then 17.9 C, no Context.
* ``rejects_out_of_range`` (#1367): Home Assistant refuses a setpoint outside min_temp / max_temp.
* ``fan_vocab_auto_low`` (#1566): a Honeywell T6 Pro's "Auto low" / "Low" / "Circulation".
* ``no_hvac_action`` (#1416, #1310): no ``hvac_action`` attribute at all.
* ``whf_ignores_off`` (#1200, #1057) and ``whf_state_lag`` (#1215): the whole-house fan fake.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from tools.sim_harness.device_profiles import UnknownProfileError

pytestmark = pytest.mark.house

SIM_DOMAIN = "ca_dev_thermostat_sim"
_HOUSE = {
    "contacts": [],
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 1, 15, 2, 0, tzinfo=UTC),
    "initial_indoor_f": 64.0,
    "outdoor_f": 30.0,
    "high_f": 38.0,
    "low_f": 22.0,
}
_CA_CONFIG = {"fan_min_runtime_per_hour": 0, "manual_grace_seconds": 1800, "override_confirm_seconds": 600}


def _sim(house):
    return house.hass.data[SIM_DOMAIN][house.sim_entry.entry_id]["thermostat_entity"]


async def _call(house, service: str, data: dict, domain: str = "climate"):
    await house.hass.services.async_call(domain, service, data, blocking=True)
    await house._drain()


def _state(house):
    return house.hass.states.get(_sim(house).entity_id)


def _force_mode(house, mode: str) -> None:
    """The thermostat is in ``mode`` right now (Climate Advisor's own start-up commands moved it): no service call."""
    sim = _sim(house)
    sim._hvac_mode = type(sim._hvac_mode)(mode)
    sim.async_write_ha_state()


def _overrides(house) -> int:
    return house.coordinator.day_record.record.manual_overrides


async def test_an_unknown_profile_fails_before_anything_is_built(make_house) -> None:
    with pytest.raises(UnknownProfileError):
        await make_house(device_profiles=["no_such_device"], **_HOUSE)


async def test_profiles_compose_into_the_sim(make_house) -> None:
    house = await make_house(
        device_profiles=["cloud_late_echo", "setpoint_readback_drift", "no_hvac_action"], ca_config=_CA_CONFIG, **_HOUSE
    )
    sim = _sim(house)
    assert sim._echo_delay_s == 90.0 and sim._setpoint_drift == (-0.1, 31.0)
    assert "hvac_action" not in _state(house).attributes  # #1416, #1310


# ------------------------------------------------------------------------------------------------ Sensi-like (#1048)
async def test_sensi_like_ignores_the_mode_kwarg_and_refuses_a_setpoint_while_off(make_house) -> None:
    house = await make_house(device_profiles=["sensi_like"], initial_hvac_mode="off", ca_config=_CA_CONFIG, **_HOUSE)
    await house.advance(seconds=420)
    _force_mode(house, "off")
    with pytest.raises(HomeAssistantError):
        await house.hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": _sim(house).entity_id, "temperature": 70, "hvac_mode": "heat"},
            blocking=True,
        )
    assert _state(house).state == "off"


async def test_mode_kwarg_ignored_alone_keeps_the_mode_and_takes_the_setpoint(make_house) -> None:
    house = await make_house(
        device_profiles=["mode_kwarg_ignored"], initial_hvac_mode="cool", ca_config=_CA_CONFIG, **_HOUSE
    )
    _force_mode(house, "cool")
    await _call(house, "set_temperature", {"entity_id": _sim(house).entity_id, "temperature": 71, "hvac_mode": "heat"})
    state = _state(house)
    assert state.state == "cool" and float(state.attributes["temperature"]) == 71.0


async def test_climate_advisor_turns_a_sensi_like_thermostat_on_with_an_explicit_mode_switch_1048(make_house) -> None:
    house = await make_house(device_profiles=["sensi_like"], initial_hvac_mode="off", ca_config=_CA_CONFIG, **_HOUSE)
    await house.advance(seconds=420)
    await house.coordinator.automation_engine._set_temperature(70.0, reason="test write", mode="heat")
    await house._drain()
    await house.advance(seconds=30)
    state = _state(house)
    assert state.state == "heat", "#1048: the thermostat was never switched on"
    assert float(state.attributes["temperature"]) == pytest.approx(70.0)


async def test_a_cloud_thermostat_reports_a_mode_late_1246(make_house) -> None:
    house = await make_house(device_profiles=["cloud_late_mode_echo"], initial_hvac_mode="off", **_HOUSE)
    await _call(house, "set_hvac_mode", {"entity_id": _sim(house).entity_id, "hvac_mode": "heat"})
    assert _state(house).state == "off", "the mode is reported 90 s after the command"
    await house.advance(seconds=100)
    assert _state(house).state == "heat"


async def test_rejects_setpoint_while_off_alone_takes_it_when_on(make_house) -> None:
    house = await make_house(device_profiles=["rejects_setpoint_while_off"], initial_hvac_mode="off", **_HOUSE)
    sim = _sim(house)
    _force_mode(house, "off")
    with pytest.raises(HomeAssistantError):
        await house.hass.services.async_call(
            "climate", "set_temperature", {"entity_id": sim.entity_id, "temperature": 70}, blocking=True
        )
    await _call(house, "set_hvac_mode", {"entity_id": sim.entity_id, "hvac_mode": "heat"})
    await _call(house, "set_temperature", {"entity_id": sim.entity_id, "temperature": 70, "hvac_mode": "cool"})
    state = _state(house)
    assert float(state.attributes["temperature"]) == 70.0 and state.state == "cool"  # the mode kwarg is honoured


# --------------------------------------------------------------------------------- quantized / native Celsius setpoint
async def test_a_quantized_celsius_thermostat_reports_the_rounded_setpoint(make_house) -> None:
    house = await make_house(units="metric", device_profiles=["setpoint_quantized", "native_celsius"], **_HOUSE)
    assert _sim(house)._attr_target_temperature_step == 0.5
    await _call(house, "set_temperature", {"entity_id": _sim(house).entity_id, "temperature": 21.7})
    assert float(_state(house).attributes["temperature"]) == pytest.approx(21.5)


async def test_a_fahrenheit_install_with_a_celsius_thermostat_hits_the_devices_own_step(make_house) -> None:
    """HA converts 71 F to 21.67 C, the device keeps 21.5 C (70.7 F); HA's whole-degree display still says 71."""
    house = await make_house(units="us", device_profiles=["setpoint_quantized", "native_celsius"], **_HOUSE)
    sim = _sim(house)
    await _call(house, "set_temperature", {"entity_id": sim.entity_id, "temperature": 71})
    assert sim.target_temperature == pytest.approx(21.5)
    assert sim._target_temp == pytest.approx(70.7)
    assert float(_state(house).attributes["temperature"]) == 71.0


async def test_climate_advisor_does_not_read_a_rounded_setpoint_as_the_occupant(make_house) -> None:
    """CA writes 18.3 C, the thermostat holds 18.5 C: within the 0.5 F tolerance, so no override and no grace."""
    house = await make_house(
        units="metric",
        device_profiles=["setpoint_quantized", "native_celsius"],
        initial_hvac_mode="heat",
        ca_config=dict(_CA_CONFIG),
        **_HOUSE,
    )
    await house.advance(seconds=420)
    engine = house.coordinator.automation_engine
    await engine._set_temperature(64.94, reason="test write", mode="heat")  # 18.3 C
    await house._drain()
    await house.advance(seconds=30)
    assert float(_state(house).attributes["temperature"]) == pytest.approx(18.5)
    await house.advance(minutes=45)
    assert _overrides(house) == 0
    assert not engine._manual_override_active and not engine._override_confirm_pending


# ------------------------------------------------------------------------ setpoint read-back drift, late echo (#1397)
async def test_a_drifting_thermostat_is_not_the_occupant_1397_1232(make_house) -> None:
    house = await make_house(
        units="metric",
        device_profiles=["cloud_late_echo", "setpoint_readback_drift"],
        initial_hvac_mode="heat",
        ca_config=dict(_CA_CONFIG),
        **_HOUSE,
    )
    await house.advance(seconds=420)
    engine = house.coordinator.automation_engine
    await engine._set_temperature(64.4, reason="test write", mode="heat")  # 18.0 C
    await house._drain()
    await house.advance(seconds=100)  # the 90 s echo, then the 0.1 drift 31 s after it
    await house.advance(seconds=40)
    assert float(_state(house).attributes["temperature"]) == pytest.approx(17.9)
    await house.advance(minutes=45)
    assert _overrides(house) == 0, "#1397: the thermostat's own 0.1 C drift was counted as the occupant"
    assert not engine._manual_override_active


# ------------------------------------------------------------------------------------- out-of-range limits (#1367)
async def test_home_assistant_refuses_a_setpoint_outside_the_advertised_limits_1367(make_house) -> None:
    house = await make_house(device_profiles=["rejects_out_of_range"], **_HOUSE)
    attrs = _state(house).attributes
    assert (attrs["min_temp"], attrs["max_temp"]) == (55.0, 85.0)
    with pytest.raises(ServiceValidationError):
        await house.hass.services.async_call(
            "climate", "set_temperature", {"entity_id": _sim(house).entity_id, "temperature": 50}, blocking=True
        )


async def test_climate_advisor_fits_the_setpoint_to_the_limit_1367(make_house) -> None:
    house = await make_house(
        device_profiles=["rejects_out_of_range"], initial_hvac_mode="heat", ca_config=dict(_CA_CONFIG), **_HOUSE
    )
    await house.advance(seconds=420)
    await house.coordinator.automation_engine._set_temperature(50.0, reason="away setback", mode="heat")
    await house._drain()
    assert float(_state(house).attributes["temperature"]) == 55.0


# ---------------------------------------------------------------------------------------- fan vocabulary (#1566)
async def test_a_t6_style_thermostat_only_accepts_its_own_fan_modes_1566(make_house) -> None:
    house = await make_house(
        device_profiles=["fan_vocab_auto_low"], fan="hvac_fan", ca_config=dict(_CA_CONFIG), **_HOUSE
    )
    sim = _sim(house)
    assert _state(house).attributes["fan_modes"] == ["Auto low", "Low", "Circulation"]
    assert _state(house).attributes["fan_mode"] == "Auto low"
    with pytest.raises(ServiceValidationError):
        await house.hass.services.async_call(
            "climate", "set_fan_mode", {"entity_id": sim.entity_id, "fan_mode": "on"}, blocking=True
        )
    await _call(house, "set_fan_mode", {"entity_id": sim.entity_id, "fan_mode": "Low"})
    assert _state(house).attributes["fan_mode"] == "Low"


async def test_a_speed_tier_vocabulary_has_no_on_mode(make_house) -> None:
    house = await make_house(device_profiles=["fan_vocab_speed_tiers"], fan="hvac_fan", **_HOUSE)
    assert _state(house).attributes["fan_modes"] == ["auto", "low", "medium", "high"]
    with pytest.raises(ServiceValidationError):
        await house.hass.services.async_call(
            "climate", "set_fan_mode", {"entity_id": _sim(house).entity_id, "fan_mode": "on"}, blocking=True
        )


async def test_climate_advisor_runs_the_blower_with_the_vendors_on_value_1566(make_house) -> None:
    house = await make_house(
        device_profiles=["fan_vocab_auto_low"],
        fan="hvac_fan",
        initial_hvac_mode="heat",
        ca_config=dict(_CA_CONFIG),
        **_HOUSE,
    )
    await house.advance(seconds=420)
    await house.coordinator.automation_engine.fan_owner.activate(reason="test")
    await house._drain()
    assert _state(house).attributes["fan_mode"] == "Low", "CA sent a literal 'on' the thermostat does not offer"


# ------------------------------------------------------------------------------------ whole-house fan (#1200, #1215)
async def test_a_fan_that_ignores_off_stays_on_1200(make_house) -> None:
    house = await make_house(fan="whf", device_profiles=["whf_ignores_off"], **_HOUSE)
    fan = house.fan
    await _call(house, "turn_on", {"entity_id": fan.command_entity}, domain="fan")
    assert fan.is_on
    await _call(house, "turn_off", {"entity_id": fan.command_entity}, domain="fan")
    assert fan.is_on and "turn_off" in fan.ignored_commands
    fan.press(False)  # only the occupant at the wall switch turns it off
    assert not fan.is_on


async def test_a_lagged_fan_reads_its_power_late_1215(make_house) -> None:
    house = await make_house(fan="whf_dual", device_profiles=["whf_state_lag"], **_HOUSE)
    fan = house.fan
    for entity in (fan.command_entity, fan.state_entity):  # start from a stopped fan, whatever CA did at start-up
        house.hass.states.async_set(entity, "off")
    fan._cancel_pending()
    await house.hass.services.async_call("fan", "turn_on", {"entity_id": fan.command_entity}, blocking=True)
    assert house.hass.states.get(fan.command_entity).state == "on"
    assert not fan.is_on, "the power reading lags the command"
    await house.advance(seconds=6)
    assert fan.is_on


async def test_whole_house_fan_profiles_need_a_whole_house_fan(make_house) -> None:
    with pytest.raises(ValueError, match="whole-house fan"):
        await make_house(fan="hvac_fan", device_profiles=["whf_ignores_off"], **_HOUSE)
