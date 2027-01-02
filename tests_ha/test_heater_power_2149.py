"""Issue #2149 (alpha): an electric heater's power sensor on the real coordinator.

Occupant view: with the smart plug's power sensor as Heating Output, the chart rows keep the watts whatever unit the
plug uses, and minutes after the heater is turned from medium to high the plans count on the faster heater, also after a
restart. Without the setting nothing is recorded and nothing is scaled.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor.prediction_engines import ENGINES, control_model
from tests_ha.test_unload_cleanup import _seed_entry, _setup_zone

PLUG = "sensor.heater_power"


def _learned(coordinator, ref_w: float) -> dict:
    """A usable Standard model learned at ``ref_w`` watts, saved as the nightly fit saves it."""
    correction = p4.V4ForecastCorrection((0.0,) * 24, 6.0)
    model = p4.to_dict(p4._default_model("_ca", ["_ca"], "2026-01-05", p4.thermostat_default(), correction, {}))
    model["confidence"] = "ok"
    model["fit"] = {"modes": {"heat": {"grade": "ok"}}, "heat_ref_w": ref_w, "heat_top_w": ref_w}
    coordinator.v4.store.v4_model = model
    return model


async def test_the_plan_follows_the_heater_setting(hass: HomeAssistant, tmp_path, freezer) -> None:
    climate_id = _seed_entry()["data"]["climate_entity"]
    entry = await _setup_zone(hass, tmp_path)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "heating_output_entity": PLUG})
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.config["heating_output_entity"] = PLUG

    async def _minutes(count: int, power: str, unit: str = "W", action: str = "heating") -> list[dict]:
        log = entry.runtime_data.chart.log
        before = log.entry_count
        attrs = dict(hass.states.get(climate_id).attributes)
        hass.states.async_set(PLUG, power, {"unit_of_measurement": unit, "device_class": "power"})
        hass.states.async_set(climate_id, "heat", {**attrs, "hvac_action": action})
        await hass.async_block_till_done()
        for _ in range(count // 5):
            freezer.tick(timedelta(minutes=5))
            entry.runtime_data._async_thermal_sample_tick(dt_util.utcnow())
            await hass.async_block_till_done()
        return [r for r in log.raw_entries()[before:] if r.get("event") == "heating_output_change"]

    def _heat_rate() -> float:
        now = entry.runtime_data
        return control_model(now, {**now.config, "primary_engine": "v4"}, {})["k_active_heat"]

    model = _learned(coordinator, 750.0)
    rows = await _minutes(40, "750")
    assert rows and rows[-1]["heat_w"] == 750.0 and "heat_out" not in rows[-1]
    medium = _heat_rate()
    assert await _minutes(10, "780") == []  # a small move writes nothing

    rows = await _minutes(15, "1.5", "kW")
    assert [r["heat_w"] for r in rows] == [1500.0]
    assert _heat_rate() == pytest.approx(2 * medium)
    assert model["house"]["q_h"] == 8.0  # what is saved keeps its own watts

    assert [r["heat_w"] for r in await _minutes(5, "unavailable")] == [None]
    await _minutes(10, "0", action="idle")
    assert _heat_rate() == pytest.approx(2 * medium)  # off: the setting it ran at last

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.config["heating_output_entity"] = PLUG
    _learned(entry.runtime_data, 750.0)
    assert _heat_rate() == pytest.approx(2 * medium)  # found again from the recorded rows

    entry.runtime_data.config.pop("heating_output_entity")
    assert ENGINES["v4"].state_of(entry.runtime_data) is entry.runtime_data.v4.store.v4_model
    assert _heat_rate() == pytest.approx(medium)


async def test_the_debug_page_says_what_was_learned(hass: HomeAssistant, tmp_path, freezer) -> None:
    """Issue #2184: nothing without the setting; while learning, and once learned, the real zone's own values."""
    entry = await _setup_zone(hass, tmp_path)
    zone = entry.runtime_data
    assert zone.debug.state()["heater_learning"] is None
    zone.config["heating_output_entity"] = PLUG
    hass.states.async_set(PLUG, "750", {"unit_of_measurement": "W", "device_class": "power"})
    assert zone.debug.state()["heater_learning"] == {"state": "learning", "recorded": None, "needs_hours": 0.5}
    zone.config["primary_engine"] = "v4"
    _learned(zone, 750.0)
    shown = zone.debug.state()["heater_learning"]
    assert shown["state"] == "learned" and shown["in_use"] is True
    assert shown["settings"] == [{"watts": 750.0, "hours": None, "per_hour": shown["counts_on"]["per_hour"]}]
    assert shown["counts_on"]["per_hour"] > 0
    zone.v4.store.v4_model["fit"]["heat_seen"] = {"settings": "broken"}
    assert zone.debug.state()["heater_learning"] is None  # the page still opens
