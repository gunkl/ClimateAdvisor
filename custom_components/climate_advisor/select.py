"""Select platform for Climate Advisor: the heat source of a zone with two thermostats (Issue #1546), and the linked
zones' choices (Issue #1986): what heats the house (main zone) and who heats / cools first (each room zone).

``select.<zone>_heat_source`` offers Main, Second and Both (default Main). The user's own automations set it (an
electricity price, away mode, the outdoor temperature, a dashboard button); Climate Advisor routes heating and cooling
to the selected thermostat at once and turns the one being left off. A change is saved for good in the zone's config
entry, the same value Settings shows (``HeatSourcesLive.async_set_heat_source``).

The entity exists only while a second thermostat is configured. A zone whose second thermostat was removed in Settings
loses the entity at the next setup, so no stale selector is left behind.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_LINKED_COOLING_ORDER,
    CONF_LINKED_HEATING_ORDER,
    CONF_LINKED_HOUSE_HEATING,
    CONF_SECOND_CLIMATE_ENTITY,
    DOMAIN,
)
from .coordinator import ClimateAdvisorCoordinator
from .entity import ClimateAdvisorEntity
from .linked_group import FAMILY_COOL, FAMILY_HEAT, HOUSE_OPTIONS, ORDERS
from .linked_zones import LINKED_CHOICE_KEYS, main_zone_id
from .source_router import HEAT_SOURCE_OPTIONS, second_source_of
from .zone_registry import ClimateAdvisorConfigEntry

# Coordinator-driven; a selection only writes the zone's own setting (quality scale, #1637).
PARALLEL_UPDATES = 0

HEAT_SOURCE_KEY = "heat_source"
#: Issue #1986: a room zone's order selectors and the job each is about.
LINKED_ORDER_FAMILY = {CONF_LINKED_HEATING_ORDER: FAMILY_HEAT, CONF_LINKED_COOLING_ORDER: FAMILY_COOL}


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
    else:
        async_add_entities([ClimateAdvisorHeatSourceSelect(coordinator, entry)])
    _set_up_linked_selectors(hass, entry, coordinator, async_add_entities)


def _wanted_linked_keys(coordinator: ClimateAdvisorCoordinator) -> list[str]:
    """The linked zones selectors this zone has now (Issue #1986). A main zone with rooms: what heats the house. A room:
    an order for each job both its own device and the main one can do. An ordinary zone: none."""
    main = coordinator._linked_main()
    if main is None:
        return [CONF_LINKED_HOUSE_HEATING] if coordinator.linked_group.room_ids() else []
    both = main.linked_group.families(coordinator) & main.linked_group.families(main)
    return [key for key, family in LINKED_ORDER_FAMILY.items() if family in both]


def _set_up_linked_selectors(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    coordinator: ClimateAdvisorCoordinator,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the linked zones selectors and remove those that no longer apply; again when a room is linked or not."""
    added: dict[str, ClimateAdvisorLinkedSelect] = {}

    @callback
    def _update() -> None:
        wanted = _wanted_linked_keys(coordinator)
        registry = er.async_get(hass)
        for key in LINKED_CHOICE_KEYS:
            if key in wanted or (main_zone_id(entry.data) is not None and coordinator._linked_main() is None):
                continue  # a room whose main zone is not running yet keeps its selectors
            added.pop(key, None)
            stale = registry.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_{key}")
            if stale is not None:
                registry.async_remove(stale)
        new = {k: ClimateAdvisorLinkedSelect(coordinator, entry, k) for k in wanted if k not in added}
        added.update(new)
        if new:
            async_add_entities(new.values())

    coordinator.linked_rooms_listener = _update
    _update()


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
        return cast(ClimateAdvisorCoordinator, self.coordinator).sources.heat_source_setting()

    async def async_select_option(self, option: str) -> None:
        """Save the selection for good and route to it at once (no reload)."""
        await cast(ClimateAdvisorCoordinator, self.coordinator).sources.async_set_heat_source(option)
        self.async_write_ha_state()


class ClimateAdvisorLinkedSelect(ClimateAdvisorEntity, SelectEntity):
    """A choice of the linked zones (Issue #1986): what heats the house, or who heats / cools first in a room. Saved in
    the zone's config entry, the same value Configure and Settings show, and applied at once."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, key: str) -> None:
        """Initialize the selector for the setting ``key``."""
        super().__init__(coordinator, entry, key)
        self._key = key
        self._attr_options = list(HOUSE_OPTIONS if key == CONF_LINKED_HOUSE_HEATING else ORDERS)

    @property
    def available(self) -> bool:
        """Always available: it shows and sets a setting of Climate Advisor itself."""
        return True

    @property
    def current_option(self) -> str:
        """The saved choice."""
        return cast(ClimateAdvisorCoordinator, self.coordinator).linked_setting(self._key)

    async def async_select_option(self, option: str) -> None:
        """Save the choice for good and apply it at once (no reload)."""
        await cast(ClimateAdvisorCoordinator, self.coordinator).async_set_linked_setting(self._key, option)
        self.async_write_ha_state()
