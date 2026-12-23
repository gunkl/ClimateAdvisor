"""Issue #1987 (alpha): the heating output lands on the real coordinator's chart rows.

Occupant view: with Heating Output set, a modulating boiler's rows say how hard it works while it heats, a new row is
written when that changes noticeably, and an unreadable value is recorded as unknown, never as full power.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from tests_ha.test_unload_cleanup import _seed_entry, _setup_zone

OUTPUT = "sensor.boiler_modulation"


async def test_rows_follow_the_heating_output(hass: HomeAssistant, tmp_path) -> None:
    climate_id = _seed_entry()["data"]["climate_entity"]
    entry = await _setup_zone(hass, tmp_path)
    coordinator = entry.runtime_data
    log = coordinator._chart_log

    def _heat(output: str, action: str = "heating") -> None:
        attrs = dict(hass.states.get(climate_id).attributes)
        hass.states.async_set(climate_id, "heat", {**attrs, "hvac_action": action})
        hass.states.async_set(OUTPUT, output, {"unit_of_measurement": "%"})

    async def _tick() -> list[dict]:
        before = log.entry_count
        coordinator._async_thermal_sample_tick(dt_util.utcnow() + timedelta(minutes=5))
        await hass.async_block_till_done()
        return [r for r in log.raw_entries()[before:] if r.get("event") == "heating_output_change"]

    _heat("40")
    await hass.async_block_till_done()
    assert await _tick() == []  # not set: no column, no extra row
    assert "heat_out" not in log.raw_entries()[-1]

    hass.config_entries.async_update_entry(entry, data={**entry.data, "heating_output_entity": OUTPUT})
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    coordinator.config["heating_output_entity"] = OUTPUT
    log = coordinator._chart_log
    rows = await _tick()
    assert [r["heat_out"] for r in rows] == [0.4]
    _heat("45")
    assert await _tick() == []  # a small move writes nothing
    _heat("70")
    assert [r["heat_out"] for r in await _tick()] == [0.7]
    _heat("unavailable")
    assert [r["heat_out"] for r in await _tick()] == [None]
    _heat("70", action="idle")
    await hass.async_block_till_done()
    assert await _tick() == []
