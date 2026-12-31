"""Climate Advisor — Intelligent HVAC management for Home Assistant.

This integration provides:
- Forecast-aware day classification (hot/warm/mild/cool/cold)
- Trend-based predictive HVAC control
- Daily briefings with human action recommendations
- Automatic door/window and occupancy response
- A learning engine that adapts to household patterns
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import homeassistant.helpers.config_validation as cv
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.start import async_at_started

from . import (
    ai_settings_sync,
    awake_schedule_live,
    i18n,
    linked_zones,
    linked_zones_live,
    log_capture,
    real_sun,
    room_steering,
    rooms,
    zone_registry,
)
from .ai_limits import preferred_ai_task_entity
from .api import API_VIEWS, ZONELESS_VIEWS
from .const import (
    AI_PROVIDER_BUILTIN_CLAUDE,
    AI_REASONING_HIGH,
    AI_REASONING_MEDIUM,
    AI_RETIRED_KEYS,
    AI_SETTINGS_BACKUP_KEY,
    AI_SHARED_DATA_KEY,
    CONF_AI_API_KEY,
    CONF_AI_AUTO_REQUESTS_PER_DAY,
    CONF_AI_ENABLED,
    CONF_AI_INVESTIGATOR_ENABLED,
    CONF_AI_INVESTIGATOR_RPD,
    CONF_AI_MANUAL_REQUESTS_PER_DAY,
    CONF_AI_PROVIDER,
    CONF_AI_REASONING_EFFORT,
    CONF_AI_TASK_ENTITY,
    CONF_AUTOMATION_GRACE_NOTIFY,
    CONF_AUTOMATION_GRACE_PERIOD,
    CONF_BRIEFING_NOTIFICATIONS_ENABLED,
    CONF_DEFAULT_TOU_LEAD_MINUTES,
    CONF_EMAIL_BRIEFING,
    CONF_EMAIL_DOOR_WINDOW_PAUSE,
    CONF_EMAIL_GRACE_EXPIRED,
    CONF_EMAIL_GRACE_REPAUSE,
    CONF_EMAIL_NOTIFY,
    CONF_EMAIL_OCCUPANCY_HOME,
    CONF_FAN_MODE,
    CONF_FIREPLACE_BLOWER_CIRCULATION,
    CONF_FIREPLACE_HEAT_HOLD,
    CONF_GUEST_TOGGLE,
    CONF_GUEST_TOGGLE_INVERT,
    CONF_HEAT_SOURCE,
    CONF_HOME_TOGGLE,
    CONF_HOME_TOGGLE_INVERT,
    CONF_MANUAL_GRACE_NOTIFY,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_PUSH_BRIEFING,
    CONF_PUSH_DOOR_WINDOW_PAUSE,
    CONF_PUSH_OCCUPANCY_HOME,
    CONF_SENSOR_DEBOUNCE,
    CONF_SENSOR_POLARITY_INVERTED,
    CONF_SLEEP_COOL,
    CONF_SLEEP_HEAT,
    CONF_TEMP_UNIT,
    CONF_THRESHOLD_COOL,
    CONF_THRESHOLD_HOT,
    CONF_THRESHOLD_MILD,
    CONF_THRESHOLD_WARM,
    CONF_VACATION_TOGGLE,
    CONF_VACATION_TOGGLE_INVERT,
    CONF_WELCOME_HOME_DEBOUNCE,
    DEFAULT_AI_AUTO_REQUESTS_PER_DAY,
    DEFAULT_AI_ENABLED,
    DEFAULT_AI_INVESTIGATOR_ENABLED,
    DEFAULT_AI_INVESTIGATOR_RPD,
    DEFAULT_AI_MANUAL_REQUESTS_PER_DAY,
    DEFAULT_AI_TASK_ENTITY,
    DEFAULT_AUTOMATION_GRACE_SECONDS,
    DEFAULT_FIREPLACE_BLOWER_CIRCULATION,
    DEFAULT_FIREPLACE_HEAT_HOLD,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    DEFAULT_SETBACK_DEPTH_COOL_F,
    DEFAULT_SETBACK_DEPTH_F,
    DEFAULT_THRESHOLD_COOL,
    DEFAULT_THRESHOLD_HOT,
    DEFAULT_THRESHOLD_MILD,
    DEFAULT_THRESHOLD_WARM,
    DEFAULT_TOU_LEAD_MINUTES,
    DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS,
    DOMAIN,
    ENTRY_SCOPED_FILES,
    FAN_MODE_BOTH,
    FAN_MODE_WHOLE_HOUSE,
    ISSUE_AI_SETTINGS_UNIFIED,
    ISSUE_BUILTIN_CLAUDE_REMOVED,
    ISSUE_THERMAL_LEARNING_PAUSED,
    ISSUE_THERMOSTAT_RECALIBRATION,
    ISSUE_WEATHER_NO_FORECAST,
    PANEL_FRONTEND_PATH,
    PANEL_URL,
    ROOMS_CARD_FILE,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    TEMP_SOURCE_WEATHER_SERVICE,
    VERSION,
)
from .coordinator import ClimateAdvisorCoordinator
from .dashboard_api import DASHBOARD_VIEWS
from .schedule_times import SCHEDULE_TIME_KEYS
from .services import _resolve_zone_coordinator as _resolve_zone_coordinator  # re-exported for callers and tests
from .services import async_setup_services
from .storage_paths import remove_entry_scoped_files
from .zone_part import zone_parts
from .zone_registry import ClimateAdvisorConfigEntry

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "binary_sensor", "switch", "time", "select", "number"]

# Set up from the UI only; no YAML configuration (needed now that the integration has async_setup, #1637).
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the six zone-scoped services once, for the life of Home Assistant (quality scale #1637).

    Issue #796 Gap 5/9 made them domain-wide (each call names its zone by ``entry_id``). They used to be
    registered by the first zone's setup and removed with the last zone, so a call made while no zone was
    loaded failed as "service not found". Now the call exists and fails with a clear, translated "zone not
    loaded" error instead (services.py).

    Issue #1673: the translation catalogs are read here, once, before any zone is set up. Home Assistant sets
    the zones up concurrently right after this returns, and each zone's first refresh renders text.
    """
    await hass.async_add_executor_job(i18n.ensure_catalogs)
    async_setup_services(hass)
    _scrub_retired_ai_keys(hass)
    return True


def _without_retired_ai_keys(data: Mapping[str, Any]) -> dict[str, Any]:
    """``data`` with every ``AI_RETIRED_KEYS`` key removed, from the entry and from its v21 AI-settings backup.

    The one place the retired Claude settings (the API key above all) are stripped: the v22 migration and the
    setup-time scrub both use it. Exactly ``AI_RETIRED_KEYS``; no other key is touched.
    """
    out = {k: v for k, v in data.items() if k not in AI_RETIRED_KEYS}
    backup = out.get(AI_SETTINGS_BACKUP_KEY)
    if isinstance(backup, Mapping):
        scrubbed = {k: v for k, v in backup.items() if k not in AI_RETIRED_KEYS}
        if scrubbed:
            out[AI_SETTINGS_BACKUP_KEY] = scrubbed
        else:
            out.pop(AI_SETTINGS_BACKUP_KEY)
    return out


# What replaces the stored Claude key in a zone that is still below v22: a truthy, non-secret marker. The v21 and v22
# migrations only ask WHETHER a key was there (it decides built-in Claude vs AI Task and the "Built-in Claude was
# removed" Repairs notice); the v22 migration then deletes it for good.
_RETIRED_KEY_MARKER = "removed"


def _with_key_blanked(data: Mapping[str, Any]) -> dict[str, Any]:
    """``data`` with the Claude API key (and the one in its v21 backup) replaced by ``_RETIRED_KEY_MARKER``."""
    out = dict(data)
    if out.get(CONF_AI_API_KEY):
        out[CONF_AI_API_KEY] = _RETIRED_KEY_MARKER
    backup = out.get(AI_SETTINGS_BACKUP_KEY)
    if isinstance(backup, Mapping) and backup.get(CONF_AI_API_KEY):
        out[AI_SETTINGS_BACKUP_KEY] = {**backup, CONF_AI_API_KEY: _RETIRED_KEY_MARKER}
    return out


def _scrub_retired_ai_keys(hass: HomeAssistant) -> None:
    """Remove the stored Claude API key from every zone, disabled zones included, at every start of the integration.

    The v22 migration only runs once per entry, and Home Assistant does not migrate a disabled entry, so a zone
    disabled during the upgrade would keep its key in ``.storage`` until someone enables it. A zone already at v22
    loses every retired setting (``_without_retired_ai_keys``). A zone still below v22 keeps its version, so its
    migration still runs when it is enabled, and only its key is replaced by a marker: the migrations need to
    know a key existed, never what it was. This runs from ``async_setup``, which Home Assistant calls when any
    zone of the integration starts: if every zone is disabled nothing starts, and a disabled zone's key goes the
    next time any zone starts. Never logs a value.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        scrubbed = _without_retired_ai_keys(entry.data) if entry.version >= 22 else _with_key_blanked(entry.data)
        if scrubbed != dict(entry.data):
            hass.config_entries.async_update_entry(entry, data=scrubbed)
            _LOGGER.info("Removed retired AI settings from zone %s", entry.title)


# Issue #796 Gap 6/8: the REST API views (api.py's API_VIEWS — every view's
# `url` class attribute is a fixed `API_*` constant from const.py, not
# per-entry-derived, confirmed by reading api.py) and the dashboard panel
# (PANEL_URL, PANEL_FRONTEND_PATH — both fixed module-level string constants
# in const.py) are shared, domain-wide resources, not per-zone resources — the
# same collision shape as ZONE_SCOPED_SERVICES above. Install-wide, so under its
# own hass.data key (Issue #1639: the zones themselves are entry.runtime_data,
# see zone_registry.py). Tracks whether this zone's async_setup_entry() call (or an
# earlier zone's) has already registered — or attempted and determined
# already-registered — the shared views/panel, so a second-and-later zone's
# setup never attempts a duplicate registration in the first place.
_PANEL_HASS_DATA_KEY = "climate_advisor_panel_registered"
# Issue #1930: the Rooms dashboard card's script is added to every Home Assistant page once per Home Assistant run.
# Unlike the panel flag it is never cleared: Home Assistant keeps the static path for the whole run too, and with no
# zone loaded the card says plainly that Climate Advisor isn't running.
_ROOMS_CARD_HASS_DATA_KEY = "climate_advisor_rooms_card_registered"


def _register_rooms_card(hass: HomeAssistant) -> None:
    """Load the Rooms card script on every dashboard page (Issue #1930), once per Home Assistant run.

    The ``?v=`` version makes browsers fetch the new script after an update. A Home Assistant without its frontend
    (a test install) only logs it: the integration works without the card.
    """
    if hass.data.get(_ROOMS_CARD_HASS_DATA_KEY):
        return
    hass.data[_ROOMS_CARD_HASS_DATA_KEY] = True
    url = f"{PANEL_URL}/{ROOMS_CARD_FILE}?v={VERSION}"
    try:
        from homeassistant.components.frontend import add_extra_js_url

        add_extra_js_url(hass, url)
    except Exception as err:  # noqa: BLE001 — the frontend is not loaded; nothing else depends on the card
        _LOGGER.warning("Rooms card not registered: the frontend is not loaded url=%s reason=%r", url, err)
        return
    _LOGGER.info("Rooms card registered for every dashboard url=%s", url)


def _resolve_weather_entity(hass: HomeAssistant, configured: str) -> str | None:
    """Try to resolve a stale weather entity ID.

    Returns the valid entity ID if exactly one weather entity exists,
    or None if the situation is ambiguous (0 or 2+ entities).
    """
    if hass.states.get(configured):
        return configured

    weather_entities = [state.entity_id for state in hass.states.async_all("weather")]

    if len(weather_entities) == 1:
        return weather_entities[0]

    return None


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old config entries to new format."""
    if config_entry.version == 1:
        _LOGGER.info("Migrating Climate Advisor config entry from version 1 to 2")
        new_data = {**config_entry.data}

        # Migrate outdoor temp source
        outdoor_entity = new_data.get("outdoor_temp_entity")
        if outdoor_entity:
            if outdoor_entity.startswith("input_number."):
                new_data["outdoor_temp_source"] = TEMP_SOURCE_INPUT_NUMBER
            else:
                new_data["outdoor_temp_source"] = TEMP_SOURCE_SENSOR
        else:
            new_data["outdoor_temp_source"] = TEMP_SOURCE_WEATHER_SERVICE
            new_data.pop("outdoor_temp_entity", None)

        # Migrate indoor temp source
        indoor_entity = new_data.get("indoor_temp_entity")
        if indoor_entity:
            if indoor_entity.startswith("input_number."):
                new_data["indoor_temp_source"] = TEMP_SOURCE_INPUT_NUMBER
            else:
                new_data["indoor_temp_source"] = TEMP_SOURCE_SENSOR
        else:
            new_data["indoor_temp_source"] = TEMP_SOURCE_CLIMATE_FALLBACK
            new_data.pop("indoor_temp_entity", None)

        hass.config_entries.async_update_entry(config_entry, data=new_data, version=2)
        _LOGGER.info("Migration to version 2 complete")
        # Fall through to v2→v3 migration

    if config_entry.version == 2:
        _LOGGER.info("Migrating Climate Advisor config entry from version 2 to 3")
        new_data = {**config_entry.data}
        new_data.pop("door_window_groups", None)  # removed: groups are binary_sensor entities
        new_data.setdefault(CONF_SENSOR_POLARITY_INVERTED, False)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=3)
        _LOGGER.info("Migration to version 3 complete")
        # Fall through to v3→v4 migration

    if config_entry.version == 3:
        _LOGGER.info("Migrating Climate Advisor config entry from version 3 to 4")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        new_data.setdefault(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS)
        new_data.setdefault(CONF_MANUAL_GRACE_NOTIFY, False)
        new_data.setdefault(CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS)
        new_data.setdefault(CONF_AUTOMATION_GRACE_NOTIFY, True)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=4)
        _LOGGER.info("Migration to version 4 complete")

    if config_entry.version == 4:
        _LOGGER.info("Migrating Climate Advisor config entry from version 4 to 5")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_EMAIL_NOTIFY, True)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=5)
        _LOGGER.info("Migration to version 5 complete")

    if config_entry.version == 5:
        _LOGGER.info("Migrating Climate Advisor config entry from version 5 to 6")
        new_data = {**config_entry.data}

        configured_weather = new_data.get("weather_entity", "")
        if not hass.states.get(configured_weather):
            resolved = _resolve_weather_entity(hass, configured_weather)
            if resolved and resolved != configured_weather:
                _LOGGER.warning(
                    "Weather entity '%s' no longer exists; auto-resolved to '%s' (only weather entity available)",
                    configured_weather,
                    resolved,
                )
                new_data["weather_entity"] = resolved
            elif not resolved:
                _LOGGER.warning(
                    "Weather entity '%s' no longer exists and cannot be "
                    "auto-resolved (zero or multiple weather entities found). "
                    "Please update via integration options",
                    configured_weather,
                )

        hass.config_entries.async_update_entry(config_entry, data=new_data, version=6)
        _LOGGER.info("Migration to version 6 complete")

    if config_entry.version == 6:
        _LOGGER.info("Migrating Climate Advisor config entry from version 6 to 7")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_HOME_TOGGLE, None)
        new_data.setdefault(CONF_HOME_TOGGLE_INVERT, False)
        new_data.setdefault(CONF_VACATION_TOGGLE, None)
        new_data.setdefault(CONF_VACATION_TOGGLE_INVERT, False)
        new_data.setdefault(CONF_GUEST_TOGGLE, None)
        new_data.setdefault(CONF_GUEST_TOGGLE_INVERT, False)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=7)
        _LOGGER.info("Migration to version 7 complete")

    if config_entry.version == 7:
        _LOGGER.info("Migrating Climate Advisor config entry from version 7 to 8")
        new_data = {**config_entry.data}
        # Replace global email_notify with per-event toggles
        old_email = new_data.pop(CONF_EMAIL_NOTIFY, True)
        # Email toggles inherit from old global setting
        new_data.setdefault(CONF_EMAIL_BRIEFING, old_email)
        new_data.setdefault(CONF_EMAIL_DOOR_WINDOW_PAUSE, old_email)
        new_data.setdefault(CONF_EMAIL_GRACE_EXPIRED, old_email)
        new_data.setdefault(CONF_EMAIL_GRACE_REPAUSE, old_email)
        new_data.setdefault(CONF_EMAIL_OCCUPANCY_HOME, old_email)
        # Push toggles all default True (preserves current behavior)
        new_data.setdefault(CONF_PUSH_BRIEFING, True)
        new_data.setdefault(CONF_PUSH_DOOR_WINDOW_PAUSE, True)
        new_data.setdefault(CONF_PUSH_OCCUPANCY_HOME, True)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=8)
        _LOGGER.info("Migration to version 8 complete")

    if config_entry.version == 8:
        _LOGGER.info("Migrating Climate Advisor config entry from version 8 to 9")
        new_data = {**config_entry.data}
        # Add temperature unit preference — fahrenheit default preserves existing behavior
        new_data.setdefault(CONF_TEMP_UNIT, "fahrenheit")
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=9)
        _LOGGER.info("Migration to version 9 complete")

    if config_entry.version == 9:
        _LOGGER.info("Migrating Climate Advisor config entry from version 9 to 10")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_WELCOME_HOME_DEBOUNCE, DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=10)
        _LOGGER.info("Migration to version 10 complete")

    if config_entry.version == 10:
        _LOGGER.info("Migrating Climate Advisor config entry from version 10 to 11")
        new_data = {**config_entry.data}
        # (The adaptive bedtime setback this step once defaulted is gone, Issue #2058; a stored value is left alone.)
        if not isinstance(new_data.get("weather_bias_enabled"), bool):
            new_data["weather_bias_enabled"] = True
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=11)
        _LOGGER.info("Migration to version 11 complete")

    if config_entry.version == 11:
        _LOGGER.info("Migrating Climate Advisor config entry from version 11 to 12")
        # (The five pre-heat settings and the maximum setback depth this step once defaulted are gone, Issues #1377 and
        # #2058; stored values are left alone.)
        hass.config_entries.async_update_entry(config_entry, data={**config_entry.data}, version=12)
        _LOGGER.info("Migration to version 12 complete")

    if config_entry.version == 12:
        _LOGGER.info("Migrating Climate Advisor config entry from version 12 to 13")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_AI_ENABLED, DEFAULT_AI_ENABLED)
        # (The model, key, reasoning, token, temperature and budget defaults this step once wrote are gone with
        # built-in Claude: the v22 step removes them from every entry anyway, Issue #1650.)
        new_data.setdefault(CONF_AI_AUTO_REQUESTS_PER_DAY, DEFAULT_AI_AUTO_REQUESTS_PER_DAY)
        new_data.setdefault(CONF_AI_MANUAL_REQUESTS_PER_DAY, DEFAULT_AI_MANUAL_REQUESTS_PER_DAY)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=13)
        _LOGGER.info("Migration to version 13 complete")

    if config_entry.version == 13:
        _LOGGER.info("Migrating Climate Advisor config entry from version 13 to 14")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_AI_INVESTIGATOR_ENABLED, DEFAULT_AI_INVESTIGATOR_ENABLED)
        new_data.setdefault(CONF_AI_INVESTIGATOR_RPD, DEFAULT_AI_INVESTIGATOR_RPD)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=14)
        _LOGGER.info("Migration to version 14 complete")

    if config_entry.version == 14:
        _LOGGER.info("Migrating Climate Advisor config entry from version 14 to 15")
        new_data = {**config_entry.data}
        comfort_heat = new_data.get("comfort_heat", 70.0)
        comfort_cool = new_data.get("comfort_cool", 75.0)
        setback_heat = new_data.get("setback_heat", 60.0)
        setback_cool = new_data.get("setback_cool", 80.0)
        new_data.setdefault(
            CONF_SLEEP_HEAT,
            max(setback_heat + 0.1, comfort_heat - DEFAULT_SETBACK_DEPTH_F),
        )
        new_data.setdefault(
            CONF_SLEEP_COOL,
            min(setback_cool - 0.1, comfort_cool + DEFAULT_SETBACK_DEPTH_COOL_F),
        )
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=15)
        _LOGGER.info("Migration to version 15 complete")

    if config_entry.version == 15:
        _LOGGER.info("Migrating Climate Advisor config entry from version 15 to 16")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_THRESHOLD_HOT, DEFAULT_THRESHOLD_HOT)
        new_data.setdefault(CONF_THRESHOLD_WARM, DEFAULT_THRESHOLD_WARM)
        new_data.setdefault(CONF_THRESHOLD_MILD, DEFAULT_THRESHOLD_MILD)
        new_data.setdefault(CONF_THRESHOLD_COOL, DEFAULT_THRESHOLD_COOL)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=16)
        _LOGGER.info("Migration to version 16 complete")

    if config_entry.version == 16:
        _LOGGER.info("Migrating Climate Advisor config entry from version 16 to 17")
        new_data = {**config_entry.data}
        if new_data.get(CONF_FAN_MODE) == FAN_MODE_BOTH:
            new_data[CONF_FAN_MODE] = FAN_MODE_WHOLE_HOUSE
            _LOGGER.warning("fan_mode 'both' is no longer supported — migrated to 'whole_house_fan'")
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=17)
        _LOGGER.info("Migration to version 17 complete")

    if config_entry.version == 17:
        _LOGGER.info("Migrating Climate Advisor config entry from version 17 to 18")
        new_data = {**config_entry.data}
        new_data.setdefault(CONF_DEFAULT_TOU_LEAD_MINUTES, DEFAULT_TOU_LEAD_MINUTES)
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=18)
        _LOGGER.info("Migration to version 18 complete")

    if config_entry.version == 18:
        _LOGGER.info("Migrating Climate Advisor config entry from version 18 to 19")
        # Issue #808: config entries created before the duplicate-zone guard
        # existed have unique_id=None, which makes _abort_if_unique_id_configured()
        # a no-op for them — backfill it from climate_entity so the guard
        # actually protects installs upgrading from a pre-0.7.1 version, not
        # just fresh installs created after it.
        new_data = {**config_entry.data}
        climate_entity = new_data.get("climate_entity")
        existing_unique_id = getattr(config_entry, "unique_id", None)
        new_unique_id = existing_unique_id or climate_entity

        other_entries = hass.config_entries.async_entries(DOMAIN)
        if isinstance(other_entries, list) and climate_entity:
            for other in other_entries:
                if (
                    getattr(other, "entry_id", None) != config_entry.entry_id
                    and getattr(other, "unique_id", None) == climate_entity
                ):
                    _LOGGER.warning(
                        "Zone '%s' shares climate_entity '%s' with another already-migrated "
                        "zone; only one will be resolvable by unique_id going forward. "
                        "Remove or repoint one of the duplicate zones in Settings -> "
                        "Devices & Services",
                        config_entry.entry_id,
                        climate_entity,
                    )
                    break

        hass.config_entries.async_update_entry(config_entry, data=new_data, version=19, unique_id=new_unique_id)
        _LOGGER.info("Migration to version 19 complete")

    if config_entry.version == 19:
        _LOGGER.info("Migrating Climate Advisor config entry from version 19 to 20")
        # Issue #817 Part 3: on a multi-zone install, every zone independently sending its own
        # briefing push/email spams the same person with one copy per zone. Backfill the new
        # per-zone gate so exactly one already-configured zone defaults to notifying — the
        # stably-first one, via the same helper config_flow.py uses for a brand-new zone
        # (zone_registry.default_briefing_notifications_enabled — DRY, one implementation of
        # "pick the stably-first zone" for both callers). Single-zone installs keep sending
        # (unchanged behavior, matching every prior migration's preserve-current-behavior
        # precedent); multi-zone installs get True on the stably-first zone, False on the rest.
        new_data = {**config_entry.data}
        new_data.setdefault(
            CONF_BRIEFING_NOTIFICATIONS_ENABLED,
            zone_registry.default_briefing_notifications_enabled(hass, config_entry.entry_id),
        )
        # unique_id explicitly forwarded unchanged (not omitted) — this migration has nothing
        # to do with zone identity, only notification defaults; passing it through avoids any
        # ambiguity about whether an omitted kwarg here could reset it.
        hass.config_entries.async_update_entry(
            config_entry, data=new_data, version=20, unique_id=config_entry.unique_id
        )
        _LOGGER.info("Migration to version 20 complete")

    if config_entry.version == 20:
        _LOGGER.info("Migrating Climate Advisor config entry from version 20 to 21")
        new_data = _migrate_ai_settings_v21(hass, config_entry)
        hass.config_entries.async_update_entry(
            config_entry, data=new_data, version=21, unique_id=config_entry.unique_id
        )
        _LOGGER.info("Migration to version 21 complete")

    if config_entry.version == 21:
        _LOGGER.info("Migrating Climate Advisor config entry from version 21 to 22")
        new_data = _migrate_ai_settings_v22(hass, config_entry)
        hass.config_entries.async_update_entry(
            config_entry, data=new_data, version=22, unique_id=config_entry.unique_id
        )
        _LOGGER.info("Migration to version 22 complete")

    return True


def _ai_v21_values(values: dict) -> dict:
    """Issue #1336: a set of AI values in their v21 form — the provider named, ``high`` reasoning as ``medium``."""
    out = dict(values)
    if out:
        out[CONF_AI_PROVIDER] = ai_settings_sync.provider_of(out)
    if out.get(CONF_AI_REASONING_EFFORT) == AI_REASONING_HIGH:
        out[CONF_AI_REASONING_EFFORT] = AI_REASONING_MEDIUM
    return out


def _ai_named_provider(values: dict) -> dict:
    """Issue #1336: AI values with only the new ``ai_provider`` key filled in.

    Used to decide whether a zone's own originals need a backup: naming the provider is not a change the
    occupant made, so it alone does not create a second copy of the zone's settings (and key).
    """
    out = dict(values)
    if out:
        out[CONF_AI_PROVIDER] = ai_settings_sync.provider_of(out)
    return out


def _migrate_ai_settings_v21(hass: HomeAssistant, config_entry: ConfigEntry) -> dict:
    """The v20 -> v21 data of one zone (Issue #1336): AI settings become install-wide.

    Occupant view: a zone's AI settings now apply to every zone. When exactly one zone had AI on, every zone
    gets its settings (and the Investigator); when several had different settings, the stably-first zone's
    are kept and a Repairs notice says so. A zone with a Claude key stays on built-in Claude; others get Home
    Assistant AI Task. Reasoning "high" becomes "medium".

    Nothing stored is lost: ``ai_settings_sync.unified_entry_data`` backs up a zone's own original AI values
    under ``AI_SETTINGS_BACKUP_KEY`` whenever they differ from the values it now holds. Every zone is judged by
    its ORIGINAL values (the backup once it has one), so the outcome does not depend on which zone migrates
    first.
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    if not isinstance(entries, list) or not entries:
        entries = [config_entry]
    # The data of this entry as it is now (earlier hops may have changed it); siblings as stored.
    entries_data = [config_entry.data if e.entry_id == config_entry.entry_id else e.data for e in entries]
    values, conflict = ai_settings_sync.pick_install_ai_values(entries_data, _ai_v21_values)

    if values is None:
        # No zone has AI configured: this zone's own values, in their v21 form.
        own = ai_settings_sync.extract_ai_values(config_entry.data, ai_settings_sync.V21_SHARED_KEYS)
        new_data = (
            ai_settings_sync.unified_entry_data(config_entry.data, _ai_v21_values(own), _ai_named_provider)
            if own
            else dict(config_entry.data)
        )
        _LOGGER.info("AI settings migrated: no zone has AI configured — zone keeps its own values")
        return new_data

    install_values = _ai_v21_values(values)
    new_data = ai_settings_sync.unified_entry_data(config_entry.data, install_values, _ai_named_provider)
    winner = next(
        (
            e
            for e in entries
            if ai_settings_sync.was_ai_configured_v21(
                ai_settings_sync.original_ai_values(
                    config_entry.data if e.entry_id == config_entry.entry_id else e.data
                )
            )
        ),
        config_entry,
    )
    winner_title = str(getattr(winner, "title", None) or winner.entry_id)
    _LOGGER.info(
        "AI settings migrated: install-wide values from zone %s provider=%s backed_up=%s conflict=%s",
        winner_title,
        install_values.get(CONF_AI_PROVIDER),
        AI_SETTINGS_BACKUP_KEY in new_data,
        conflict,
    )
    if conflict:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_AI_SETTINGS_UNIFIED,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_AI_SETTINGS_UNIFIED,
            translation_placeholders={"zone": winner_title},
        )
    return new_data


def _migrate_ai_settings_v22(hass: HomeAssistant, config_entry: ConfigEntry) -> dict:
    """The v21 -> v22 data of one zone (Issue #1650): the built-in Claude client is removed.

    Occupant view: the AI Investigator keeps running through Home Assistant AI Task. A zone that used built-in
    Claude with a key keeps AI switched on, now on AI Task with no entity chosen (Home Assistant's preferred AI Task
    entity, else the plain non-AI report), and a persistent Repairs notice asks the occupant to choose an AI Task
    entity. A zone that had AI on with no key was not running AI, so AI is switched off, as it effectively was.
    The API key and every other built-in Claude setting (model, reasoning, response length, creativity, monthly
    budget) is removed, from the entry and from its v21 backup of the zone's own original AI values.
    """
    data = dict(config_entry.data)
    was_builtin = ai_settings_sync.provider_of(data) == AI_PROVIDER_BUILTIN_CLAUDE and bool(data.get(CONF_AI_ENABLED))
    had_key = bool(data.get(CONF_AI_API_KEY))
    data = _without_retired_ai_keys(data)
    if was_builtin and had_key:
        data.setdefault(CONF_AI_TASK_ENTITY, DEFAULT_AI_TASK_ENTITY)
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_BUILTIN_CLAUDE_REMOVED,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_BUILTIN_CLAUDE_REMOVED,
        )
        _LOGGER.warning(
            "Built-in Claude was removed: zone %s now uses Home Assistant AI Task; choose an AI Task entity in the "
            "AI settings",
            config_entry.title,
        )
    elif was_builtin:
        data[CONF_AI_ENABLED] = False
        _LOGGER.info(
            "Built-in Claude was removed: zone %s had AI on without an API key, so AI stays off", config_entry.title
        )
    return data


def _update_builtin_claude_removed_issue(hass: HomeAssistant, *, removing_entry_id: str | None = None) -> None:
    """Delete the "built-in Claude was removed" notice once the occupant has answered it (Issue #1650).

    Answered means every zone has AI off or an AI Task entity chosen, or Home Assistant has a preferred AI Task
    entity. Checked on every setup, so the notice clears on the setup after the occupant's choice, and when a zone is
    deleted (``removing_entry_id``, which HA still lists while it removes it), so it never outlives the last zone.
    """
    if ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BUILTIN_CLAUDE_REMOVED) is None:
        return
    entries = [e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != removing_entry_id]
    answered = all(not e.data.get(CONF_AI_ENABLED) or e.data.get(CONF_AI_TASK_ENTITY) for e in entries)
    if answered or preferred_ai_task_entity(hass):
        ir.async_delete_issue(hass, DOMAIN, ISSUE_BUILTIN_CLAUDE_REMOVED)


def _panel_asset_hash(frontend_path: Path) -> str:
    """The panel's ?v= version: a hash of every file in the frontend folder (blocking reads: call in the executor).

    Issue #1934: the pages pass this version on to every script, stylesheet and translation file they load, so it has
    to change whenever any of those files changes. It covers every regular file (pages, scripts, stylesheets, the
    bundled libraries and the catalogs under i18n/), each with its relative path, walked in sorted order so the
    result is stable. Before, only the two pages, the i18n runtime and the catalogs were covered (Issue #1341): an
    update that changed only nd_rooms.js kept the old version, and the browser ran the new page with the old script.
    """
    digest = hashlib.md5(usedforsecurity=False)
    if frontend_path.is_dir():
        files = sorted(p for p in frontend_path.rglob("*") if p.is_file())
        for path in files:
            digest.update(path.relative_to(frontend_path).as_posix().encode("utf-8") + b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()[:8]


def _bedroom_room_name(hass: HomeAssistant, sensor: object) -> str:
    """The name for a bedroom room added from the sleep sensor: the sensor's own name, else "Bedroom"."""
    if not isinstance(sensor, str) or not sensor:
        return "Bedroom"
    state = hass.states.get(sensor)
    if state is not None and state.name:
        return str(state.name)
    reg_entry = er.async_get(hass).async_get(sensor)
    if reg_entry is not None and (reg_entry.name or reg_entry.original_name):
        return str(reg_entry.name or reg_entry.original_name)
    return "Bedroom"


def _reconcile_bedroom_room(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Make the Rooms list agree with the sleep-sensor key (Issue #1353 step 4); the migration of an older entry.

    The bedroom sensor becomes one Rooms entry, "drives both, during sleep", with today's behaviour; the old key stays
    (an older release keeps the bedroom sensor). The key wins when the two disagree: it was written last, by the
    Temperature Sources step or by an older release (``room_steering.reconcile_sleep_room``). No version bump: the
    rooms list is additive and older releases ignore the fields. Never raises into setup.
    """
    raw = entry.data.get(rooms.CONF_ROOMS, [])
    stored = rooms.stored_rooms(entry.data)
    if not isinstance(raw, list) or len(stored) != len(raw):
        # A list that does not read cleanly is never rewritten (that would drop what we cannot read); the old key
        # alone keeps the bedroom sensor working.
        _LOGGER.warning("Rooms list does not read cleanly; the bedroom room check is skipped and nothing is written")
        return
    try:
        sleep_entity = entry.data.get("sleep_indoor_temp_entity")
        updated = room_steering.reconcile_sleep_room(
            stored,
            sleep_entity,
            new_id=lambda: uuid.uuid4().hex,
            name=_bedroom_room_name(hass, sleep_entity),
            max_rooms=rooms.MAX_ROOMS,
            max_name_length=rooms.ROOM_NAME_MAX_LENGTH,
        )
    except Exception:  # noqa: BLE001 - a malformed list must never stop the zone from starting
        _LOGGER.warning("Bedroom room check failed; the bedroom sensor keeps working as set", exc_info=True)
        return
    if updated is None:
        return
    hass.config_entries.async_update_entry(entry, data={**entry.data, rooms.CONF_ROOMS: updated})
    _LOGGER.info("Rooms list updated to match the bedroom sensor: rooms=%d", len(updated))


def _take_home_location(hass: HomeAssistant) -> None:
    """Give the house models the home's location (Issue #2134). The location itself is never logged."""
    if real_sun.set_home(getattr(hass.config, "latitude", None), getattr(hass.config, "longitude", None)):
        _LOGGER.info(
            "Indoor forecast: %s",
            "using the real sun for the home's location and date"
            if real_sun.home_known()
            else "the home's location is not set in Home Assistant, so a fixed 10-hour sun is used",
        )


async def async_setup_entry(hass: HomeAssistant, entry: ClimateAdvisorConfigEntry) -> bool:
    """Set up Climate Advisor from a config entry."""
    # Issue #578: capture real WARNING+/ERROR log records for the AI
    # Investigator's "System Errors/Warnings" section (see log_capture.py).
    # Install-wide, so under its own hass.data key (Issue #1639: the zones themselves are entry.runtime_data).
    log_capture.install(hass)

    # Issue #2134: the house models use the real sun of the home's location; install-wide, like Home Assistant's own.
    _take_home_location(hass)

    @callback
    def _location_may_have_changed(_event: Event) -> None:
        _take_home_location(hass)

    entry.async_on_unload(hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, _location_may_have_changed))

    # Issue #1341: read the translation catalogs (blocking file reads) once, in the executor, before
    # anything renders. Issue #1673: ``async_setup`` already loaded them before any zone; this call is a no-op
    # then, and waits (never skips) if another zone's load is still running. ``ensure_catalogs`` never raises,
    # records the attempt and is a no-op afterwards, so a failed load (bad JSON, missing file, mismatched index)
    # never stops setup and never retries inside the event loop: rendering then falls back (English, then the key).
    await hass.async_add_executor_job(i18n.ensure_catalogs)

    # Issue #812: one-time migration off the old domain-wide (unscoped)
    # issue ids. Any install with an open Repairs card raised under the OLD
    # "weather_entity_not_found"/"reload_needed" ids (pre-#812) would
    # otherwise have that card orphaned forever, since the new entry-scoped
    # create/delete calls below never touch it. async_delete_issue() is
    # documented as a no-op if the issue doesn't exist (see
    # homeassistant/helpers/issue_registry.py: IssueRegistry.async_delete()
    # does `self.issues.pop((domain, issue_id), None)`), so this is safe to
    # run unconditionally on every zone's setup, not just once.
    ir.async_delete_issue(hass, DOMAIN, "weather_entity_not_found")
    ir.async_delete_issue(hass, DOMAIN, "reload_needed")

    # Issue #1880 (Home Assistant's Repairs pattern): the "Ambiguous zone selection" card is no longer deleted at
    # every setup (Issue #813 did that, so a reload brought back a card the occupant had ignored). It is deleted
    # when its problem is gone: no request without a zone for ZONE_AMBIGUOUS_QUIET_DAYS (each zone's 5-minute tick,
    # zone_registry.expire_ambiguous_issue) or the install is down to one zone, checked here too so a card left on
    # a single-zone install clears at the next start.
    if zone_registry.active_zone_count(hass) <= 1:
        zone_registry.clear_ambiguous_issue(hass)

    # Issue #573: any setup (reload or HA restart) means whatever was saved via
    # the options flow is now the active config — clear the "reload needed"
    # notice raised by ClimateAdvisorOptionsFlow._commit_section(). Entry-scoped
    # (Issue #812) so this only clears THIS zone's own notice.
    ir.async_delete_issue(hass, DOMAIN, f"reload_needed_{entry.entry_id}")

    # Issue #1650: the "built-in Claude was removed" notice clears once the occupant has chosen an AI Task entity.
    _update_builtin_claude_removed_issue(hass)

    # Defer weather entity validation until HA is fully started so all
    # entities are loaded — avoids false "not found" on startup race.
    async def _validate_weather_entity(_hass: HomeAssistant) -> None:
        weather_entity = entry.data.get("weather_entity", "")
        if not hass.states.get(weather_entity):
            resolved = _resolve_weather_entity(hass, weather_entity)
            if resolved and resolved != weather_entity:
                _LOGGER.info(
                    "Weather entity '%s' not found — auto-resolved to '%s'",
                    weather_entity,
                    resolved,
                )
                hass.config_entries.async_update_entry(entry, data={**entry.data, "weather_entity": resolved})
                ir.async_delete_issue(hass, DOMAIN, f"weather_entity_not_found_{entry.entry_id}")
                # Issue #1102 (F7): schedule, never await, a reload from inside setup —
                # awaiting async_reload here waits on this entry's own setup lock
                # (self-deadlock), and HA documents async_schedule_reload for integrations.
                hass.config_entries.async_schedule_reload(entry.entry_id)
            else:
                # Issue #812: entry-scoped issue_id + data={"entry_id": ...}
                # so a multi-zone install's Repairs "Fix" targets THIS zone
                # specifically — see repairs.py's WeatherEntityRepairFlow/
                # _resolve_target_entry().
                ir.async_create_issue(
                    hass,
                    DOMAIN,
                    f"weather_entity_not_found_{entry.entry_id}",
                    is_fixable=True,
                    is_persistent=True,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key="weather_entity_not_found",
                    translation_placeholders={"entity_id": weather_entity},
                    data={"entry_id": entry.entry_id},
                )
                _LOGGER.error(
                    "Weather entity '%s' not found — open Settings > System > Repairs "
                    "and click Fix to select the correct entity",
                    weather_entity,
                )
        else:
            ir.async_delete_issue(hass, DOMAIN, f"weather_entity_not_found_{entry.entry_id}")

    # Issue #1102 (F6): HA's async_at_started runs now if HA is already running (a reload)
    # or once on EVENT_HOMEASSISTANT_STARTED (first boot). Its cancel goes to the entry's
    # on_unload, so a STARTED listener can no longer outlive an unload of this entry.
    entry.async_on_unload(async_at_started(hass, _validate_weather_entity))

    # Issue #1353 step 4: the bedroom (sleep) sensor is one Rooms entry; make the list agree with the old key first.
    _reconcile_bedroom_room(hass, entry)

    # Issue #1986: a room zone runs with its main zone's home/away and high-cost hours; every other zone with its own.
    coordinator = ClimateAdvisorCoordinator(hass, linked_zones_live.settings_for(hass, entry), entry_id=entry.entry_id)

    # Restore persisted state from last run (before setup registers listeners)
    await coordinator.async_restore_state()

    # Set up scheduled events and listeners
    await coordinator.async_setup()

    # Perform initial data fetch
    await coordinator.async_config_entry_first_refresh()

    # Issue #1639 (quality scale runtime-data): the zone's coordinator lives on its own config entry. Home Assistant
    # drops it again when the entry unloads, and zone_registry lists a zone only while its entry is LOADED, so an
    # unloaded, reloading or failed zone is never answered from a stale coordinator.
    entry.runtime_data = coordinator

    # Issue #890: Settings saves the wake-up time and bedtime to the entry without a reload; this applies a saved
    # change to the running zone (timers re-armed, plans follow) and to the time entities. It never reloads the entry.
    entry.async_on_unload(entry.add_update_listener(_async_apply_schedule_times))

    # Issue #813 correction: this used to unconditionally raise
    # zone_resolution_ambiguous here just because a 2nd zone was loaded, with
    # a comment claiming it was "the persistent half of the same signal" as
    # get_default_coordinator()'s WARNING log. That was false — this fired at
    # every setup regardless of whether get_default_coordinator() had ever
    # actually been asked to guess. Combined with #812/#820 closing off the
    # dashboard's own ambiguous-fallback paths, that meant every multi-zone
    # install permanently showed "Ambiguous zone selection" in Repairs even
    # when no ambiguity could occur anymore — the user correctly flagged
    # still seeing this after #812 shipped. The issue is now raised from
    # inside zone_registry.get_default_coordinator() itself, at the exact
    # moment (and only when) it actually resolves an ambiguous fallback —
    # same throttle token as its WARNING log line, so the two stay in
    # lockstep by construction instead of by two independently-maintained
    # conditions. See zone_registry.py's get_default_coordinator().

    linked_zones_live.update_rooms(hass, entry.entry_id)  # Issue #1986: this zone's rooms take what changed here
    linked_zones_live.follow_arrival(hass, entry)  # Issue #1981: and this zone, as a room, the expected arrival
    if linked_zones.main_zone_id(entry.data) is not None:
        ir.async_delete_issue(hass, DOMAIN, linked_zones_live.removed_issue_id(entry.entry_id))

    # Set up sensor platform
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    linked_zones_live.decide_anew(hass, entry.data, entry.entry_id, "zone loaded")  # Issue #1986

    # Issue #1637 (quality scale action-setup): the six zone-scoped services are registered once, in
    # async_setup() (services.py), not here.

    # Issue #796 Gap 6: register the shared REST API views and dashboard panel
    # ONCE, domain-wide, on whichever zone's async_setup_entry() runs first —
    # (the services, unlike these, are registered in async_setup(), #1637).
    # This is a deliberate architectural choice, not just a crash-avoidance
    # patch: docs/multi-zone-spec.md's "Resolved Questions" section already
    # designs the future dashboard zone selector as ONE panel with an
    # entry_id-driven selector row, not one physical panel per zone — so
    # "register once, guarded" is the fix that matches where the dashboard is
    # headed, not a stopgap that per-entry-unique URLs would later need to be
    # unwound.
    #
    # This guard also fully closes Gap 6's safety concern independent of
    # PR3's (deliberately not run — see docs/multi-zone-spec.md Gap 6/PR3)
    # empirical question of whether a duplicate frontend_url_path registration
    # raises AFTER a coordinator's control loop is already live: with this
    # guard, a second-and-later zone's setup never attempts the registration
    # at all, so that specific crash-after-control-loop-start scenario cannot
    # occur regardless of PR3's unconfirmed answer. The try/except below is a
    # second line of defense only, in case this guard's own assumption is
    # ever violated (e.g. hass.data was reset without HA's internal
    # panel/view registries also being reset).
    if not hass.data.get(_PANEL_HASS_DATA_KEY):
        # Wrapped in zone_scope() so the warning below (and any future log line
        # added to this block) attributes to the zone whose async_setup_entry()
        # actually ran it, instead of falling back to "unknown zone" — the
        # coordinator for this zone is already on entry.runtime_data as of the
        # assignment above, so its zone_label is fully resolvable here.
        with log_capture.zone_scope(coordinator.zone_label):
            try:
                # Register REST API views for the dashboard panel
                for view_cls in (*API_VIEWS, *DASHBOARD_VIEWS, *ZONELESS_VIEWS):
                    hass.http.register_view(view_cls())

                # Register dashboard panel (iframe serving frontend/entry.html, which opens new_dashboard.html)
                frontend_path = Path(__file__).parent / "frontend"
                from homeassistant.components.http import StaticPathConfig

                await hass.http.async_register_static_paths(
                    [StaticPathConfig(PANEL_URL, str(frontend_path), cache_headers=False)]
                )
                from homeassistant.components.frontend import async_register_built_in_panel

                _panel_hash = await hass.async_add_executor_job(_panel_asset_hash, frontend_path)
                async_register_built_in_panel(
                    hass,
                    "iframe",
                    sidebar_title="Climate Advisor",
                    sidebar_icon="mdi:thermostat",
                    frontend_url_path=PANEL_FRONTEND_PATH,
                    require_admin=False,
                    config={"url": f"{PANEL_URL}/entry.html?v={_panel_hash}"},
                )
            except Exception as err:  # noqa: BLE001 — see comment above: any failure here
                # means the shared panel/views are already registered by another
                # zone (or something HA-internal we can't predict without PR3's
                # unrun empirical spike) — treated as expected, not fatal, so a
                # second zone's setup still completes successfully.
                _LOGGER.warning(
                    "Panel registration skipped: already registered by another zone entry_id=%s reason=%s",
                    entry.entry_id,
                    err,
                )
            finally:
                # Set unconditionally (success or handled failure): either this
                # zone just registered the shared resources, or we've determined
                # they're already registered elsewhere — either way, no later
                # zone's setup should attempt this again.
                hass.data[_PANEL_HASS_DATA_KEY] = True

    # Issue #1930: after the static path above exists (set up by this zone or an earlier one).
    _register_rooms_card(hass)

    _LOGGER.info("Climate Advisor v%s loaded successfully", VERSION)
    return True


async def _async_apply_schedule_times(hass: HomeAssistant, entry: ClimateAdvisorConfigEntry) -> None:
    """Apply a saved wake-up time / bedtime to the running zone (Issue #890); no reload, ever."""
    coordinator = entry.runtime_data
    if coordinator.awake is not None:
        coordinator.awake.apply_setting(entry.data)  # Issue #2008: before the normal times behind it
    for part in zone_parts(coordinator):
        part.apply_setting(entry.data)
    for key in SCHEDULE_TIME_KEYS:
        value = entry.data.get(key)
        if value:
            coordinator.apply_schedule_time(key, value)
    # Issue #1546: the heat source selector, saved in Settings or by the select entity, also applies live.
    coordinator.sources.apply_heat_source(entry.data.get(CONF_HEAT_SOURCE))
    # Issue #1983: the backup takeover delay applies live too (a running wait is re-armed for the time left).
    coordinator.sources.apply_backup_takeover(entry.data)
    coordinator.sources.switch_back.apply_setting(entry.data)  # and the wait before switching back
    # Issue #1985: each thermostat's "When away" choice applies live too (re-planned at once while nobody is home).
    coordinator.away_off.apply_choice(entry.data)
    coordinator.occupancy.apply_away_delay(entry.data)
    coordinator.apply_linked_settings(entry.data)  # Issue #1986: who goes first, what heats the house
    # Issue #1882: the fireplace blower option applies live too.
    coordinator.fireplace.apply_blower_circulation(
        entry.data.get(CONF_FIREPLACE_BLOWER_CIRCULATION, DEFAULT_FIREPLACE_BLOWER_CIRCULATION)
    )
    # Issue #1892: the fireplace heat-hold option applies live too (re-planned at once mid-fire).
    coordinator.fireplace.apply_heat_hold(entry.data.get(CONF_FIREPLACE_HEAT_HOLD, DEFAULT_FIREPLACE_HEAT_HOLD))
    # Issue #1915: the comfort, away, sleep and vacation temperatures (Configure or their number entities) apply live.
    coordinator.apply_temperature_settings(entry.data)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A zone was deleted: remove its storage files and its own Repairs issues.

    Occupant view: after deleting a zone, nothing of it is left behind: no state, learning, chart log or
    forecast archive file on the SD card, and no Repairs card offering to "fix" a zone that no longer exists.
    HA calls this after ``async_unload_entry`` (which already ran the final save), and only on deletion, not
    on a reload or settings save. Never raises: a failed delete is logged and must not block the removal.
    """
    for issue_id in (
        f"weather_entity_not_found_{entry.entry_id}",
        f"reload_needed_{entry.entry_id}",
        f"{ISSUE_THERMOSTAT_RECALIBRATION}_{entry.entry_id}",  # Issue #1676
        f"{ISSUE_THERMAL_LEARNING_PAUSED}_{entry.entry_id}",  # Issue #1545
        f"{ISSUE_WEATHER_NO_FORECAST}_{entry.entry_id}",  # Issue #1860
        linked_zones_live.removed_issue_id(entry.entry_id),  # Issue #1986
    ):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    awake_schedule_live.delete_notices(hass, entry.entry_id)  # Issue #2055
    linked_zones_live.unlink_rooms(hass, entry)  # Issue #1986: its rooms become ordinary zones, with a notice
    linked_zones_live.decide_anew(hass, entry.data, entry.entry_id, "zone deleted")
    _update_builtin_claude_removed_issue(hass, removing_entry_id=entry.entry_id)  # Issue #1650
    # Issue #1880: the install is down to one zone: the "Ambiguous zone selection" card's problem is gone.
    if zone_registry.active_zone_count(hass, excluding=entry.entry_id) <= 1:
        zone_registry.clear_ambiguous_issue(hass)
    # Issue #1546: the zone's manual-change grace deadlines (kept across a reload) go with it.
    grace_stores = hass.data.get(f"{DOMAIN}_source_grace")
    if isinstance(grace_stores, dict):
        grace_stores.pop(entry.entry_id, None)
    try:
        await hass.async_add_executor_job(
            remove_entry_scoped_files, Path(hass.config.config_dir), entry.entry_id, ENTRY_SCOPED_FILES
        )
    except Exception:  # noqa: BLE001 - removal of a zone must never fail on cleanup
        _LOGGER.exception("Climate Advisor: could not clean up files of removed zone %s", entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ClimateAdvisorConfigEntry) -> bool:
    """Unload a Climate Advisor config entry."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data
    await coordinator.async_shutdown()
    # Issue #1639: the zones still loaded besides this one. HA has already moved this entry to
    # UNLOAD_IN_PROGRESS, so it is not in async_loaded_entries(); it is excluded by id as well, so the count does
    # not depend on that ordering.
    remaining = [eid for eid in zone_registry.loaded_zones(hass) if eid != entry.entry_id]
    if entry.disabled_by is not None:
        coordinator.linked_group.release()  # Issue #1986: its rooms are on their own
        linked_zones_live.update_rooms(hass, entry.entry_id)  # and no longer follow it
        linked_zones_live.decide_anew(hass, entry.data, entry.entry_id, "zone disabled")

    # Issue #796 Transitional Safety Window: clear side of the zone_resolution_ambiguous Repairs issue once the
    # install is down to one zone. Issue #1880: counted from the configured, not-disabled zones (this one included),
    # not from the zones still loaded, so reloading one zone of a two-zone install (remaining loaded = 1) does not
    # delete a card the occupant ignored. Disabling a zone counts it out (disabled_by is set before the unload); a
    # deletion is handled in async_remove_entry, where the deleted zone is already out of the list.
    if zone_registry.active_zone_count(hass) <= 1:
        zone_registry.clear_ambiguous_issue(hass)

    # The log-capture handler is process-wide, not per-entry — only detach it
    # once no other config entries (this integration is effectively single-
    # instance, but guard the general case) are still using it.
    if not remaining:
        log_capture.uninstall(hass)

        # Issue #1637: the six zone-scoped services are NOT removed here any more. They are registered once
        # in async_setup() and live as long as Home Assistant (quality scale action-setup); a call naming an
        # unloaded zone fails with the translated unknown_zone error.

        # Issue #796 Gap 8: the dashboard panel and REST API views are
        # domain-wide shared resources
        # (Gap 6) — remove them only once the LAST zone is gone, not on every
        # unload. Previously unconditional (fired on every unload regardless
        # of remaining zones), which would strand a surviving zone with no
        # dashboard/API access at all until its own entry happened to reload.
        from homeassistant.components.frontend import async_remove_panel

        async_remove_panel(hass, PANEL_FRONTEND_PATH)
        # Clear the registration flag so a later zone (re-added after the
        # last one was removed) re-registers the shared panel/views instead
        # of finding a stale "already registered" flag from this now-torn-down
        # instance.
        hass.data.pop(_PANEL_HASS_DATA_KEY, None)
        # Issue #1336: the install-wide AI client goes with the last zone, like the panel.
        hass.data.pop(AI_SHARED_DATA_KEY, None)

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    return unload_ok
