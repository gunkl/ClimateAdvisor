"""Switch platform for Climate Advisor — automation enable/disable toggle.

Provides a switch entity that puts Climate Advisor into observe-only mode.
When turned off, all computation continues but thermostat and notification
service calls are skipped and logged with a [DRY RUN] prefix.

See: GitHub Issue #19

Issue #757 Phase 6 Step 8: the shadow-engine-primary switch (Issue #727/#729)
was removed along with the rest of the dual-engine shell it controlled — the
migration it was built to A/B test is complete, and there is only one
``AutomationEngine`` now.
"""

from __future__ import annotations

import logging
from typing import Any, cast

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ClimateAdvisorCoordinator, switch_automation
from .entity import ClimateAdvisorEntity
from .zone_registry import ClimateAdvisorConfigEntry

_LOGGER = logging.getLogger(__name__)

# Coordinator-driven; the one switch only flips a flag (quality scale, #1637).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Climate Advisor switch entities from a config entry."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data
    async_add_entities(
        [
            ClimateAdvisorAutomationSwitch(coordinator, entry),
        ]
    )


class ClimateAdvisorAutomationSwitch(ClimateAdvisorEntity, SwitchEntity):
    """Switch to enable/disable Climate Advisor automation actions.

    When OFF, Climate Advisor enters observe-only mode: classification,
    decision-making, and logging continue, but all thermostat changes
    and notifications are skipped.
    """

    def __init__(
        self,
        coordinator: ClimateAdvisorCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the automation switch."""
        # Unique id ``<entry_id>_automation_enabled``; name from strings.json ``entity.switch.automation_enabled``.
        super().__init__(coordinator, entry, "automation_enabled")

    @property
    def available(self) -> bool:
        """Always available (quality scale entity-unavailable, Issue #1642).

        The switch shows and sets a flag of Climate Advisor itself, not a reading of a device or service. A failed
        coordinator update must not take away the occupant's way to stop Climate Advisor from commanding the
        thermostat (observe-only) while something is wrong.
        """
        return True

    @property
    def is_on(self) -> bool:
        """Return True if automation actions are enabled."""
        return bool(cast(ClimateAdvisorCoordinator, self.coordinator).automation_enabled)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable automation actions."""
        await switch_automation(self.coordinator, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable automation actions (enter observe-only mode)."""
        await switch_automation(self.coordinator, False)
        self.async_write_ha_state()
