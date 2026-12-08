"""Select platform for Climate Advisor: the heat source selector of a zone with two thermostats (Issue #1546).

``select.<zone>_heat_source`` offers Main, Second and Both (default Main). The user's own automations set it (an
electricity price, away mode, the outdoor temperature, a dashboard button); Climate Advisor routes heating and cooling
to the selected thermostat at once and turns the one being left off. A change is saved for good in the zone's config
entry, the same value Settings shows (``ClimateAdvisorCoordinator.async_set_heat_source``).

The entity exists only while a second thermostat is configured. A zone whose second thermostat was removed in Settings
loses the entity at the next setup, so no stale selector is left behind.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SECOND_CLIMATE_ENTITY, DOMAIN
from .coordinator import ClimateAdvisorCoordinator
from .entity import ClimateAdvisorEntity
from .source_router import HEAT_SOURCE_OPTIONS, second_source_of
from .zone_registry import ClimateAdvisorConfigEntry

# Coordinator-driven; a selection only writes the zone's own setting (quality scale, #1637).
PARALLEL_UPDATES = 0

HEAT_SOURCE_KEY = "heat_source"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the heat source selector when the zone has a second thermostat; remove a stale one otherwise."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data
    data: Mapping[str, Any] = entry.data or {}
    if second_source_of(data, str(data.get("climate_entity") or ""), CONF_SECOND_CLIMATE_ENTITY) is None:
        registry = er.async_get(hass)
        stale = registry.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_{HEAT_SOURCE_KEY}")
        if stale is not None:
            registry.async_remove(stale)
        return
    async_add_entities([ClimateAdvisorHeatSourceSelect(coordinator, entry)])


class ClimateAdvisorHeatSourceSelect(ClimateAdvisorEntity, SelectEntity):
    """The zone's heat source selector (unique id ``<entry_id>_heat_source``)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(HEAT_SOURCE_OPTIONS)

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the selector; name, option labels and icon come from the translation key."""
        super().__init__(coordinator, entry, HEAT_SOURCE_KEY)

    @property
    def available(self) -> bool:
        """Always available (quality scale entity-unavailable, Issue #1642): it shows and sets a setting of Climate
        Advisor itself, so an automation can change the source even while an update is failing."""
        return True

    @property
    def current_option(self) -> str:
        """The selected heat source (Main when never chosen)."""
        return cast(ClimateAdvisorCoordinator, self.coordinator).heat_source_setting()

    async def async_select_option(self, option: str) -> None:
        """Save the selection for good and route to it at once (no reload)."""
        await cast(ClimateAdvisorCoordinator, self.coordinator).async_set_heat_source(option)
        self.async_write_ha_state()
