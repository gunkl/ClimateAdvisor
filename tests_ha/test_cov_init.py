"""Coverage for __init__.py migration and zone-removal edge paths (Silver test-coverage, #1644).

Occupant view: an owner upgrading from an old release whose weather entity was renamed keeps a working zone
when Home Assistant has exactly one weather entity (it is picked up), and is told to pick one in the settings
when it is ambiguous; stored toggles of the wrong type come back as the documented defaults instead of
breaking the zone, and the removed settings (#1377, #2058) are left alone. Deleting a zone never fails
because its files could not be removed.

Real Home Assistant: real config entries and state machine; ``async_migrate_entry`` / ``async_remove_entry``
are called the way Home Assistant calls them.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climate_advisor import async_migrate_entry, async_remove_entry
from tests_ha.house.builder import CA_DOMAIN

_PKG = "custom_components.climate_advisor"


def _entry(hass: HomeAssistant, version: int, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=CA_DOMAIN,
        title="Zone",
        version=version,
        data={"climate_entity": "climate.zone", "weather_entity": "weather.old_name", **data},
    )
    entry.add_to_hass(hass)
    return entry


async def test_renamed_weather_entity_is_resolved_when_only_one_exists(hass: HomeAssistant, caplog) -> None:
    hass.states.async_set("weather.backyard", "sunny")
    entry = _entry(hass, 5)
    with caplog.at_level(logging.WARNING):
        assert await async_migrate_entry(hass, entry) is True
    assert entry.data["weather_entity"] == "weather.backyard"
    assert "auto-resolved to 'weather.backyard'" in caplog.text
    assert entry.version > 5


async def test_renamed_weather_entity_is_kept_and_warned_when_ambiguous(hass: HomeAssistant, caplog) -> None:
    hass.states.async_set("weather.one", "sunny")
    hass.states.async_set("weather.two", "rainy")
    entry = _entry(hass, 5)
    with caplog.at_level(logging.WARNING):
        assert await async_migrate_entry(hass, entry) is True
    assert entry.data["weather_entity"] == "weather.old_name"
    assert "cannot be auto-resolved" in caplog.text


@pytest.mark.parametrize(("stored", "expected"), [(False, False), ("yes", True)])
async def test_v10_forecast_correction_keeps_a_valid_value_and_repairs_a_bad_one(
    hass: HomeAssistant, stored, expected
) -> None:
    """Issue #2058: the removed adaptive setback is neither defaulted nor repaired."""
    hass.states.async_set("weather.old_name", "sunny")
    entry = _entry(hass, 10, weather_bias_enabled=stored, adaptive_setback_enabled="yes")
    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 22
    assert entry.data["weather_bias_enabled"] is expected
    assert entry.data["adaptive_setback_enabled"] == "yes"
    assert "max_setback_depth_f" not in entry.data
    assert "adaptive_preheat_enabled" not in entry.data  # Issue #1377: no longer defaulted


async def test_v11_stored_preheat_values_are_left_alone(hass: HomeAssistant) -> None:
    """Issues #1377 / #2058: the removed settings are neither defaulted nor repaired nor stripped."""
    hass.states.async_set("weather.old_name", "sunny")
    entry = _entry(hass, 11, min_preheat_minutes="soon", max_preheat_minutes=200, max_setback_depth_f="deep")
    assert await async_migrate_entry(hass, entry) is True
    assert entry.data["min_preheat_minutes"] == "soon"
    assert entry.data["max_preheat_minutes"] == 200
    assert "preheat_safety_margin" not in entry.data
    assert entry.data["max_setback_depth_f"] == "deep"
    assert "adaptive_setback_enabled" not in entry.data


async def test_removing_a_zone_survives_a_failed_file_cleanup(hass: HomeAssistant, caplog) -> None:
    entry = _entry(hass, 21)
    with (
        patch(f"{_PKG}.remove_entry_scoped_files", side_effect=OSError("read-only")),
        caplog.at_level(logging.ERROR),
    ):
        await async_remove_entry(hass, entry)  # must not raise
    assert f"could not clean up files of removed zone {entry.entry_id}" in caplog.text
