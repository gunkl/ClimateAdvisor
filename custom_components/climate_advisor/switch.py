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
            ClimateAdvisorThermalLearningSwitch(coordinator, entry),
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


class ClimateAdvisorThermalLearningSwitch(ClimateAdvisorEntity, SwitchEntity):
    """Switch to pause and resume the zone's thermal learning (Issue #1545, default on).

    When OFF, none of the zone's thermal models (v3, v4, the cycle model, the emitter model) learn: refits are skipped,
    the chart rows written meanwhile are marked so later refits skip them too, and the models keep the values they have
    and keep predicting. Monitoring, the chart log, predictions, prediction scoring, comfort and suggestions keep
    running. Turn it off while another heat source (a heat pump, a fireplace) heats the house; an automation can do
    that. After it is turned back on learning resumes one hour later (the other source's heat lingers).

    The state is saved with the zone's state file like the Automation switch's observe-only flag, so it survives a
    restart (``coordinator.async_restore_state``); no ``RestoreEntity`` is involved.
    """

    def __init__(
        self,
        coordinator: ClimateAdvisorCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the thermal learning switch."""
        # Unique id ``<entry_id>_thermal_learning``; name from strings.json ``entity.switch.thermal_learning``.
        super().__init__(coordinator, entry, "thermal_learning")

    @property
    def available(self) -> bool:
        """Always available (quality scale entity-unavailable, Issue #1642): it shows and sets a flag of Climate
        Advisor itself, so an automation can pause learning even while a coordinator update is failing."""
        return True

    @property
    def is_on(self) -> bool:
        """Return True when thermal learning is on (not paused by this switch)."""
        return bool(cast(ClimateAdvisorCoordinator, self.coordinator).thermal_learning_enabled)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Why learning is or is not excluded now (the resolver's reasons), since when, and any after-heat tail."""
        status = cast(ClimateAdvisorCoordinator, self.coordinator).thermal_learning_status()
        return {
            "excluded": status["excluded"],
            "reasons": status["reasons"],
            "paused_since": status["paused_since"],
            "tail_until": status["tail_until"],
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Resume thermal learning (after the one-hour after-heat tail)."""
        await cast(ClimateAdvisorCoordinator, self.coordinator).async_set_thermal_learning(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Pause thermal learning."""
        await cast(ClimateAdvisorCoordinator, self.coordinator).async_set_thermal_learning(False)
        self.async_write_ha_state()
