"""Makes ``homes.json`` and ``zone_files.json.xz``: homes as v1.0.66 and v1.0.115 really left them (Issue #2055).

Not part of the test tier (pytest does not collect this file name on its own). To make the file again, unpack the two
releases into a scratch folder and run this for each, with that release's integration in place of this one (first the
day before the update, then the week; about ten minutes in all):

    for tag in v1.0.66 v1.0.115; do
        mkdir -p $SCRATCH/$tag && git archive $tag custom_components | tar -x -C $SCRATCH/$tag
        for step in old_day old_week; do
            CA_COMPONENT_ROOT=$SCRATCH/$tag python scripts/test.py ha tests_ha/upgrade_2055/make_saved_homes.py -k $step
        done
    done

Nothing in the two files is written by hand. For each home the OLD release's own setup wizard makes the settings entry
and its own settings pages choose the schedule, "Start early" and the heating system; the home then runs for a day and a
night on the old release, which is stopped as an update stops it, and its entry and zone files are kept as they are.
The expected week is that same saved home started again on the OLD release and lived for a week.
"""

from __future__ import annotations

import fcntl
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType

from custom_components.climate_advisor.const import VERSION
from tests_ha.house.builder import CA_DOMAIN, CLIMATE_ENTITY, WEATHER_ENTITY
from tests_ha.upgrade_2055 import homes as h
from tests_ha.upgrade_2055.homes import quick  # noqa: F401 - a fixture

_PKG = "custom_components.climate_advisor"
_TEMPERATURES = {
    "comfort_heat": 68,
    "comfort_cool": 75,
    "setback_heat": 60,
    "setback_cool": 82,
    "sleep_heat": 64,
    "sleep_cool": 78,
}


def _shown(result: Any) -> dict[str, Any]:
    """What a page sends when it is submitted as shown."""
    values = {}
    for key in result["data_schema"].schema:
        if key.default is not vol.UNDEFINED:
            values[str(key)] = key.default()
        elif (key.description or {}).get("suggested_value") is not None:
            values[str(key)] = key.description["suggested_value"]
    return values


async def _setup_wizard(hass: Any) -> dict[str, Any]:
    """The old release's own wizard, answered by a household with plain times; the entry it creates."""
    answers = {
        "user": {"weather_entity": WEATHER_ENTITY, "climate_entity": CLIMATE_ENTITY, "notify_service": "notify.notify"},
        "unit": {"temp_unit": "fahrenheit"},
        "setpoints": _TEMPERATURES,
        "schedule": {"zone_name": "House", "wake_time": h.WAKE, "sleep_time": h.BED, "briefing_time": "06:00:00"},
    }
    hass.states.async_set(CLIMATE_ENTITY, "heat", {"hvac_modes": ["off", "heat", "cool"], "current_temperature": 68})
    hass.states.async_set(WEATHER_ENTITY, "sunny", {"temperature": 30})
    flow = hass.config_entries.flow
    with (
        patch(f"{_PKG}.async_setup_entry", return_value=True),
        patch(f"{_PKG}.async_unload_entry", return_value=True),
        patch(f"{_PKG}.async_remove_entry", return_value=None),
    ):
        result = await flow.async_init(CA_DOMAIN, context={"source": SOURCE_USER})
        while result["type"] is FlowResultType.FORM:
            assert not result["errors"], result
            result = await flow.async_configure(
                result["flow_id"], {**_shown(result), **answers.get(result["step_id"], {})}
            )
        assert result["type"] is FlowResultType.CREATE_ENTRY, result
        await hass.async_block_till_done()
        entry = _entry_as_saved(result["result"])
        await hass.config_entries.async_remove(result["result"].entry_id)
        await hass.async_block_till_done()
    hass.states.async_remove(CLIMATE_ENTITY)
    hass.states.async_remove(WEATHER_ENTITY)
    return entry


def _entry_as_saved(entry: Any) -> dict[str, Any]:
    kept = ("version", "minor_version", "title", "unique_id", "data", "options")
    return json.loads(json.dumps({key: entry.as_dict()[key] for key in kept}))


async def _change_settings(hass: Any, page: str, values: dict[str, Any]) -> None:
    options = hass.config_entries.options
    result = await options.async_init(h.ENTRY_ID)
    result = await options.async_configure(result["flow_id"], {"next_step_id": page})
    assert result["step_id"] == page
    result = await options.async_configure(result["flow_id"], {**_shown(result), **values})
    assert result["type"] is FlowResultType.MENU, result
    options.async_abort(result["flow_id"])
    await hass.async_block_till_done()


async def _save_on_the_old_release(hass, freezer, folder, hass_storage, home: h.Home) -> dict[str, Any]:
    start = home.start - timedelta(hours=28)  # Friday 10:00
    freezer.move_to(start)
    await hass.config.async_set_time_zone(str(h.TZ))
    wizard = await _setup_wizard(hass)
    if home.week is not None:
        await h.add_schedule(hass, hass_storage, home.week)
    summer = home.start == h.SUMMER
    fresh = {
        "entry": wizard,
        "files": {},
        "indoor": 75.0 if summer else 68.0,
        "mode": "cool" if summer else "heat",
        "thermostat": None,
    }
    house = await h.start_house(hass, freezer, folder, home, fresh, start)
    schedule = {}
    if home.week is not None:
        schedule["awake_schedule_entity"] = h.SCHEDULE
    if home.start_early:
        schedule["awake_start_early"] = True
    if schedule:
        await _change_settings(hass, "schedule", schedule)
    if home.learning_page:
        await _change_settings(hass, "advanced", {"max_setback_depth_f": 4.0})
    if home.radiators:
        await _change_settings(hass, "core", {"heating_system": "radiators"})
        await house.restart(settle=True)  # the page asks for a reload
    if home.schedule_deleted:
        await h.advance_to(house, home.start - timedelta(hours=2))
        await h.remove_schedule(hass)
    await h.advance_to(house, home.start)
    left = house.thermostat
    saved = {"indoor": left.indoor_f, "mode": left.mode, "thermostat": left.setpoint_f}
    await house.close()
    await h.remove_schedule(hass)
    saved["entry"] = _entry_as_saved(house.ca_entry)
    saved["files"] = {
        p.name: json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("climate_advisor*.json"))
    }
    return saved


def _keep(name: str, **found: Any) -> None:
    """Add part of one home to the saved homes (locked: several workers may be making homes)."""
    with (Path(tempfile.gettempdir()) / "ca_make_saved_homes.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        homes = h.load()
        homes[name] = {**homes.get(name, {}), **found}
        h.store(homes)


OLD_RELEASE = [n for n, home in h.HOMES.items() if home.release == f"v{VERSION}"]


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("name", OLD_RELEASE)
async def test_old_day(hass, freezer, tmp_path, hass_storage, quick, name) -> None:  # noqa: F811
    """A new home, set up and run for a day and a night on the old release, then stopped for the update."""
    _keep(name, saved=await _save_on_the_old_release(hass, freezer, tmp_path, hass_storage, h.HOMES[name]))


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("name", OLD_RELEASE)
async def test_old_week(hass, freezer, tmp_path, hass_storage, quick, name) -> None:  # noqa: F811
    """The week that same home would have had without the update."""
    saved = h.load()[name]["saved"]
    _keep(name, week=await h.live_a_week(hass, freezer, tmp_path, hass_storage, h.HOMES[name], saved))
