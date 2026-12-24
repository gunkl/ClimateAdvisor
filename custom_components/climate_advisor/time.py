"""Time platform for Climate Advisor: the zone's wake-up time and bedtime (Issue #890).

Two ``time`` entities per zone show the Settings "Wake-up time" and "Bedtime" and let an automation, a dashboard or a
voice assistant change them (a Workday sensor, a school calendar, shift work). A change is saved for good in the
zone's config entry, the same value Settings holds, and Climate Advisor plans from it from its next planning step
(``ClimateAdvisorCoordinator.apply_schedule_time``). Times are local wall-clock, as in Settings.
"""

from __future__ import annotations

from datetime import time
from typing import cast

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_AWAKE_SCHEDULE_ENTITY, DOMAIN
from .coordinator import ClimateAdvisorCoordinator
from .entity import ClimateAdvisorEntity
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, never_sleeps, parse_schedule_time
from .zone_registry import ClimateAdvisorConfigEntry

# Coordinator-driven; a set only writes the zone's own setting (quality scale, #1637).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the wake-up time and bedtime entities of a zone."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data
    async_add_entities(
        [
            ClimateAdvisorScheduleTime(coordinator, entry, "wake_time", CONF_WAKE_TIME),
            ClimateAdvisorScheduleTime(coordinator, entry, "sleep_time", CONF_SLEEP_TIME),
        ]
    )


class ClimateAdvisorScheduleTime(ClimateAdvisorEntity, TimeEntity):
    """The zone's wake-up time or bedtime (unique id ``<entry_id>_wake_time`` / ``<entry_id>_sleep_time``)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, key: str, setting: str) -> None:
        """Initialize one of the two schedule time entities; name and icon come from the translation key."""
        super().__init__(coordinator, entry, key)
        self._setting = setting

    @property
    def available(self) -> bool:
        """Always available (quality scale entity-unavailable, Issue #1642): it shows and sets a setting of
        Climate Advisor itself, so an automation can change tomorrow's times even while an update is failing."""
        return True

    @property
    def native_value(self) -> time | None:
        """The time set in Settings (a change held for the next wake-up or bedtime included). While an awake schedule
        decides the times (Issue #2008) it is the coming wake-up or bedtime; unknown when that schedule leaves no
        sleep, so none is coming (Issue #2055)."""
        coordinator = cast(ClimateAdvisorCoordinator, self.coordinator)
        if never_sleeps(coordinator.config):
            return None
        return parse_schedule_time(coordinator.schedule_time_setting(self._setting))

    async def async_set_value(self, value: time) -> None:
        """Save the new time for good and plan from it (no reload); refused while an awake schedule decides it."""
        coordinator = cast(ClimateAdvisorCoordinator, self.coordinator)
        if coordinator.awake is not None and coordinator.awake.sets_the_times:
            entity = str(coordinator.config.get(CONF_AWAKE_SCHEDULE_ENTITY))
            state = self.hass.states.get(entity)
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="set_by_awake_schedule",
                translation_placeholders={"schedule": state.name if state is not None else entity},
            )
        await coordinator.async_set_schedule_time(self._setting, value)
        self.async_write_ha_state()
