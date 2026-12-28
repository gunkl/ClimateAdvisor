"""Real-HA tests for the example "Thermostat that does not report heating" (docs/configuration-options.md).

Occupant story: a Daikin tells Home Assistant only that it is set to Heat, so Climate Advisor shows no runtime and
learns nothing. The person pastes the documentation's YAML; the new thermostat says when the compressor really heats,
passes their changes on, and never claims "idle" while the frequency sensor is gone. The YAML is read from the
published page.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from homeassistant.components.climate import HVACMode
from homeassistant.core import CoreState, State, callback
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from custom_components.climate_advisor import guide_examples as ge

DOC = Path(__file__).resolve().parent.parent / "docs" / "configuration-options.md"
REAL, HZ = "climate.your_heat_pump", "sensor.your_compressor_frequency"
NEW, OUTPUT = "climate.reporting_heat_pump", "sensor.compressor_output"
# a real climate entity's attribute holds HVACMode members, not plain text
MODES = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL, HVACMode.DRY, HVACMode.HEAT_COOL]


def _section() -> str:
    return DOC.read_text(encoding="utf-8").split("### Thermostat that does not report heating\n")[1].split("\n### ")[0]


def _published() -> str:
    (text,) = re.findall(r"^```yaml\n(.*?)^```", _section(), re.M | re.S)
    assert text == ge.render(ge.GUIDE_EXAMPLES["heating_feedback"][0], {}, "fahrenheit")
    return text


def _real(hass, mode: str, **attrs: Any) -> None:
    hass.states.async_set(
        REAL,
        mode,
        {"hvac_modes": MODES, "current_temperature": 66, "temperature": 68, "min_temp": 61, "max_temp": 86, **attrs},
    )


async def _load(hass, text: str | None = None) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert await async_setup_component(hass, "template", yaml.safe_load(text or _published()))
    await hass.async_block_till_done()


async def _action(hass, mode: str, hz: str) -> Any:
    _real(hass, mode)
    hass.states.async_set(HZ, hz, {"unit_of_measurement": "Hz"})
    await hass.async_block_till_done()
    state = hass.states.get(NEW)
    assert state.state == mode
    return state.attributes.get("hvac_action")


async def test_it_reports_what_the_compressor_does(hass, caplog) -> None:
    _real(hass, "heat")
    hass.states.async_set(HZ, "0")
    await _load(hass)
    for mode, hz, wanted in (
        ("heat", "45", "heating"),
        ("heat", "0", "idle"),
        ("heat", "0.0", "idle"),
        ("cool", "30", "cooling"),
        ("dry", "20", "drying"),
        ("heat_cool", "45", None),  # the mode does not say which: nothing is claimed
        ("heat_cool", "0", "idle"),
        ("off", "0", "off"),
        ("off", "12", "off"),
        ("off", "unavailable", "off"),
        ("heat", "45", "heating"),
        ("heat", "unavailable", None),  # never "idle", and no stale "heating"
        ("heat", "unknown", None),
        ("heat", "45", "heating"),
    ):
        assert await _action(hass, mode, hz) == wanted, (mode, hz)
    hass.states.async_remove(HZ)
    await hass.async_block_till_done()
    assert hass.states.get(NEW).state == "heat" and "hvac_action" not in hass.states.get(NEW).attributes
    errors = [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR") and "template" in r.name]
    assert not errors


async def test_mode_and_temperature_pass_both_ways(hass) -> None:
    _real(hass, "heat")
    hass.states.async_set(HZ, "40")
    await _load(hass)
    state = hass.states.get(NEW)
    assert state.attributes["hvac_modes"] == [m.value for m in MODES]
    assert (state.attributes["current_temperature"], state.attributes["temperature"]) == (66, 68)
    assert (state.attributes["min_temp"], state.attributes["max_temp"]) == (61, 86)

    _real(hass, "cool", temperature=75, current_temperature=77)  # somebody uses the remote
    await hass.async_block_till_done()
    state = hass.states.get(NEW)
    assert state.state == "cool"
    assert (state.attributes["current_temperature"], state.attributes["temperature"]) == (77, 75)

    # climate itself is the real integration here: record what reaches the real thermostat instead of mocking it
    sent: list[tuple[str, dict[str, Any]]] = []

    @callback  # without it the listener runs in threads, and two calls can be recorded in the wrong order
    def _record(event) -> None:
        data = event.data["service_data"]
        if event.data["domain"] == "climate" and data.get("entity_id") in (REAL, [REAL]):
            sent.append((event.data["service"], {k: v for k, v in data.items() if k != "entity_id"}))

    hass.bus.async_listen("call_service", _record)

    async def call(service: str, **data: Any) -> None:
        sent.clear()
        await hass.services.async_call("climate", service, {"entity_id": NEW, **data}, blocking=True)
        await hass.async_block_till_done()

    await call("set_temperature", temperature=70)
    assert sent == [("set_temperature", {"temperature": 70})]
    await call("set_hvac_mode", hvac_mode="off")
    assert sent == [("set_hvac_mode", {"hvac_mode": "off"})]
    await call("set_temperature", temperature=71, hvac_mode="heat")
    assert sent == [("set_hvac_mode", {"hvac_mode": "heat"}), ("set_temperature", {"temperature": 71})]
    assert hass.states.get(NEW).state == "cool"  # it shows what the real one does, not what was asked


async def test_after_a_restart_nothing_old_is_claimed(hass) -> None:
    """It was heating when Home Assistant stopped; the heat pump and its sensor come back later."""
    saved = {
        "hvac_action": "heating", "hvac_mode": "heat", "hvac_modes": ["off", "heat"], "current_temperature": 60.0,
        "target_temperature": 64.0, "target_temperature_high": None, "target_temperature_low": None,
        "current_humidity": None, "target_humidity": None, "fan_mode": None, "fan_modes": None, "preset_mode": None,
        "preset_modes": None, "swing_mode": None, "swing_modes": None, "swing_horizontal_mode": None,
        "swing_horizontal_modes": None,
    }  # fmt: skip
    mock_restore_cache_with_extra_data(hass, ((State(NEW, "heat", {"hvac_action": "heating"}), saved),))
    hass.set_state(CoreState.starting)
    await _load(hass)
    hass.set_state(CoreState.running)
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    assert hass.states.get(NEW).state == "unavailable"
    assert hass.states.get(OUTPUT).state == "unavailable"

    assert await _action(hass, "heat", "unavailable") is None
    assert hass.states.get(NEW).attributes["temperature"] == 68
    assert hass.states.get(OUTPUT).state == "unavailable"
    assert await _action(hass, "heat", "50") == "heating"

    _real(hass, "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(NEW).state == "unavailable"
    assert await _action(hass, "heat", "0") == "idle"


async def test_the_frequency_becomes_a_percentage(hass) -> None:
    _real(hass, "heat")
    hass.states.async_set(HZ, "25")
    text = _published()
    assert "maximum_hz = 100 " in text
    await _load(hass, text.replace("maximum_hz = 100 ", "maximum_hz = 80 "))
    for hz, wanted in (("25", 31), ("0", 0), ("40", 50), ("80", 100), ("95", 100), ("unavailable", None), ("8", 10)):
        hass.states.async_set(HZ, hz)
        await hass.async_block_till_done()
        state = hass.states.get(OUTPUT)
        assert state.state == "unavailable" if wanted is None else float(state.state) == wanted, hz
    assert state.attributes["unit_of_measurement"] == "%"


async def test_the_defrost_lines_from_the_documentation(hass) -> None:
    (lines,) = re.findall(r"```jinja\n(.*?)  ```", _section(), re.S)
    before = "          {% elif not is_number"
    text = _published()
    assert text.count(before) == 1
    text = text.replace(before, "".join(f"        {line}\n" for line in lines.splitlines()) + before)
    _real(hass, "heat")
    hass.states.async_set("binary_sensor.your_defrost_sensor", "off")
    hass.states.async_set(HZ, "45")
    await _load(hass, text)
    assert hass.states.get(NEW).attributes["hvac_action"] == "heating"
    hass.states.async_set("binary_sensor.your_defrost_sensor", "on")
    await hass.async_block_till_done()
    assert hass.states.get(NEW).attributes["hvac_action"] == "defrosting"


@pytest.mark.house
async def test_climate_advisor_counts_the_runs_and_controls_the_real_thermostat(make_house) -> None:
    """The whole chain, on a simulated thermostat whose own hvac_action the example never reads."""
    house_thermostat = "climate.house_thermostat"

    async def add_example(house) -> None:
        house.hass.states.async_set(HZ, "0")
        text = _published().replace(REAL, house_thermostat).replace(": 61\n", ": 45\n").replace(": 86\n", ": 95\n")
        assert await async_setup_component(house.hass, "template", yaml.safe_load(text))
        await house.hass.async_block_till_done()

    house = await make_house(
        units="us",
        profile="scripted",
        start=datetime(2026, 1, 15, 14, 0, tzinfo=UTC),
        initial_indoor_f=70.0,
        outdoor_f=35.0,
        high_f=40.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        before_ca_setup=add_example,
        ca_config={"climate_entity": NEW, "heating_output_entity": OUTPUT},
    )
    assert [c for c in house.calls if c.domain == "climate" and c.entity_id == house_thermostat]
    assert house.thermostat.mode == "heat" == house.hass.states.get(NEW).state
    assert house.thermostat.setpoint_f == house.hass.states.get(NEW).attributes["temperature"]

    async def hours_after(hz: str, minutes: int) -> float:
        house.hass.states.async_set(HZ, hz)
        await house.advance(minutes=minutes)
        state = house.sensor("heating_runtime_today").state
        return 0.0 if state == "unknown" else float(state)  # unknown until the thermostat has reported a run

    assert await hours_after("0", 10) == 0
    heated = await hours_after("50", 30)
    assert heated == pytest.approx(0.5, abs=0.02)
    rows = house.coordinator._chart_log.raw_entries()
    assert [r["heat_out"] for r in rows if "heat_out" in r][-1] == 0.5
    assert await hours_after("unavailable", 30) == pytest.approx(heated, abs=0.02)  # not counted
    assert house.coordinator._thermostat_has_reported_runs()
