"""Number platform for Climate Advisor: the zone's comfort, away, sleep and vacation temperatures (Issue #1915).

Eight ``number`` entities per zone show the temperatures on Configure > Temperature Setpoints and let an automation,
a dashboard or a voice assistant change them (a schedule helper, a nap time, a work-from-home day). A change is saved
for good in the zone's config entry, the same value Configure holds, and applies at once without a reload
(``ClimateAdvisorCoordinator.apply_temperature_settings``). Values are in the zone's unit.

Only impossible values are refused, with an error the automation sees: outside the 40-95 °F range every setpoint
shares, or a heating temperature at or above the cooling one of the same pair (``temperature_settings.refusal``).
Combinations the options form only warns about are saved and logged.
"""

from __future__ import annotations

import logging
from typing import cast

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import config_flow
from .const import DOMAIN
from .coordinator import ClimateAdvisorCoordinator
from .entity import ClimateAdvisorEntity
from .setpoint_combinations import AWAY_STRATEGY_FIELDS, SAFETY_FIELDS, SETPOINT_FIELDS
from .temperature import CELSIUS, FAHRENHEIT
from .temperature_settings import TEMPERATURE_SETTING_KEYS, refusal, shown, stored_f
from .zone_registry import ClimateAdvisorConfigEntry

_LOGGER = logging.getLogger(__name__)

# Coordinator-driven; a set only writes the zone's own setting (quality scale, #1637).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the eight temperature entities of a zone."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data
    async_add_entities(ClimateAdvisorTemperatureSetting(coordinator, entry, key) for key in TEMPERATURE_SETTING_KEYS)


class ClimateAdvisorTemperatureSetting(ClimateAdvisorEntity, NumberEntity):
    """One of the zone's setpoint temperatures (unique id ``<entry_id>_<key>``, e.g. ``<entry_id>_comfort_heat``)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, key: str) -> None:
        """Initialize one temperature entity; name and icon come from the translation key, range from Configure."""
        super().__init__(coordinator, entry, key)
        self._key = key
        config = getattr(coordinator, "config", None)
        unit = config.get("temp_unit", FAHRENHEIT) if isinstance(config, dict) else FAHRENHEIT
        self._unit = CELSIUS if unit == CELSIUS else FAHRENHEIT
        is_celsius = self._unit == CELSIUS
        # The options form's own slider range and step (vacation shares the Away range, as on the form).
        lo, hi, _default, step = config_flow.setpoint_slider_ranges(is_celsius)["setback_heat"]
        self._attr_native_min_value = lo
        self._attr_native_max_value = hi
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = (
            UnitOfTemperature.CELSIUS if is_celsius else UnitOfTemperature.FAHRENHEIT
        )

    @property
    def available(self) -> bool:
        """Always available (quality scale entity-unavailable, Issue #1642): it shows and sets a setting of Climate
        Advisor itself, so an automation can change it even while an update is failing."""
        return True

    @property
    def native_value(self) -> float:
        """The temperature in force, in the zone's unit (a blank vacation temperature shows Away -/+ 3 °F)."""
        return shown(cast(ClimateAdvisorCoordinator, self.coordinator).temperature_setting(self._key), self._unit)

    async def async_set_native_value(self, value: float) -> None:
        """Save the new temperature for good and apply it at once (no reload); refuse an impossible one."""
        coordinator = cast(ClimateAdvisorCoordinator, self.coordinator)
        config = coordinator.config
        value_f = stored_f(value, config, self._key, self._unit)
        refused = refusal(self._key, value_f, config, self._unit)
        if refused is not None:
            reason, placeholders = refused
            _LOGGER.warning("Temperature setting %s = %s refused: %s %s", self._key, value, reason, placeholders)
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key=reason, translation_placeholders=placeholders
            )
        await coordinator.async_set_temperature_setting(self._key, value_f)
        self._log_findings(coordinator)
        self.async_write_ha_state()

    def _log_findings(self, coordinator: ClimateAdvisorCoordinator) -> None:
        """Log what the options form would have warned about (saved anyway, as a resubmit there saves it)."""
        config = coordinator.config
        # Issue #1985: the safe temperatures and "When away" choices too (a blank one while a thermostat is set to Off)
        values_f = {
            k: config[k] for k in (*SETPOINT_FIELDS, *SAFETY_FIELDS, *AWAY_STRATEGY_FIELDS) if config.get(k) is not None
        }
        try:
            findings = config_flow._setpoint_warnings(self.hass, config.get("climate_entity"), values_f)
        except Exception:  # noqa: BLE001 - a warning read must never fail a saved change
            _LOGGER.debug("Setpoint findings after %s changed could not be read", self._key, exc_info=True)
            return
        if findings:
            _LOGGER.warning(
                "Temperature setting %s saved; Configure would warn about: %s",
                self._key,
                ", ".join(f"{field} ({key})" for field, key in sorted(findings.items())),
            )
