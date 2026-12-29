"""Real-HA tests for the sun in the indoor forecast (Issue #2134).

Occupant story: the forecast knows when the sun rises and sets at this home without a setting. The person who wants the
clouds in it pastes the documentation's Open-Meteo sensor, picks it, and sees how sunny the rest of the day should be.
The YAML is read from the published page.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE

from custom_components.climate_advisor import real_sun

DOC = Path(__file__).resolve().parent.parent / "docs" / "configuration-options.md"
SOURCE = "sensor.sunlight_forecast"
DENVER = (39.7, -105.0)
START = datetime(2026, 6, 15, 18, 0, tzinfo=UTC)  # noon in Denver
H0 = int(START.timestamp())

pytestmark = pytest.mark.house


def _published() -> str:
    section = DOC.read_text(encoding="utf-8").split("#### A sunlight sensor from Open-Meteo\n")[1].split("\n#### ")[0]
    (text,) = re.findall(r"^```yaml\n(.*?)^```", section, re.M | re.S)
    return text


def _answer(watts: float) -> dict:
    """Open-Meteo's answer: two days from midnight UTC, each value the average of the hour before its time."""
    first = H0 - 18 * 3600
    return {"hourly": {"time": [first + 3600 * k for k in range(48)], "shortwave_radiation": [watts] * 48}}


async def _house(make_house, **kw):
    async def at_home(house) -> None:
        await house.hass.config.async_update(latitude=DENVER[0], longitude=DENVER[1], time_zone="America/Denver")
        if "before" in kw:
            await kw["before"](house)

    return await make_house(
        units="us",
        profile="scripted",
        start=START,
        initial_indoor_f=72.0,
        outdoor_f=80.0,
        high_f=88.0,
        low_f=60.0,
        initial_hvac_mode="cool",
        before_ca_setup=at_home,
        ca_config=kw.get("ca_config", {}),
    )


async def test_the_documented_sensor_gives_the_zone_its_sunlight(make_house, caplog) -> None:
    # Home Assistant's REST sensor needs two packages this environment lacks, so its answer is laid out by hand here:
    # the attributes the published YAML asks for, from the part of Open-Meteo's answer it names.
    (sensor,) = yaml.safe_load(_published())["sensor"]
    assert (sensor["json_attributes_path"], sensor["params"]["timeformat"]) == ("$.hourly", "unixtime")
    assert sensor["params"]["hourly"] in sensor["json_attributes"]

    async def add_sensor(house) -> None:
        part = _answer(500.0)["hourly"]
        house.hass.states.async_set(SOURCE, "500.0", {k: part[k] for k in sensor["json_attributes"]})

    house = await _house(make_house, before=add_sensor, ca_config={"sunlight_forecast_entity": SOURCE})
    view = house.coordinator.sun.view()
    assert 0.3 < view["expected_share"] < 1.0
    await house.advance(minutes=65)
    rows = [r for r in house.coordinator.chart.log.raw_entries() if "sunlight" in r]
    assert rows and {r["sunlight"] for r in rows} == {500.0}
    assert not [r for r in caplog.records if "Sunlight forecast" in r.getMessage() and r.levelname != "INFO"]

    entry_id = house.coordinator.config_entry.entry_id
    assert entry_id in real_sun._by_owner
    assert await house.hass.config_entries.async_unload(entry_id)
    assert entry_id not in real_sun._by_owner


async def test_without_a_setting_the_forecast_knows_the_day_and_follows_a_move(make_house) -> None:
    house = await _house(make_house)
    view = house.coordinator.sun.view()
    rise, fall = datetime.fromisoformat(view["sunrise"]), datetime.fromisoformat(view["sunset"])
    assert (rise.hour, fall.hour) == (5, 20) and view["expected_share"] is None
    assert not [r for r in house.coordinator.chart.log.raw_entries() if "sunlight" in r]

    await house.hass.config.async_update(latitude=-43.5, longitude=172.6, time_zone="Pacific/Auckland")
    await house.hass.async_block_till_done()
    moved = house.coordinator.sun.view()
    day = datetime.fromisoformat(moved["sunset"]) - datetime.fromisoformat(moved["sunrise"])
    assert day.total_seconds() < 9.5 * 3600  # midwinter there
    assert EVENT_CORE_CONFIG_UPDATE == "core_config_updated"  # the unit tests' stand-in spells it out
