"""Config flow for Climate Advisor integration."""

from __future__ import annotations

import logging
import math
import re
import sys
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from homeassistant import config_entries
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import selector, translation

from . import (
    ai_settings_sync,
    forecast_source,
    i18n,
    linked_group,
    linked_zones,
    linked_zones_live,
    prediction_engines,
    reauth,
    room_steering,
    room_targets,
    room_tracker,
    rooms,
    zone_registry,
)
from .awake_schedule import build_plan, check_week
from .awake_schedule_text import finding_msg, own_times_msg
from .comfort_periods import CONF_COMFORT_PERIODS, MAX_COMFORT_PERIODS, placed
from .const import (
    AI_BACKEND_OPENAI_COMPATIBLE,
    AI_PROVIDER_HA_AI_TASK,
    AWAKE_SCHEDULE_DOCS_URL,
    COMPANION_SENSOR_AUTO,
    COMPANION_SENSOR_OFF,
    CONF_AI_AUTO_REQUESTS_PER_DAY,
    CONF_AI_BACKEND,
    CONF_AI_ENABLED,
    CONF_AI_ENDPOINT_API_KEY,
    CONF_AI_ENDPOINT_MAX_TOKENS,
    CONF_AI_ENDPOINT_MODEL,
    CONF_AI_ENDPOINT_URL,
    CONF_AI_INVESTIGATOR_ENABLED,
    CONF_AI_INVESTIGATOR_RPD,
    CONF_AI_MANUAL_REQUESTS_PER_DAY,
    CONF_AI_TASK_ENTITY,
    CONF_ARRIVAL_GRACE_MINUTES,
    CONF_AUTOMATION_GRACE_NOTIFY,
    CONF_AUTOMATION_GRACE_PERIOD,
    CONF_AWAKE_SCHEDULE_ENTITY,
    CONF_AWAKE_START_EARLY,
    CONF_AWAY_DELAY_MINUTES,
    CONF_AWAY_STRATEGY_MAIN,
    CONF_AWAY_STRATEGY_SECOND,
    CONF_BACKUP_TAKEOVER,
    CONF_BACKUP_TAKEOVER_DELAY,
    CONF_BACKUP_TAKEOVER_MARGIN_F,
    CONF_BLOWER_BALANCE_LEARNING,
    CONF_BLOWER_BALANCE_RUNS,
    CONF_BLOWER_BALANCE_START_SPREAD_F,
    CONF_BLOWER_TRIALS_WHEN_HOME,
    CONF_BRIEFING_NOTIFICATIONS_ENABLED,
    CONF_COOL_LOCKOUT_OUTDOOR_TEMP,
    CONF_COOL_POWER_KW,
    CONF_EMAIL_BRIEFING,
    CONF_EMAIL_DOOR_WINDOW_PAUSE,
    CONF_EMAIL_ENTITY_HEALTH,
    CONF_EMAIL_FIREPLACE,
    CONF_EMAIL_FIREPLACE_HEAT,
    CONF_EMAIL_GRACE_EXPIRED,
    CONF_EMAIL_GRACE_REPAUSE,
    CONF_EMAIL_INDOOR_BLIND_FAN,
    CONF_EMAIL_OCCUPANCY_HOME,
    CONF_EMAIL_OVERRIDE_SELF_RESOLVED,
    CONF_EMITTER_OVERSHOOT_CONTROL,
    CONF_ENERGY_RATE,
    CONF_FAN_ENTITY,
    CONF_FAN_MIN_RUNTIME_PER_HOUR,
    CONF_FAN_MODE,
    CONF_FAN_REMOTE_ENTITY,
    CONF_FAN_STATE_ENTITY,
    CONF_FAN_STATE_FEEDBACK,
    CONF_FIREPLACE_BLOWER_CIRCULATION,
    CONF_FIREPLACE_ENTITY,
    CONF_FIREPLACE_HEAT_HOLD,
    CONF_FIREPLACE_OFF_WHEN_AWAY,
    CONF_FIREPLACE_ROOM_SENSOR,
    CONF_GITHUB_REPO,
    CONF_GITHUB_TOKEN,
    CONF_GUEST_TOGGLE,
    CONF_GUEST_TOGGLE_INVERT,
    CONF_HEAT_LOCKOUT_OUTDOOR_TEMP,
    CONF_HEAT_POWER_KW,
    CONF_HEAT_SOURCE,
    CONF_HEATING_OUTPUT_ENTITY,
    CONF_HEATING_SYSTEM,
    CONF_HOME_TOGGLE,
    CONF_HOME_TOGGLE_INVERT,
    CONF_HUMID_AIR_GUARD_CEILING_F,
    CONF_HUMID_AIR_GUARD_ENABLED,
    CONF_HUMID_OVERCOOL_ENABLED,
    CONF_HVAC_FAN_RESTRICT_MODE,
    CONF_HVAC_SEASON,
    CONF_INDOOR_HUMIDITY_ENTITY,
    CONF_LINKED_COOLING_ORDER,
    CONF_LINKED_FOLLOW_HIGH_COST,
    CONF_LINKED_FOLLOW_OCCUPANCY,
    CONF_LINKED_HEATING_ORDER,
    CONF_LINKED_HOUSE_HEATING,
    CONF_LINKED_MAIN_ZONE,
    CONF_LINKED_TURNS_WHEN_HOME,
    CONF_MAIN_SENSOR_LOCATION,
    CONF_MANUAL_GRACE_NOTIFY,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_NAT_VENT_SOFT_START_ENABLED,
    CONF_OUTDOOR_AIR_BLOCK_ENTITY,
    CONF_OUTDOOR_HUMIDITY_ENTITY,
    CONF_OVERRIDE_CONFIRM_PERIOD,
    CONF_PRIMARY_ENGINE,
    CONF_PUSH_BRIEFING,
    CONF_PUSH_DOOR_WINDOW_PAUSE,
    CONF_PUSH_ENTITY_HEALTH,
    CONF_PUSH_FIREPLACE,
    CONF_PUSH_FIREPLACE_HEAT,
    CONF_PUSH_GRACE_EXPIRED,
    CONF_PUSH_GRACE_REPAUSE,
    CONF_PUSH_HVAC_OUTPUT_STALL,
    CONF_PUSH_INDOOR_BLIND_FAN,
    CONF_PUSH_OCCUPANCY_HOME,
    CONF_PUSH_OVERRIDE_SELF_RESOLVED,
    CONF_ROOM_IDLE_MARGIN_F,
    CONF_SECOND_CLIMATE_ENTITY,
    CONF_SECOND_HEATING_SYSTEM,
    CONF_SECOND_MAIN_SENSOR_LOCATION,
    CONF_SENSOR_DEBOUNCE,
    CONF_SENSOR_POLARITY_INVERTED,
    CONF_SHADOW_ENGINE,
    CONF_SLEEP_INDOOR_HUMIDITY_ENTITY,
    CONF_SUNLIGHT_FORECAST_ENTITY,
    CONF_SWITCH_BACK_DELAY,
    CONF_TEMP_UNIT,
    CONF_THERMOSTAT_COMPANION_SENSOR,
    CONF_THERMOSTAT_RECAL_GUARD,
    CONF_THRESHOLD_COOL,
    CONF_THRESHOLD_HOT,
    CONF_THRESHOLD_MILD,
    CONF_THRESHOLD_WARM,
    CONF_VACATION_COOL,
    CONF_VACATION_HEAT,
    CONF_VACATION_TOGGLE,
    CONF_VACATION_TOGGLE_INVERT,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_LEVEL_ENTITY,
    CONF_VENTILATION_OUTDOOR_AIR_ENTITY,
    CONF_WELCOME_HOME_DEBOUNCE,
    DEFAULT_AI_AUTO_REQUESTS_PER_DAY,
    DEFAULT_AI_BACKEND,
    DEFAULT_AI_ENABLED,
    DEFAULT_AI_ENDPOINT_MAX_TOKENS,
    DEFAULT_AI_INVESTIGATOR_ENABLED,
    DEFAULT_AI_INVESTIGATOR_RPD,
    DEFAULT_AI_MANUAL_REQUESTS_PER_DAY,
    DEFAULT_AI_TASK_ENTITY,
    DEFAULT_ARRIVAL_GRACE_MINUTES,
    DEFAULT_AUTOMATION_GRACE_SECONDS,
    DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS,
    DEFAULT_BLOWER_BALANCE_LEARNING,
    DEFAULT_BLOWER_BALANCE_RUNS,
    DEFAULT_BLOWER_TRIALS_WHEN_HOME,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_EMITTER_OVERSHOOT_CONTROL,
    DEFAULT_FAN_MIN_RUNTIME_PER_HOUR,
    DEFAULT_FAN_MODE,
    DEFAULT_FIREPLACE_BLOWER_CIRCULATION,
    DEFAULT_FIREPLACE_HEAT_HOLD,
    DEFAULT_FIREPLACE_OFF_WHEN_AWAY,
    DEFAULT_HEATING_SYSTEM,
    DEFAULT_HUMID_AIR_GUARD_CEILING_F,
    DEFAULT_HUMID_AIR_GUARD_ENABLED,
    DEFAULT_HUMID_OVERCOOL_ENABLED,
    DEFAULT_HVAC_FAN_RESTRICT_MODE,
    DEFAULT_HVAC_SEASON,
    DEFAULT_MAIN_SENSOR_LOCATION,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DEFAULT_NAT_VENT_SOFT_START_ENABLED,
    DEFAULT_OVERRIDE_CONFIRM_SECONDS,
    DEFAULT_PRIMARY_ENGINE,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    DEFAULT_SHADOW_ENGINE,
    DEFAULT_SLEEP_COOL,
    DEFAULT_SLEEP_HEAT,
    DEFAULT_TEMP_UNIT,
    DEFAULT_THERMOSTAT_COMPANION_SENSOR,
    DEFAULT_THERMOSTAT_RECAL_GUARD,
    DEFAULT_THRESHOLD_COOL,
    DEFAULT_THRESHOLD_HOT,
    DEFAULT_THRESHOLD_MILD,
    DEFAULT_THRESHOLD_WARM,
    DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS,
    DOMAIN,
    ENGINE_NONE,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    GITHUB_API_BASE,
    HEATING_SYSTEM_OPTIONS,
    HVAC_FAN_RESTRICT_BOTH,
    HVAC_FAN_RESTRICT_COOL,
    HVAC_FAN_RESTRICT_HEAT,
    HVAC_SEASON_OPTIONS,
    MAIN_SENSOR_AT_THERMOSTAT,
    MAIN_SENSOR_REMOTE,
    MAX_ARRIVAL_GRACE_MINUTES,
    MAX_AWAY_DELAY_MINUTES,
    MAX_HUMID_AIR_GUARD_CEILING_F,
    MIN_AWAY_DELAY_MINUTES,
    MIN_HUMID_AIR_GUARD_CEILING_F,
    OUTDOOR_AIR_BLOCK_DOMAINS,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    TEMP_SOURCE_WEATHER_SERVICE,
    VENTILATION_LEVEL_DOMAINS,
    VENTILATION_SWITCH_DOMAINS,
    WHF_ENTITY_DOMAINS,
    github_repo_api_path,
    github_repo_valid,
)
from .indoor_temp import discover_companion_temp_sensors, forced_air_thermostats
from .safety_hold import AWAY_STRATEGY_OPTIONS, away_delay_minutes, away_strategy
from .schedule_read_back import example_msg, week_lines
from .schedule_times import (
    CONF_SLEEP_TIME,
    CONF_WAKE_TIME,
    DEFAULT_SCHEDULE_TIMES,
    SCHEDULE_TIME_KEYS,
    _normal_minute,
)
from .scheduler import (
    ALL_DAYS,
    APPLIES_TO_BOTH,
    APPLIES_TO_COOL,
    APPLIES_TO_HEAT,
    APPLIES_TO_VALUES,
    CONDITION_ENTITY_DOMAINS,
    COST_TAG_HIGH,
    DURING_LOWER,
    DURING_NORMAL,
    DURING_OFF,
    DURING_PERIOD_VALUES,
    LOWER_BY_DEFAULT_F,
    LOWER_BY_MAX_F,
    LOWER_BY_MIN_F,
    MAX_SCHEDULES,
    ON_ARRIVAL_STAY,
    ON_ARRIVAL_VALUES,
    SCHEDULE_FIELDS,
    SCHEDULE_TEMP_FIELDS,
    WEEKDAY_ABBREVS,
    _parse_hhmm,
    schedule_from_dict,
    schedule_limit_warnings,
    schedule_to_dict,
)
from .setpoint_combinations import (
    AWAY_OFF_STRATEGIES,
    SETPOINT_SANITY_MAX_F,
    SETPOINT_SANITY_MIN_F,
    away_full_off_warnings,
    away_off_blank_limit_warnings,
    safety_limit_errors,
    setpoint_combination_findings,
)
from .source_router import (
    BACKUP_TAKEOVER_OPTIONS,
    DEFAULT_HEAT_SOURCE,
    HEAT_SOURCE_OPTIONS,
    normalize_backup_takeover,
    normalize_heat_source,
)
from .source_switch_back import switch_back_delay_s
from .temperature import (
    CELSIUS,
    FAHRENHEIT,
    UNIT_SYMBOL,
    convert_delta,
    display_temp,
    from_fahrenheit,
    ha_system_unit,
    to_fahrenheit,
)
from .temperature_settings import SAFETY_KEYS, TEMPERATURE_SETTING_KEYS, finite_settings, usable_settings
from .tou_hours import HOURS_ENTITY_DOMAINS, async_read_hours
from .week_schedule import Week, async_read_week
from .zone_capability import lockout_thresholds_overlap

if TYPE_CHECKING:
    # Home Assistant installs probatio under the name ``voluptuous`` at runtime (install_as_voluptuous); the
    # flow-handler signatures are typed against probatio, so type-check against it. Runtime import is unchanged.
    import probatio as vol
else:
    import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

_NOTIFY_SERVICE_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")


async def _async_texts(hass: HomeAssistant) -> dict[str, str]:
    """Climate Advisor's HA-rendered words for the language HA is set to (Issue #1341, D1).

    ``common`` (the schedule summary words and the key/token status words) plus the weekday ``selector`` labels,
    read through HA's own translation cache (English underneath, ``hass.config.language`` on top), keyed by
    ``common.<key>`` and ``weekday.<value>``. Never raises: an unreadable catalog yields ``{}`` and the callers show
    the key instead of failing a form.
    """
    out: dict[str, str] = {}
    for category, prefix in (("common", f"component.{DOMAIN}.common."), ("selector", f"component.{DOMAIN}.selector.")):
        try:
            found = await translation.async_get_translations(hass, hass.config.language, category, {DOMAIN})
        except Exception:  # noqa: BLE001 - a form must render even when the catalog cannot be read
            _LOGGER.debug("Could not load %s translations", category, exc_info=True)
            continue
        for key, text in found.items():
            if key.startswith(prefix):
                tail = key[len(prefix) :]
                if category == "selector":
                    if tail.startswith("weekday.options."):
                        out["weekday." + tail[len("weekday.options.") :]] = text
                else:
                    out[tail] = text
    return out


def _text(texts: Mapping[str, str], key: str, **placeholders: str) -> str:
    """One translated phrase with its plain ``{name}`` placeholders filled in (the key itself when unknown)."""
    template = texts.get(key)
    if template is None:
        return key
    try:
        return template.format(**placeholders)
    except KeyError, IndexError, ValueError:
        return template


# Trailing words stripped from a climate entity's friendly name when
# suggesting a default zone name (Gap 7, Issue #796) — e.g. "Bedroom
# Thermostat" suggests "Bedroom" rather than reproducing the device label.
_ZONE_NAME_SUFFIX_RE = re.compile(r"\s*(thermostat|climate)\s*$", re.IGNORECASE)

# Issue #1341 (D1/D6): every option list is HA's own method -- plain values here, the labels live in strings.json
# under ``selector.<translation_key>.options.<value>`` (translated per language by HA). The ``*_SELECTOR`` constants
# are the ``translation_key`` each list is rendered with.
FAN_MODE_OPTIONS = [FAN_MODE_DISABLED, FAN_MODE_WHOLE_HOUSE, FAN_MODE_HVAC]
FAN_MODE_SELECTOR = "fan_mode"
ENGINE_SELECTOR = "prediction_engine"


# Issue #1336: the AI Task picker uses the same filter as HA's own ai_task/services.yaml.
_AI_TASK_GENERATE_DATA = "ai_task.AITaskEntityFeature.GENERATE_DATA"


def _entity_selector(
    hass: HomeAssistant, domains: list[str], *, multiple: bool = False, keep: Any = ()
) -> selector.EntitySelector:
    """An entity picker that never offers Climate Advisor's own entities (Issue #1749).

    The Windows recommended binary sensor must not be chosen as a window contact or an occupancy toggle (it would feed
    the plan's own answer back into it). A choice already stored (``keep``) is left selectable: no migration."""
    kept = {k for k in ([keep] if isinstance(keep, str) else list(keep or ())) if isinstance(k, str)}
    try:
        own = sorted(
            e.entity_id
            for e in er.async_get(hass).entities.values()
            if e.platform == DOMAIN and e.domain in domains and e.entity_id not in kept
        )
    except Exception:  # noqa: BLE001 - a registry read must never break the form
        own = []
    config: dict[str, Any] = {"domain": domains}
    if multiple:
        config["multiple"] = True
    if own:
        config["exclude_entities"] = own
    return selector.EntitySelector(selector.EntitySelectorConfig(**cast("Any", config)))


def _ai_task_entity_selector() -> selector.EntitySelector:
    """The AI Task entity picker: ai_task entities that can generate data (Issue #1336).

    HA accepts ``supported_features`` only inside ``filter``, and resolves the feature name by importing
    ``homeassistant.components.ai_task``. The feature filter is used only when that module is already loaded
    (no import inside the event loop) and HA accepts it; otherwise the picker falls back to every ai_task
    entity, so the AI settings form always opens.
    """
    if "homeassistant.components.ai_task" in sys.modules:
        try:
            return selector.EntitySelector(
                selector.EntitySelectorConfig(
                    filter={"domain": "ai_task", "supported_features": [_AI_TASK_GENERATE_DATA]}
                )
            )
        except Exception:  # noqa: BLE001 - the form must open even if HA rejects the feature filter
            _LOGGER.debug("AI Task feature filter not accepted; offering every ai_task entity", exc_info=True)
    return selector.EntitySelector(selector.EntitySelectorConfig(filter={"domain": "ai_task"}))


# Issue #835: restricts *when* the hvac_fan/both fan mechanism is allowed to run,
# based on which HVAC mode last ran — avoids raising humidity by circulating air
# over wet coils shortly after a cooling cycle.
def _engine_select(include_none: bool, config: Mapping[str, Any] | None = None) -> selector.SelectSelectorConfig:
    """The engine dropdown, straight from the engine registry (a newly registered engine appears with no edit here).

    ``config`` (the zone's stored settings) decides which engines are offered: the radiator / underfloor model only
    while ``heating_system`` is radiators or underfloor (Issue #1775, phase 3).

    Every choice is a plain value; its label is ``strings.json`` ``selector.prediction_engine.options.<id>``
    (``tests/test_ha_translations_1341.py`` fails when a registered engine has no entry).
    """
    # HA rejects a list that mixes plain values and dicts, so every engine is a plain value too.
    options: list[str] = [i for i, _label in prediction_engines.options(False, config)]
    if include_none:
        options.insert(0, ENGINE_NONE)
    return selector.SelectSelectorConfig(
        options=options,
        mode=selector.SelectSelectorMode.DROPDOWN,
        translation_key=ENGINE_SELECTOR,
    )


HVAC_FAN_RESTRICT_OPTIONS = [HVAC_FAN_RESTRICT_HEAT, HVAC_FAN_RESTRICT_COOL, HVAC_FAN_RESTRICT_BOTH]
HVAC_FAN_RESTRICT_SELECTOR = "hvac_fan_restrict"

OUTDOOR_SOURCE_OPTIONS = [TEMP_SOURCE_WEATHER_SERVICE, TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER]
OUTDOOR_SOURCE_SELECTOR = "outdoor_temp_source"

THERMOSTAT_COMPANION_OPTIONS = [COMPANION_SENSOR_AUTO, COMPANION_SENSOR_OFF]
THERMOSTAT_COMPANION_SELECTOR = "thermostat_companion"
# Issue #1838 (#1353 step 1): where the zone's main indoor sensor is, for the main thermostat.
MAIN_SENSOR_LOCATION_OPTIONS = [MAIN_SENSOR_AT_THERMOSTAT, MAIN_SENSOR_REMOTE]
MAIN_SENSOR_LOCATION_SELECTOR = "main_sensor_location"

INDOOR_SOURCE_OPTIONS = [TEMP_SOURCE_CLIMATE_FALLBACK, TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER]
INDOOR_SOURCE_SELECTOR = "indoor_temp_source"

# Menu options for the options flow (Issue #50). Each entry's own Submit
# persists that section only (Issue #573) — no reload menu items live here at
# all; applying pending changes happens via HA's own generic "Reload" action
# on the integration's page, which the "reload_needed" repair issue points at
# (see _commit_section() and repairs.py).
OPTIONS_MENU_OPTIONS = [
    "core",
    "setpoints",
    "temperature_sources",
    "rooms",
    "sensors",
    "occupancy",
    "schedule",
    "scheduler",
    "comfort_periods",
    "linked_zone",
    "linked_house",
    "notifications",
    "advanced",
    "classification_thresholds",
    "ai_settings",
    "github_settings",
]

#: Shown only where they apply (``_linked_menu``).
LINKED_MENU = ("linked_zone", "linked_house")

TEMP_UNIT_OPTIONS = [FAHRENHEIT, CELSIUS]
TEMP_UNIT_SELECTOR = "temp_unit"

# Day-of-week option values of the TOU schedule editor (the labels are ``selector.weekday``).
WEEKDAY_SELECTOR = "weekday"
# The list step's "add a new schedule" choice. A schedule id is a 32-character hex uuid, so this cannot collide.
SCHEDULER_ADD = "add_new"
# The room list's "add a room" choice (Issue #1353). A room id is a 32-character hex uuid, so this cannot collide.
ROOMS_ADD = "add_new"
# Issue #1587: the room list's "Room settings" choice (the zone's room settings); not a 32-character hex id either.
ROOMS_SETTINGS = "zone_settings"
# Issue #1353 step 4: the Rooms form field that shows each steering error (room_steering.steering_form_error). Issue
# #1587: "While in use" reads the room's one in-use entity, picked in the In use field.
_ROOM_STEERING_FORM_FIELDS = {
    "schedule_start": "room_schedule_start",
    "occupancy_entity": "room_in_use",
    "when": "room_when",
}
# Issue #1587: the Rooms form's warning for a large target offset (warn once, Submit again keeps it).
_ROOM_OFFSET_WARNING = "room_offset_large_warning"


def _suggest_zone_name(hass: HomeAssistant, climate_entity: str | None) -> str:
    """Suggest a default zone name derived from the climate entity's friendly name.

    Gap 7 (docs/multi-zone-spec.md): the suggestion must NOT default to
    "Climate Advisor" — that's the exact placeholder this field exists to
    replace. Instead, derive a suggestion from the already-selected
    ``climate_entity``'s HA friendly name (e.g. "Bedroom Thermostat" ->
    "Bedroom"), while leaving the field fully editable. No uniqueness check
    against sibling zone names is performed — a duplicate name is cosmetic,
    not a functional bug.
    """
    friendly_name: str | None = None
    if climate_entity:
        state = hass.states.get(climate_entity)
        if state is not None:
            friendly_name = state.attributes.get("friendly_name")
    if not friendly_name:
        return ""
    suggested = _ZONE_NAME_SUFFIX_RE.sub("", friendly_name).strip()
    return suggested or friendly_name


def _needs_entity(source: str) -> bool:
    """Return True if the source type requires an entity selection."""
    return source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)


def reconcile_temperature_source(
    stored_source: str,
    stored_entity: str | None,
    submitted_source: str,
    submitted_entity: str | None,
    default_source: str,
) -> tuple[str, str | None, str | None, str]:
    """Reconcile a temperature source/entity pair in the Options flow (Issue #1032).

    The Options form shows the source select and the entity picker independently, with the
    entity prefilled from storage, so every combination can be submitted. Without this a
    picked entity next to ``Weather service`` was saved but silently ignored. Compares the
    submission with what is *stored* (the prefill makes "unchanged" the common case).

    Returns ``(source, entity, error_key, rule)``. ``error_key`` is a strings.json error for
    the entity field (the form is re-shown, nothing is saved); ``rule`` names the branch for
    the INFO log. Rules, in order:

    * default source (weather / climate) submitted:
        - no entity .................................... ``noop``
        - source just switched to default, entity unchanged (prefill) ... ``source_default_drops_entity``
        - source just switched to default, entity also changed ......... error ``source_entity_conflict``
        - source unchanged, entity new/changed ......................... ``entity_promotes_source``
          (sensor.* -> sensor, input_number.* -> input_number; any other domain is left alone)
        - nothing changed (a stale saved mismatch) ..................... ``noop`` (entity_health warns)
    * sensor / input_number submitted:
        - no entity, source just changed ............................... error ``entity_required_for_source``
        - no entity, source unchanged (the user deselected) ............ ``entity_cleared_reverts_source``
        - entity domain disagrees with the submitted source:
            source just changed ........................................ error ``entity_domain_mismatch``
            source unchanged, entity new/changed ....................... ``entity_domain_sets_source``
            neither changed (legacy state) ............................. ``noop``
        - otherwise .................................................... ``noop``
    """
    entity = submitted_entity or None
    stored_entity = stored_entity or None
    source_changed = submitted_source != stored_source
    entity_changed = entity != stored_entity
    domain = entity.split(".", 1)[0] if entity else None

    if not _needs_entity(submitted_source):
        if entity is None:
            return submitted_source, None, None, "noop"
        if source_changed:
            if entity_changed:
                return submitted_source, entity, "source_entity_conflict", "source_entity_conflict"
            return submitted_source, None, None, "source_default_drops_entity"
        if entity_changed and domain in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            return domain, entity, None, "entity_promotes_source"
        return submitted_source, entity, None, "noop"

    if entity is None:
        if source_changed:
            return submitted_source, None, "entity_required_for_source", "entity_required_for_source"
        return default_source, None, None, "entity_cleared_reverts_source"
    if domain in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER) and domain != submitted_source:
        if source_changed:
            return submitted_source, entity, "entity_domain_mismatch", "entity_domain_mismatch"
        if entity_changed:
            return domain, entity, None, "entity_domain_sets_source"
    return submitted_source, entity, None, "noop"


def _entity_selector_for_source(source: str) -> selector.EntitySelector:
    """Return an EntitySelector appropriate for the given source type."""
    if source == TEMP_SOURCE_INPUT_NUMBER:
        return selector.EntitySelector(selector.EntitySelectorConfig(domain="input_number"))
    # Default: sensor with temperature device class
    return selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="temperature"))


_DISPLAY_DEFAULT_EPSILON = 0.05
"""Max distance outside a slider bound that ``_display_default`` will snap back in (display units)."""


def _display_default(
    f_value: float,
    is_celsius: bool,
    lo: float,
    hi: float,
    snap_step: float | None = None,
) -> float:
    """Convert a stored/default °F value into a slider default in the display unit (Issue #1049).

    * ``snap_step`` set: round to that step (fresh-install defaults, e.g. 0.5 °C).
    * ``snap_step`` None: keep the stored value, rounded to 4 dp to strip float noise
      (``from_fahrenheit(to_fahrenheit(18.0))`` is ``18.00000000000004`` — which the slider's
      ``max`` check rejected as "too large" on a plain re-save).

    The result is clamped to ``[lo, hi]`` ONLY when it is within ``_DISPLAY_DEFAULT_EPSILON``
    outside a bound (fp noise). A genuinely out-of-range value is returned unchanged rather
    than silently rewritten: the user must see and correct it, not have the integration
    re-save a different setpoint than the one they configured.
    """
    value = from_fahrenheit(f_value, CELSIUS) if is_celsius else float(f_value)
    value = round(value / snap_step) * snap_step if snap_step else round(value, 4)
    if lo - _DISPLAY_DEFAULT_EPSILON <= value < lo:
        return lo
    if hi < value <= hi + _DISPLAY_DEFAULT_EPSILON:
        return hi
    return value


# Issue #1061: °F-delta advanced fields (key -> (min_f, max_f, default_f)). Stored in °F under
# the SAME key regardless of the display unit and read raw by automation.py; only the options
# form converts. These are DELTAS, so conversion is scale-only (``convert_delta``), never +/-32.
_DELTA_FIELDS_F: dict[str, tuple[float, float, float]] = {
    "comfort_deadband_hot_f": (2.0, 8.0, 5.0),
    "comfort_deadband_warm_f": (1.0, 5.0, 2.0),
    "comfort_deadband_mild_f": (1.0, 5.0, 2.0),
    "comfort_deadband_cool_f": (1.0, 5.0, 2.0),
    "comfort_deadband_cold_f": (2.0, 8.0, 5.0),
    # Issue #1587: Configure > Rooms > Room settings (stored now, used by later steps).
    CONF_ROOM_IDLE_MARGIN_F: (0.5, 10.0, 2.0),
    CONF_BLOWER_BALANCE_START_SPREAD_F: (0.5, 10.0, 2.0),
    # Issue #1983: Configure > Core, with a second thermostat (Only if too cold or hot).
    CONF_BACKUP_TAKEOVER_MARGIN_F: (1.0, 10.0, 4.0),
}
# Issue #1984 (part B): a schedule's "Lower by" (a °F difference stored on the schedule, not a zone setting).
_LOWER_BY_BOUNDS_F: tuple[float, float, float] = (LOWER_BY_MIN_F, LOWER_BY_MAX_F, LOWER_BY_DEFAULT_F)
_DELTA_STEP_F = 0.5
_DELTA_STEP_C = 0.1


def delta_field_display(key: str, stored_f: float | None, is_celsius: bool) -> tuple[float, float, float, float]:
    """Return ``(default, min, max, step)`` in the display unit for a °F-delta field (Issue #1061).

    Celsius values are rounded to 0.1; bounds are rounded OUTWARD so every stored value inside
    the °F range still displays inside the displayed range (and the whole °F range stays
    reachable — submit-time conversion clamps back to the °F bounds).
    """
    return _delta_display(_DELTA_FIELDS_F[key], stored_f, is_celsius)


def _delta_display(
    bounds_f: tuple[float, float, float], stored_f: float | None, is_celsius: bool
) -> tuple[float, float, float, float]:
    """``delta_field_display`` for any ``(min_f, max_f, default_f)`` (a zone setting or a schedule field, #1984)."""
    lo_f, hi_f, default_f = bounds_f
    value_f = default_f if stored_f is None else float(stored_f)
    if not is_celsius:
        return value_f, lo_f, hi_f, _DELTA_STEP_F
    return (
        round(convert_delta(value_f, CELSIUS), 1),
        math.floor(convert_delta(lo_f, CELSIUS) * 10) / 10,
        math.ceil(convert_delta(hi_f, CELSIUS) * 10) / 10,
        _DELTA_STEP_C,
    )


def delta_fields_to_fahrenheit(user_input: dict[str, Any], stored: Any, unit: str) -> dict[str, Any]:
    """Convert submitted display-unit delta fields back to °F storage (Issue #1061).

    NO-DRIFT RULE: if a submitted value equals what the form displayed for the currently stored
    value (same rounding), the stored °F value is kept verbatim — an untouched Celsius field
    must never rewrite 8.0 °F as 8.01 °F. Otherwise the value is converted (scale only) and
    clamped to the field's °F bounds.
    """
    result = dict(user_input)
    for key, bounds_f in _DELTA_FIELDS_F.items():
        if key in user_input:
            result[key] = _delta_to_fahrenheit(user_input[key], stored.get(key), bounds_f, unit)
    return result


def _delta_to_fahrenheit(submitted_raw: Any, stored_f: Any, bounds_f: tuple[float, float, float], unit: str) -> float:
    """One submitted display-unit delta as stored °F, with the no-drift rule (``delta_fields_to_fahrenheit``)."""
    lo_f, hi_f, default_f = bounds_f
    is_celsius = unit == CELSIUS
    if stored_f is None:
        stored_f = default_f
    shown = _delta_display(bounds_f, stored_f, is_celsius)[0]
    submitted = float(submitted_raw)
    if submitted == shown:
        return float(stored_f)
    if is_celsius:
        return min(hi_f, max(lo_f, round(submitted * 9.0 / 5.0, 2)))
    return submitted


_SETPOINT_KEYS: tuple[str, ...] = (
    "comfort_heat",
    "comfort_cool",
    "setback_heat",
    "setback_cool",
    "sleep_heat",
    "sleep_cool",
)
# Issue #1347: optional separate vacation setpoints (options flow only; blank = away -/+ 3 °F).
_VACATION_KEYS: tuple[str, ...] = (CONF_VACATION_HEAT, CONF_VACATION_COOL)
# Issue #1983: the optional lowest / highest safe temperatures (options flow only; blank = not set), stored in °F.
_SAFETY_KEYS: tuple[str, ...] = SAFETY_KEYS
# Issue #1699: optional OUTDOOR lockout temperatures (options flow only; blank = no lockout), stored in °F.
_LOCKOUT_KEYS: tuple[str, ...] = (CONF_COOL_LOCKOUT_OUTDOOR_TEMP, CONF_HEAT_LOCKOUT_OUTDOOR_TEMP)
HVAC_SEASON_SELECTOR = "hvac_season"
HEATING_SYSTEM_SELECTOR = "heating_system"  # Issue #1775: forced air / radiators / underfloor
HEAT_SOURCE_SELECTOR = "heat_source"  # Issue #1546: Main / Second / Both
BACKUP_TAKEOVER_SELECTOR = "backup_takeover"  # Issue #1983: Right away / Only if too cold or hot / Never
AWAY_STRATEGY_SELECTOR = (
    "away_strategy"  # Issue #1985: Away temperatures / Off / Off, restarts past a safe temperature / Completely off
)
# Issue #2055: where wake-up and bedtime come from. Not stored: it is whether an Awake Schedule is set.
WAKE_BED_FROM = "wake_bed_from"  # the form field and the ``translation_key`` of its options
WAKE_BED_FROM_SAME_TIMES = "same_times"
WAKE_BED_FROM_HA_SCHEDULE = "ha_schedule"
_AWAY_STRATEGY_KEYS: tuple[str, ...] = (CONF_AWAY_STRATEGY_MAIN, CONF_AWAY_STRATEGY_SECOND)


# Issue #1546 / #890 / #1882 / #1892 / #1915: settings that apply to the running zone without a reload (the entry's
# update listener).
LIVE_SETTING_KEYS: frozenset[str] = frozenset(
    {
        *SCHEDULE_TIME_KEYS,
        CONF_AWAKE_SCHEDULE_ENTITY,  # Issue #2008
        CONF_AWAKE_START_EARLY,
        CONF_ARRIVAL_GRACE_MINUTES,  # Issue #1981
        CONF_AWAY_DELAY_MINUTES,  # Issue #1985
        CONF_HEAT_SOURCE,
        CONF_BACKUP_TAKEOVER,  # Issue #1983
        CONF_BACKUP_TAKEOVER_DELAY,  # Issue #1983
        CONF_BACKUP_TAKEOVER_MARGIN_F,  # Issue #1983
        CONF_SWITCH_BACK_DELAY,  # Issue #1983
        CONF_AWAY_STRATEGY_MAIN,  # Issue #1985
        CONF_AWAY_STRATEGY_SECOND,  # Issue #1985
        CONF_FIREPLACE_BLOWER_CIRCULATION,
        CONF_FIREPLACE_HEAT_HOLD,
        *linked_zones.LINKED_CHOICE_KEYS,  # Issue #1986
        *TEMPERATURE_SETTING_KEYS,
        *SAFETY_KEYS,
    }
)


def _backup_delay_minutes(stored: Any) -> int:
    """The stored backup takeover delay (seconds) as the form's whole minutes, 1-60 (Issue #1983)."""
    try:
        seconds = float(stored) if stored is not None else float(DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS)
    except TypeError, ValueError:
        seconds = float(DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS)
    return int(min(60, max(1, round(seconds / 60))))


def linked_section(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """What the linked zone form saves (Issue #1986): nothing at all without a main zone."""
    return dict(user_input) if linked_zones.main_zone_id(user_input) else {}


def _linked_schema(choices: list[tuple[str, str]], current: Mapping[str, Any]) -> vol.Schema:
    """The linked zone form: the main zone (blank: an ordinary zone) and what to take from it."""
    return vol.Schema(
        {
            vol.Optional(
                CONF_LINKED_MAIN_ZONE, description={"suggested_value": linked_zones.main_zone_id(current)}
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[selector.SelectOptionDict(value=zone, label=title) for zone, title in choices],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_LINKED_FOLLOW_OCCUPANCY, default=current.get(CONF_LINKED_FOLLOW_OCCUPANCY, True)
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_LINKED_FOLLOW_HIGH_COST, default=current.get(CONF_LINKED_FOLLOW_HIGH_COST, True)
            ): selector.BooleanSelector(),
            **_linked_choice_field(current, CONF_LINKED_HEATING_ORDER),
            **_linked_choice_field(current, CONF_LINKED_COOLING_ORDER),
            vol.Optional(
                CONF_LINKED_TURNS_WHEN_HOME, default=current.get(CONF_LINKED_TURNS_WHEN_HOME, False)
            ): selector.BooleanSelector(),
        }
    )


def _backup_fields(current: Mapping[str, Any], unit: str) -> dict[Any, Any]:
    """The Backup takeover fields (Issue #1983): for two thermostats in one zone, or linked rooms (Issue #1986)."""
    fields: dict[Any, Any] = {}
    # Issue #1983: how long the thermostat in use must stay unresponsive before the other one takes over.
    fields[
        vol.Optional(
            CONF_BACKUP_TAKEOVER_DELAY,
            default=_backup_delay_minutes(current.get(CONF_BACKUP_TAKEOVER_DELAY)),
        )
    ] = selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=1,
            max=60,
            step=1,
            unit_of_measurement="minutes",
            mode=selector.NumberSelectorMode.BOX,
        )
    )
    # Issue #1983: what happens once that wait is over, and the margin Only if too cold or hot uses.
    fields[
        vol.Optional(
            CONF_BACKUP_TAKEOVER,
            default=normalize_backup_takeover(current.get(CONF_BACKUP_TAKEOVER)),
        )
    ] = selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(BACKUP_TAKEOVER_OPTIONS),
            translation_key=BACKUP_TAKEOVER_SELECTOR,
            mode=selector.SelectSelectorMode.LIST,
        )
    )
    _m_default, _m_lo, _m_hi, _m_step = delta_field_display(
        CONF_BACKUP_TAKEOVER_MARGIN_F, current.get(CONF_BACKUP_TAKEOVER_MARGIN_F), unit == CELSIUS
    )
    fields[vol.Optional(CONF_BACKUP_TAKEOVER_MARGIN_F, default=_m_default)] = selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=_m_lo,
            max=_m_hi,
            step=_m_step,
            unit_of_measurement=UnitOfTemperature.CELSIUS if unit == CELSIUS else UnitOfTemperature.FAHRENHEIT,
            mode=selector.NumberSelectorMode.BOX,
        )
    )
    # Issue #1983: how long the first thermostat must respond again before it gets its job back (0: at once).
    fields[vol.Optional(CONF_SWITCH_BACK_DELAY, default=_switch_back_minutes(current.get(CONF_SWITCH_BACK_DELAY)))] = (
        selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0, max=60, step=1, unit_of_measurement="minutes", mode=selector.NumberSelectorMode.BOX
            )
        )
    )
    return fields


def _backup_values(user_input: dict[str, Any], current: Mapping[str, Any]) -> dict[str, Any]:
    """Those fields as stored: minutes to seconds, the margin as a °F difference (Issue #1983)."""
    for key in (CONF_BACKUP_TAKEOVER_DELAY, CONF_SWITCH_BACK_DELAY):
        if key in user_input:
            user_input[key] = int(float(user_input[key]) * 60)
    if CONF_BACKUP_TAKEOVER_MARGIN_F in user_input:
        # shown in the unit the form was drawn in (no drift)
        user_input = delta_fields_to_fahrenheit(user_input, current, current.get(CONF_TEMP_UNIT, FAHRENHEIT))
    if CONF_BACKUP_TAKEOVER in user_input:
        user_input[CONF_BACKUP_TAKEOVER] = normalize_backup_takeover(user_input[CONF_BACKUP_TAKEOVER])
    return user_input


def _linked_choice_field(current: Mapping[str, Any], key: str) -> dict[Any, Any]:
    """A linked zones choice: who heats or cools first in a room, or what heats the house (Issue #1986)."""
    house = key == CONF_LINKED_HOUSE_HEATING
    default = (
        linked_group.normalize_house(current.get(key)) if house else linked_group.normalize_order(current.get(key))
    )
    return {
        vol.Optional(key, default=default): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(linked_group.HOUSE_OPTIONS if house else linked_group.ORDERS),
                translation_key="linked_house_heating" if house else "linked_order",
                mode=selector.SelectSelectorMode.LIST,
            )
        )
    }


def _switch_back_minutes(stored: Any) -> int:
    """The stored wait before switching back (seconds) as the form's whole minutes, 0-60 (Issue #1983)."""
    return round(switch_back_delay_s({CONF_SWITCH_BACK_DELAY: stored}) / 60)


def commit_zone_settings(
    hass: HomeAssistant, entry: config_entries.ConfigEntry, data: dict[str, Any], *, cleared: int = 0
) -> None:
    """Save a zone's settings the way every options section does (Issues #573, #890, #1864).

    Writes ``data`` as the entry's data. A save that changes only settings that apply live (wake-up time, bedtime,
    awake schedule, heat source, the backup takeover settings, the fireplace blower, the fireplace heat hold, the eight
    setpoint temperatures) needs no reload; any other change raises the zone's "reload_needed" Repairs notice, so the
    occupant reloads Climate Advisor when ready.
    Shared by the options flow and the Repairs fix steps that change a setting (``repairs.py``), so a fix saves exactly
    as the options screen would.
    """
    data = finite_settings(data, entry.data)
    changed = {k for k in {*entry.data, *data} if entry.data.get(k) != data.get(k)}
    live_only = bool(changed) and changed <= LIVE_SETTING_KEYS
    hass.config_entries.async_update_entry(entry, data=data)
    if live_only:
        _LOGGER.info(
            "Options section saved (wake-up time / bedtime / awake schedule / heat source / backup takeover /"
            " fireplace blower / fireplace heat hold / temperatures only) — applied without a reload"
        )
        return
    # Issue #812: entry-scoped issue_id + data={"entry_id": ...} so a multi-zone install's Repairs "Fix" targets THIS
    # zone specifically, not always the first config entry — see repairs.py's ReloadNeededRepairFlow.
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"reload_needed_{entry.entry_id}",
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="reload_needed",
        data={"entry_id": entry.entry_id},
    )
    _LOGGER.info("Options section saved (cleared=%d) — reload not yet applied", cleared)


def lockout_slider_range(is_celsius: bool) -> tuple[float, float, float]:
    """``(min, max, step)`` for an outdoor lockout temperature in the display unit (Issue #1699)."""
    return (-30.0, 45.0, 0.5) if is_celsius else (-20.0, 110.0, 1.0)


def humid_ceiling_display(stored_f: Any, is_celsius: bool) -> tuple[float, float, float, float]:
    """``(default, min, max, step)`` of the humid-air dew point ceiling field in the display unit (Issue #1691).

    An absolute dew point (not a delta): 55-70 °F, or 12.8-21.1 °C in 0.1 steps (the °F range rounded inward, so
    every °C value stays inside it). The stored °F value is shown converted (rounded to 4 dp, ``_display_default``),
    the default 65 °F as 18.3 °C.
    """
    if is_celsius:
        lo = math.ceil(from_fahrenheit(MIN_HUMID_AIR_GUARD_CEILING_F, CELSIUS) * 10) / 10
        hi = math.floor(from_fahrenheit(MAX_HUMID_AIR_GUARD_CEILING_F, CELSIUS) * 10) / 10
        step = 0.1
    else:
        lo, hi, step = MIN_HUMID_AIR_GUARD_CEILING_F, MAX_HUMID_AIR_GUARD_CEILING_F, 1.0
    try:
        value_f = float(stored_f) if stored_f is not None else None
    except TypeError, ValueError:
        value_f = None
    if value_f is None:
        default = round(_display_default(DEFAULT_HUMID_AIR_GUARD_CEILING_F, is_celsius, lo, hi), 1)
    else:
        default = _display_default(value_f, is_celsius, lo, hi)
    return default, lo, hi, step


def humid_ceiling_to_fahrenheit(user_input: dict[str, Any], stored: Any, unit: str) -> dict[str, Any]:
    """The humid-air ceiling from the display unit to the stored °F (Issue #1691); a value left as shown keeps the
    stored °F exactly (no rounding drift on a re-save of a °C page), any other value is converted (absolute)."""
    if CONF_HUMID_AIR_GUARD_CEILING_F not in user_input:
        return user_input
    out = dict(user_input)
    shown, _lo, _hi, _step = humid_ceiling_display((stored or {}).get(CONF_HUMID_AIR_GUARD_CEILING_F), unit == CELSIUS)
    stored_f = (stored or {}).get(CONF_HUMID_AIR_GUARD_CEILING_F)
    typed = float(out[CONF_HUMID_AIR_GUARD_CEILING_F])
    if typed == shown and stored_f is not None:
        out[CONF_HUMID_AIR_GUARD_CEILING_F] = float(stored_f)
    elif typed == shown:
        out.pop(CONF_HUMID_AIR_GUARD_CEILING_F)  # the untouched default stays the default (65 °F, not 18.5 °C)
    else:
        value_f = to_fahrenheit(typed, unit)  # absolute (°C -> °F), clamped to 55-70 °F against fp noise
        out[CONF_HUMID_AIR_GUARD_CEILING_F] = round(
            min(max(value_f, MIN_HUMID_AIR_GUARD_CEILING_F), MAX_HUMID_AIR_GUARD_CEILING_F), 4
        )
    return out


def setpoint_slider_ranges(is_celsius: bool) -> dict[str, tuple[float, float, float, float]]:
    """Slider ``(min, max, default, step)`` for the 6 setpoints, keyed by field name.

    Shared by the initial setup wizard (async_step_setpoints in ClimateAdvisorConfigFlow, which
    uses ``default`` as the fresh-install value) and the options flow (which uses only
    ``min``/``max``/``step`` and shows the CURRENT configured value, via ``_display_default``,
    instead of ``default``).

    Celsius defaults are derived from the same DEFAULT_* Fahrenheit constants (rounded
    to the 0.5 step) rather than a second set of hand-picked literals, so the two unit
    branches — and any future reformat of the DEFAULT_* constants — can never drift
    apart again (#438: stale hardcoded sleep defaults shipped to every new install).
    Celsius bounds cover the full Fahrenheit span converted (Issue #1049: 65 °F =
    18.33 °C used to exceed a hard-coded 18 °C max).

    Issue #1347 (owner direction): every field shares ONE physical sanity range,
    ``SETPOINT_SANITY_MIN_F``..``SETPOINT_SANITY_MAX_F``; the old per-field ranges (away heat capped
    at 65 °F / 18.5 °C, away cool floored at 75 °F) are gone. Combinations that would make the
    system thrash are warned about, not blocked (``setpoint_combinations``). The °C bounds are the
    °F bounds converted and widened outward to the 0.5 step, never hand-picked.
    """

    def _c_default(f_value: float, lo: float, hi: float) -> float:
        return _display_default(f_value, True, lo, hi, snap_step=0.5)

    defaults_f = {
        "comfort_heat": DEFAULT_COMFORT_HEAT,
        "comfort_cool": DEFAULT_COMFORT_COOL,
        "setback_heat": DEFAULT_SETBACK_HEAT,
        "setback_cool": DEFAULT_SETBACK_COOL,
        "sleep_heat": DEFAULT_SLEEP_HEAT,
        "sleep_cool": DEFAULT_SLEEP_COOL,
    }
    if is_celsius:
        lo = math.floor(from_fahrenheit(SETPOINT_SANITY_MIN_F, CELSIUS) * 2) / 2
        hi = math.ceil(from_fahrenheit(SETPOINT_SANITY_MAX_F, CELSIUS) * 2) / 2
        return {key: (lo, hi, _c_default(f, lo, hi), 0.5) for key, f in defaults_f.items()}
    return {key: (SETPOINT_SANITY_MIN_F, SETPOINT_SANITY_MAX_F, f, 1) for key, f in defaults_f.items()}


def threshold_slider_ranges(is_celsius: bool) -> dict[str, tuple[float, float, float]]:
    """Slider ``(min, max, step)`` for the 4 day-type thresholds (options flow, Issue #1049).

    Celsius bounds cover the Fahrenheit span converted, so every stored value the °F
    slider accepts is displayable (65 °F = 18.33 °C used to exceed a hard-coded 18 °C max).
    """
    if is_celsius:
        return {
            CONF_THRESHOLD_HOT: (23.5, 43.5, 0.5),
            CONF_THRESHOLD_WARM: (15, 35, 0.5),
            CONF_THRESHOLD_MILD: (7, 27, 0.5),
            CONF_THRESHOLD_COOL: (-2, 18.5, 0.5),
        }
    return {
        CONF_THRESHOLD_HOT: (75, 110, 1),
        CONF_THRESHOLD_WARM: (60, 95, 1),
        CONF_THRESHOLD_MILD: (45, 80, 1),
        CONF_THRESHOLD_COOL: (30, 65, 1),
    }


# Issue #1144: sealed-house safety setup checks, shared by the initial setup and the options flow.
_WHF_ERR_SHARED = "whf_entity_shared_zone"
_FIREPLACE_ERR_CONTROL_ENTITY = "fireplace_signal_is_control_entity"
_WHF_WARN_NO_SENSORS = "whf_no_sensors_warning"
_WHF_WARN_COMMAND_ONLY = "whf_command_only_warning"


def _whf_setup_findings(
    hass: HomeAssistant,
    values: dict[str, Any],
    entry_id: str | None,
    *,
    fan_feedback_asked: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(errors, warnings)`` for the whole-house-fan safety rules, keyed by form field.

    Errors block the step (a fan already owned by another zone). Warnings do not: the form is shown
    once more with them and the second identical submit is accepted (see ``_confirm_whf_warnings``).
    ``fan_feedback_asked`` is False in the initial setup (feedback is options-only, so command-only is
    the state the new zone will start in).
    """
    errors: dict[str, str] = {}
    warnings: dict[str, str] = {}
    if values.get(CONF_FAN_MODE) not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
        return errors, warnings
    if zone_registry.fan_entity_owned_by_other_zone(hass, values.get(CONF_FAN_ENTITY), entry_id):
        errors[CONF_FAN_ENTITY] = _WHF_ERR_SHARED
    if not values.get("door_window_sensors"):
        warnings["door_window_sensors"] = _WHF_WARN_NO_SENSORS
    has_feedback = bool(values.get(CONF_FAN_STATE_ENTITY)) or bool(values.get(CONF_FAN_STATE_FEEDBACK, False))
    if not has_feedback:
        warnings[CONF_FAN_STATE_FEEDBACK if fan_feedback_asked else CONF_FAN_ENTITY] = _WHF_WARN_COMMAND_ONLY
    return errors, warnings


def _setpoint_warnings(hass: HomeAssistant, climate_entity: str | None, values_f: dict[str, Any]) -> dict[str, str]:
    """Issue #1347: warnings for setpoint combinations that would thrash or settle incoherently.

    ``values_f`` are the submitted setpoints already converted to °F. The thermostat's advertised
    ``hvac_modes`` (a heat-only or cool-only system cannot flip between heat and AC) and its
    ``min_temp``/``max_temp`` (reported in Home Assistant's system unit) feed the pure rules in
    ``setpoint_combinations``. An unavailable or unknown entity is treated as a two-mode system
    with no limits. Warnings never block: the step shows them once and accepts the identical resubmit.
    """
    supports_heat: bool | None = None
    supports_cool: bool | None = None
    min_f: float | None = None
    max_f: float | None = None
    state = hass.states.get(climate_entity) if climate_entity else None
    if state is not None:
        attrs: Mapping[str, Any] = state.attributes or {}
        modes = attrs.get("hvac_modes")
        if isinstance(modes, (list, tuple)) and modes:
            supports_heat = "heat" in modes or "heat_cool" in modes or "auto" in modes
            supports_cool = "cool" in modes or "heat_cool" in modes or "auto" in modes
        system_unit = ha_system_unit(hass) or FAHRENHEIT
        for attr in ("min_temp", "max_temp"):
            raw = attrs.get(attr)
            # Climate entities report these as plain numbers; anything else (missing, a string) is ignored.
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
                continue
            if attr == "min_temp":
                min_f = to_fahrenheit(raw, system_unit)
            else:
                max_f = to_fahrenheit(raw, system_unit)
    return setpoint_combination_findings(
        values_f,
        supports_heat=supports_heat,
        supports_cool=supports_cool,
        thermostat_min_f=min_f,
        thermostat_max_f=max_f,
    )


_WEATHER_WARN_NO_FORECAST = "weather_no_forecast_warning"


def _weather_forecast_warnings(hass: HomeAssistant, weather_entity: str | None) -> dict[str, str]:
    """Issue #1860: a warning when the chosen weather service offers none of daily, twice-daily or hourly forecasts.

    Never blocks: the step shows it once and accepts the identical resubmit (the #1144 / #1347 pattern). An entity
    that is not loaded yet, or does not report its supported features, gets no warning.
    """
    state = hass.states.get(weather_entity) if weather_entity else None
    if state is None or forecast_source.offers_any_forecast(getattr(state, "attributes", None)):
        return {}
    _LOGGER.info("Setup warning: weather service offers no forecast — entity=%s", weather_entity)
    return {"weather_entity": _WEATHER_WARN_NO_FORECAST}


def _weather_warning_once(
    flow: ClimateAdvisorConfigFlow | ClimateAdvisorOptionsFlow, weather_entity: str | None
) -> dict[str, str]:
    """The "no forecast" warning for this weather service, unless it was just shown for it (Issue #1860)."""
    warnings = _weather_forecast_warnings(flow.hass, weather_entity)
    if warnings and flow._weather_acknowledged != weather_entity:
        flow._weather_acknowledged = weather_entity
        return dict(warnings)
    return {}


def _heating_system_selector() -> selector.SelectSelector:
    """The Heating system dropdown (Issue #1775), shared by setup (Issue #1888) and Core Settings."""
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(HEATING_SYSTEM_OPTIONS),
            translation_key=HEATING_SYSTEM_SELECTOR,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _core_entities_schema(*, with_heating_system: bool = False) -> vol.Schema:
    """The setup wizard's first step: weather service, thermostat, notify service (also the reconfigure form).

    Issue #1888: setup also asks for the heating system (``with_heating_system``). The reconfigure form does not: it
    changes only the thermostat, weather and notify services, and the heating system stays in Core Settings, so a
    reconfigure never writes it (a zone's radiators or underfloor choice cannot be reset to forced air there).
    """
    fields: dict[Any, Any] = {
        vol.Required("weather_entity"): selector.EntitySelector(selector.EntitySelectorConfig(domain="weather")),
        vol.Required("climate_entity"): selector.EntitySelector(selector.EntitySelectorConfig(domain="climate")),
    }
    if with_heating_system:
        fields[vol.Optional(CONF_HEATING_SYSTEM, default=DEFAULT_HEATING_SYSTEM)] = _heating_system_selector()
    fields[vol.Required("notify_service", default="notify.notify")] = selector.TextSelector()
    return vol.Schema(fields)


async def _async_check_github_token(hass: HomeAssistant, token: str, repo: str) -> str | None:
    """Issue #1643: test a GitHub token by reading the zone's repository. Returns an error key, or None when usable.

    Only a 401 (the token itself is refused) or no answer at all counts as a failure; any other answer (a private
    repository the token cannot see, a rate limit) is left to the submission, which reports it. The token is never
    logged.
    """
    if not token:
        return "github_token_invalid"
    import aiohttp  # noqa: PLC0415
    from homeassistant.helpers.aiohttp_client import async_get_clientsession  # noqa: PLC0415

    if repo and not github_repo_valid(repo):
        repo = ""  # a stored value that fails the repository rule is never put in a URL; check the token alone
    url = f"{GITHUB_API_BASE}/{github_repo_api_path(repo)}" if repo else f"{GITHUB_API_BASE}/user"
    try:
        # ``async with`` releases the connection whatever the status.
        async with async_get_clientsession(hass).get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            status = resp.status
    except Exception:  # noqa: BLE001 - shown as "could not reach GitHub", never raised
        _LOGGER.info("GitHub token check: no answer from GitHub")
        return "github_unreachable"
    if status == 401:
        _LOGGER.info("GitHub token check: token refused (status 401)")
        return "github_token_invalid"
    return None


class ClimateAdvisorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Climate Advisor."""

    VERSION = 22

    # Class-level default so a flow built without __init__ (tests) still works; only ever re-assigned.
    _whf_acknowledged: dict[str, str] = {}

    _setpoints_acknowledged: dict[str, Any] = {}
    _occupancy_acknowledged: dict[str, Any] = {}
    # Issue #1860: the weather service whose "no forecast" warning was last shown (a resubmit with it is accepted).
    _weather_acknowledged: str | None = None

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._data: dict[str, Any] = {}
        # Issue #1144: the sealed-house warnings last shown (a resubmit with the same set is accepted).
        self._whf_acknowledged: dict[str, str] = {}
        # Issue #1347: the setpoint warnings last shown, with the values they were shown for.
        self._setpoints_acknowledged: dict[str, Any] = {}
        self._occupancy_acknowledged: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Handle the initial setup step — core entities, heating system (Issue #1888) and notify service."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate notify_service format
            notify_svc = user_input.get("notify_service", "")
            if not _NOTIFY_SERVICE_RE.match(notify_svc):
                errors["notify_service"] = "invalid_notify_service"

            if not errors:
                # Issue #1546: a thermostat another zone runs as its second thermostat is that zone's too.
                if zone_registry.thermostat_owned_by_other_zone(self.hass, user_input.get("climate_entity"), None):
                    _LOGGER.info("Setup refused: thermostat already belongs to a zone")
                    return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(user_input["climate_entity"])
                self._abort_if_unique_id_configured()
                errors = _weather_warning_once(self, user_input.get("weather_entity"))
            if not errors:
                self._data.update(user_input)
                _LOGGER.debug(
                    "Config flow — weather=%s, climate=%s",
                    user_input.get("weather_entity"),
                    user_input.get("climate_entity"),
                )
                return await self.async_step_unit()

        # A re-shown form (warnings) keeps what the occupant typed, so "Submit again" really resubmits it.
        schema = self.add_suggested_values_to_schema(_core_entities_schema(with_heating_system=True), user_input or {})
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    # ---- Reconfigure (Issue #1646) ----

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Change a zone's thermostat, weather service or notify service without deleting the zone (Issue #1646).

        The zone keeps its entry id, so its learning, history and settings (per-zone files named by entry id) stay:
        owner decision on #1646, "keep the data" (a new thermostat in the same house is the same house). The unique
        id follows the thermostat; a thermostat another zone already runs is refused, as in setup.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if not _NOTIFY_SERVICE_RE.match(user_input.get("notify_service", "")):
                errors["notify_service"] = "invalid_notify_service"
            if user_input.get("climate_entity") and user_input.get("climate_entity") == entry.data.get(
                CONF_SECOND_CLIMATE_ENTITY
            ):
                errors["climate_entity"] = "second_source_same_as_main"  # Issue #1546: the zone's own extra one
            if not errors:
                climate = user_input["climate_entity"]
                if zone_registry.thermostat_owned_by_other_zone(self.hass, climate, entry.entry_id):
                    _LOGGER.info("Reconfigure refused: thermostat already has a zone — zone=%s", entry.title)
                    return self.async_abort(reason="already_configured")
                errors = _weather_warning_once(self, user_input.get("weather_entity"))
            if not errors:
                _LOGGER.info(
                    "Zone reconfigured — zone=%s thermostat_changed=%s weather_changed=%s (learning kept)",
                    entry.title,
                    climate != entry.data.get("climate_entity"),
                    user_input.get("weather_entity") != entry.data.get("weather_entity"),
                )
                return self.async_update_reload_and_abort(entry, unique_id=climate, data_updates=user_input)

        schema = self.add_suggested_values_to_schema(_core_entities_schema(), {**entry.data, **(user_input or {})})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
            description_placeholders={"zone": entry.title},
        )

    # ---- Reauthentication (Issue #1643) ----

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> config_entries.ConfigFlowResult:
        """The GitHub token was rejected (``reauth.async_request_reauth``); ask for a new one."""
        return await self.async_step_reauth_github_token()

    async def async_step_reauth_github_token(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """New GitHub token for this zone's report submission: tested against the zone's repository, then saved."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        repo = str(entry.data.get(CONF_GITHUB_REPO, ""))
        if user_input is not None:
            token = str(user_input.get(CONF_GITHUB_TOKEN, "")).strip()
            error = await _async_check_github_token(self.hass, token, repo)
            if error:
                errors["base"] = error
            else:
                _LOGGER.info("Reauthentication saved: credential=github_token zone=%s", entry.title)
                return self.async_update_reload_and_abort(entry, data_updates={CONF_GITHUB_TOKEN: token})
        return self.async_show_form(
            step_id="reauth_github_token",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_GITHUB_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
            description_placeholders={"repo": repo or "-"},
        )

    async def async_step_unit(self, user_input: dict | None = None) -> config_entries.ConfigFlowResult:
        """Select temperature unit."""
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_setpoints()
        return self.async_show_form(
            step_id="unit",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TEMP_UNIT, default=ha_system_unit(self.hass) or DEFAULT_TEMP_UNIT
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=TEMP_UNIT_OPTIONS,
                            translation_key=TEMP_UNIT_SELECTOR,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_setpoints(self, user_input: dict | None = None) -> config_entries.ConfigFlowResult:
        """Configure temperature setpoints."""
        errors: dict[str, str] = {}
        unit = self._data.get(CONF_TEMP_UNIT, FAHRENHEIT)
        is_celsius = unit == CELSIUS

        if user_input is not None:
            # Convert display values → stored °F (canonical internal unit), then judge the combination
            # in °F (Issue #1347: warn, never block; the identical resubmit is accepted).
            converted = {**user_input}
            for key in _SETPOINT_KEYS:
                if key in converted:
                    converted[key] = to_fahrenheit(converted[key], unit)
            warnings = _setpoint_warnings(self.hass, self._data.get("climate_entity"), converted)
            shown = {"warnings": warnings, "values": dict(user_input)}
            if warnings and self._setpoints_acknowledged != shown:
                self._setpoints_acknowledged = shown
                errors = dict(warnings)
            else:
                self._setpoints_acknowledged = {}
                self._data.update(converted)
                return await self.async_step_temperature_sources()

        # Ranges and defaults depend on chosen unit — see setpoint_slider_ranges().
        ranges = setpoint_slider_ranges(is_celsius)
        unit_label = "°C" if is_celsius else "°F"
        # A re-shown form (warnings) keeps what the occupant typed, so "Submit again" really resubmits it.
        shown_values = user_input or {}

        def _num(key: str) -> selector.NumberSelector:
            mn, mx, default, step = ranges[key]
            return selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=mn,
                    max=mx,
                    step=step,
                    unit_of_measurement=unit_label,
                    mode=selector.NumberSelectorMode.BOX,
                )
            )

        return self.async_show_form(
            step_id="setpoints",
            data_schema=vol.Schema(
                {vol.Required(key, default=shown_values.get(key, ranges[key][2])): _num(key) for key in _SETPOINT_KEYS}
            ),
            errors=errors,
        )

    async def async_step_temperature_sources(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle temperature source type selection."""
        if user_input is not None:
            self._data.update(user_input)

            # Route to entity picker steps if needed
            if _needs_entity(self._data.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)):
                return await self.async_step_outdoor_temp_entity()
            if _needs_entity(self._data.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK)):
                return await self.async_step_indoor_temp_entity()
            return await self.async_step_sensors()

        return self.async_show_form(
            step_id="temperature_sources",
            data_schema=vol.Schema(
                {
                    vol.Required("outdoor_temp_source", default=TEMP_SOURCE_WEATHER_SERVICE): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=OUTDOOR_SOURCE_OPTIONS,
                            translation_key=OUTDOOR_SOURCE_SELECTOR,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required("indoor_temp_source", default=TEMP_SOURCE_CLIMATE_FALLBACK): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=INDOOR_SOURCE_OPTIONS,
                            translation_key=INDOOR_SOURCE_SELECTOR,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_outdoor_temp_entity(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle outdoor temperature entity selection."""
        if user_input is not None:
            self._data.update(user_input)
            # Check if indoor also needs an entity
            if _needs_entity(self._data.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK)):
                return await self.async_step_indoor_temp_entity()
            return await self.async_step_sensors()

        source = self._data.get("outdoor_temp_source", TEMP_SOURCE_SENSOR)
        return self.async_show_form(
            step_id="outdoor_temp_entity",
            data_schema=vol.Schema(
                {
                    vol.Required("outdoor_temp_entity"): _entity_selector_for_source(source),
                }
            ),
        )

    async def async_step_indoor_temp_entity(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle indoor temperature entity selection."""
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_sensors()

        source = self._data.get("indoor_temp_source", TEMP_SOURCE_SENSOR)
        return self.async_show_form(
            step_id="indoor_temp_entity",
            data_schema=vol.Schema(
                {
                    vol.Required("indoor_temp_entity"): _entity_selector_for_source(source),
                }
            ),
        )

    async def async_step_sensors(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Handle the door/window sensor and fan selection step.

        Issue #1061: timing/debounce and fan-feedback fields live only in the options flow;
        every engine read of those keys falls back to a default (``config.get(KEY, DEFAULT)``).
        """
        errors: dict[str, str] = {}
        values: dict[str, Any] = user_input or {}
        if user_input is not None:
            errors, warnings = _whf_setup_findings(self.hass, user_input, None, fan_feedback_asked=False)
            if not errors and warnings and self._whf_acknowledged != warnings:
                # Issue #1144: warn once, accept the identical resubmit.
                self._whf_acknowledged = dict(warnings)
                errors = dict(warnings)
            elif not errors:
                self._data.update(user_input)
                if linked_zones_live.main_choices(self.hass, None):
                    return await self.async_step_linked_zone()
                return await self.async_step_occupancy()

        return self.async_show_form(
            step_id="sensors",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional("door_window_sensors", default=values.get("door_window_sensors", [])): (
                        _entity_selector(
                            self.hass, ["binary_sensor"], multiple=True, keep=values.get("door_window_sensors", [])
                        )
                    ),
                    vol.Optional(
                        CONF_SENSOR_POLARITY_INVERTED, default=values.get(CONF_SENSOR_POLARITY_INVERTED, False)
                    ): selector.BooleanSelector(),
                    vol.Optional(CONF_FAN_MODE, default=values.get(CONF_FAN_MODE, DEFAULT_FAN_MODE)): (
                        selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=FAN_MODE_OPTIONS,
                                translation_key=FAN_MODE_SELECTOR,
                                mode=selector.SelectSelectorMode.DROPDOWN,
                            )
                        )
                    ),
                    vol.Optional(
                        CONF_FAN_ENTITY,
                        description={"suggested_value": values.get(CONF_FAN_ENTITY)},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain=list(WHF_ENTITY_DOMAINS))),
                }
            ),
        )

    async def async_step_linked_zone(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """This zone as a room of a main zone (Issue #1986); only asked when there is a zone to link to."""
        if user_input is not None:
            for key in linked_zones.LINK_KEYS:
                self._data.pop(key, None)
            self._data.update(linked_section(user_input))
            main = linked_zones_live.main_entry(self.hass, self._data)
            if linked_zones.follows_occupancy(self._data, main.data if main else None):
                return await self.async_step_schedule()  # the main zone's toggles are used: nothing to ask
            return await self.async_step_occupancy()
        choices = linked_zones_live.main_choices(self.hass, None)
        return self.async_show_form(step_id="linked_zone", data_schema=_linked_schema(choices, {}))

    async def async_step_occupancy(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Handle the occupancy awareness step."""
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_schedule()

        return self.async_show_form(
            step_id="occupancy",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_HOME_TOGGLE,
                        description={"suggested_value": None},
                    ): _entity_selector(self.hass, ["input_boolean", "binary_sensor", "switch"]),
                    vol.Optional(CONF_HOME_TOGGLE_INVERT, default=False): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_VACATION_TOGGLE,
                        description={"suggested_value": None},
                    ): _entity_selector(self.hass, ["input_boolean", "binary_sensor", "switch"]),
                    vol.Optional(CONF_VACATION_TOGGLE_INVERT, default=False): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_GUEST_TOGGLE,
                        description={"suggested_value": None},
                    ): _entity_selector(self.hass, ["input_boolean", "binary_sensor", "switch"]),
                    vol.Optional(CONF_GUEST_TOGGLE_INVERT, default=False): selector.BooleanSelector(),
                }
            ),
        )

    async def async_step_schedule(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Handle the daily schedule step — also collects the zone name (Gap 7, Issue #796)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            zone_name = user_input.pop("zone_name", "").strip()
            # Validate zone_name length (Security Requirements: config flow text
            # fields must validate format before accepting). No regex restriction —
            # a zone name is a short display string and legitimately contains
            # spaces, apostrophes, etc. Empty is intentionally still allowed here:
            # it is the documented "user cleared the field" path that falls back
            # to the "Climate Advisor" default title below, not an error.
            if len(zone_name) > 50:
                errors["zone_name"] = "zone_name_too_long"

            if not errors:
                self._data.update(user_input)
                # Issue #817 Part 3: default a brand-new zone to notifying only when it will
                # be the first zone configured (zone_registry.default_briefing_notifications_
                # enabled with entry_id=None) — otherwise a freshly-added 2nd/3rd zone would
                # default to True at read-time (self.config.get(..., True)) and reintroduce the
                # exact cross-zone spam this feature exists to prevent, not just for migrated
                # installs but for every new zone added from here on.
                self._data.setdefault(
                    CONF_BRIEFING_NOTIFICATIONS_ENABLED,
                    zone_registry.default_briefing_notifications_enabled(self.hass),
                )
                # Issue #1336: AI settings are install-wide, so a zone added later joins with the
                # install's AI values (every existing zone holds the same ones; the first in stable
                # order is read).
                existing_zones = self.hass.config_entries.async_entries(DOMAIN)
                if existing_zones:
                    self._data.update(ai_settings_sync.extract_ai_values(existing_zones[0].data))
                _LOGGER.info(
                    "Config entry created — zone=%s, wake=%s, sleep=%s, briefing=%s",
                    zone_name,
                    self._data.get("wake_time"),
                    self._data.get("sleep_time"),
                    self._data.get("briefing_time"),
                )
                return self.async_create_entry(
                    title=zone_name or "Climate Advisor",
                    data=usable_settings(self._data),
                )

        _time_selector = selector.TimeSelector()
        _suggested_zone_name = _suggest_zone_name(self.hass, self._data.get("climate_entity"))

        return self.async_show_form(
            step_id="schedule",
            data_schema=vol.Schema(
                {
                    vol.Required("zone_name", default=_suggested_zone_name): selector.TextSelector(),
                    vol.Required("wake_time", default="06:30:00"): _time_selector,
                    vol.Required("sleep_time", default="22:30:00"): _time_selector,
                    vol.Required("briefing_time", default="06:00:00"): _time_selector,
                    vol.Required(
                        CONF_BRIEFING_NOTIFICATIONS_ENABLED,
                        default=zone_registry.default_briefing_notifications_enabled(self.hass),
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> ClimateAdvisorOptionsFlow:
        """Get the options flow handler."""
        return ClimateAdvisorOptionsFlow()


# #1230 R5c: optional energy inputs (no defaults); blank = cleared = "not set".
_ENERGY_KEYS = (CONF_ENERGY_RATE, CONF_HEAT_POWER_KW, CONF_COOL_POWER_KW)


class ClimateAdvisorOptionsFlow(config_entries.OptionsFlow):
    """Handle options for Climate Advisor — menu-based navigation (Issue #50)."""

    # Class-level default so a flow built without __init__ (tests) still works; only ever re-assigned.
    _whf_acknowledged: dict[str, str] = {}
    # Issue #2055: the Schedule pages' answers so far; saved together on the last page.
    _schedule_answers: dict[str, Any] = {}
    _schedule_picked: str = ""
    _setpoints_acknowledged: dict[str, Any] = {}
    _occupancy_acknowledged: dict[str, Any] = {}
    # Issue #1336: the failed AI limit checks shown by async_step_ai_limits_warning.
    _ai_limits_text: str = ""
    # Issue #1353: the room async_step_rooms_edit() edits (None: none picked).
    _editing_room_id: str | None = None
    # Issue #1587: the (room id, offset in degF) whose large-offset warning was last shown; a resubmit saves it.
    _room_offset_acknowledged: tuple[str | None, float] | None = None
    # Issue #1860: the weather service whose "no forecast" warning was last shown (a resubmit with it is accepted).
    _weather_acknowledged: str | None = None

    def __init__(self) -> None:
        """Initialize the options flow."""
        # Issue #1347: the setpoint warnings last shown, with the values they were shown for.
        self._setpoints_acknowledged: dict[str, Any] = {}
        self._occupancy_acknowledged: dict[str, Any] = {}
        # Scratch space used only within a single section's commit — see
        # _commit_section(). Not carried across steps: each section persists
        # immediately on submit (Issue #557), so there is no multi-step
        # staged-but-unsaved state to track between calls.
        self._updates: dict[str, Any] = {}
        # Keys that a step owns but that came back cleared (omitted from the
        # submitted input). Applied as deletions in _commit_section() so
        # optional entity fields can actually be emptied (Issue #434).
        self._removed: set[str] = set()
        # Which schedule (by id) async_step_scheduler_edit() is editing, set by
        # async_step_scheduler() before navigating in; None means "add new" (Issue #786).
        self._editing_schedule_id: str | None = None
        self._editing_period_id: str | None = None  # Issue #2004
        # Which room (by id) async_step_rooms_edit() is editing; None when adding (Issue #1353).
        self._editing_room_id: str | None = None
        # Issue #1984: the schedule limit warnings last shown, with the values they were shown for.
        self._schedule_limits_acknowledged: dict[str, Any] = {}

    def _apply_step_input(self, user_input: dict[str, Any], clearable_keys: tuple[str, ...]) -> None:
        """Merge a step's input; treat any omitted clearable optional-entity key as an explicit clear.

        Optional entity fields are declared with ``suggested_value`` and no
        ``default=``. When the user clears one, voluptuous drops the key from
        ``user_input`` entirely — so a plain ``self._updates.update(user_input)``
        would silently keep the old stored value (Issue #434). For each key the
        step owns: if present, it's a set/update; if absent, it's a clear, which
        we record for removal when this section commits.
        """
        for key in clearable_keys:
            if key in user_input:
                self._removed.discard(key)
            else:
                self._removed.add(key)
                self._updates.pop(key, None)
        self._updates.update(user_input)

    async def _commit_section(self, user_input: dict[str, Any], clearable_keys: tuple[str, ...] = ()) -> None:
        """Persist one section's submitted values immediately — write only, no reload (Issue #573).

        Previously (Issue #557), Submit both wrote the config entry AND
        immediately reloaded the coordinator, so editing several sections in one
        settings session tore down and rebuilt the coordinator/AI client once
        per section. Submit now writes only — ``hass.config_entries.async_update_entry()``
        makes the change visible immediately if a section is reopened before
        closing the flow (still solving the original #557 staleness problem).
        The running coordinator keeps using the old config until the entry is
        actually reloaded (HA's built-in "Reload" action on the integration's
        page) or HA restarts — a "reload_needed" repair issue is raised to make
        that visible on the integration's page rather than requiring a
        dedicated in-flow reload control.
        """
        if clearable_keys:
            self._apply_step_input(user_input, clearable_keys)
        else:
            self._updates.update(user_input)

        data = {**self.config_entry.data, **self._updates}
        for key in self._removed:
            data.pop(key, None)

        commit_zone_settings(self.hass, self.config_entry, data, cleared=len(self._removed))

        # Everything just flushed to config_entry.data; reset scratch state so
        # the next section's commit starts clean.
        self._updates = {}
        self._removed = set()

    # ---- Menu ----

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Show the options menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[o for o in OPTIONS_MENU_OPTIONS if o not in LINKED_MENU or self._linked_menu(o)],
        )

    # ---- Linked zones (Issue #1986) ----

    def _can_link(self) -> bool:
        """Whether this zone is linked, or there is a zone it can be linked to (a home with one zone never sees it)."""
        return bool(
            linked_zones.main_zone_id(self.config_entry.data)
            or linked_zones_live.main_choices(self.hass, self.config_entry.entry_id)
        )

    async def async_step_linked_zone(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """This zone as a room of a main zone."""
        if user_input is not None:
            await self._commit_section(linked_section(user_input), clearable_keys=linked_zones.LINK_KEYS)
            return await self.async_step_init()
        choices = linked_zones_live.main_choices(self.hass, self.config_entry.entry_id)
        return self.async_show_form(step_id="linked_zone", data_schema=_linked_schema(choices, self.config_entry.data))

    def _linked_menu(self, option: str) -> bool:
        """Whether a linked zones page applies: a room's link, or House Heating on a main zone with rooms."""
        if option == "linked_zone":
            return self._can_link()
        return bool(linked_zones_live.room_ids(self.hass, self.config_entry.entry_id))

    async def async_step_linked_house(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """A main zone with linked rooms (Issue #1986): what heats the house, and what when that stops responding."""
        current = self.config_entry.data
        if user_input is not None:
            await self._commit_section(_backup_values(user_input, current))
            return await self.async_step_init()
        fields = _linked_choice_field(current, CONF_LINKED_HOUSE_HEATING)
        fields.update(_backup_fields(current, current.get(CONF_TEMP_UNIT, FAHRENHEIT)))
        return self.async_show_form(step_id="linked_house", data_schema=vol.Schema(fields))

    # ---- Core Settings ----

    async def async_step_core(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Core entities, unit, and notification service."""
        errors: dict[str, str] = {}

        current: Mapping[str, Any] = self.config_entry.data

        if user_input is not None:
            user_input = _backup_values(user_input, current)
            notify_svc = user_input.get("notify_service", "")
            if not _NOTIFY_SERVICE_RE.match(notify_svc):
                errors["notify_service"] = "invalid_notify_service"
            # Issue #1061: zone_name is the entry TITLE only — never stored in entry data.
            new_title = str(user_input.get("zone_name", "")).strip()
            if len(new_title) > 50:
                errors["zone_name"] = "zone_name_too_long"
            # Issue #1646 (mirror of the reconfigure step): never two zones on one thermostat.
            new_climate = user_input.get("climate_entity")
            if zone_registry.thermostat_owned_by_other_zone(self.hass, new_climate, self.config_entry.entry_id):
                errors["climate_entity"] = "thermostat_shared_zone"
            # Issue #1546: the optional second thermostat is another thermostat, and no other zone's.
            new_second = user_input.get(CONF_SECOND_CLIMATE_ENTITY)
            if new_second and new_second == new_climate:
                errors[CONF_SECOND_CLIMATE_ENTITY] = "second_source_same_as_main"
            elif new_second and zone_registry.thermostat_owned_by_other_zone(
                self.hass, new_second, self.config_entry.entry_id
            ):
                errors[CONF_SECOND_CLIMATE_ENTITY] = "thermostat_shared_zone"
            if not errors:
                # Issue #1860: warn (once) when the weather service offers no forecast; the resubmit saves it.
                errors = _weather_warning_once(self, user_input.get("weather_entity"))
            if not errors:
                section = {k: v for k, v in user_input.items() if k != "zone_name"}
                if not new_second:
                    # No second thermostat: its heating system and the selector go with it (the selector entity is
                    # removed at the next setup), so adding one later starts from Main again.
                    section.pop(CONF_SECOND_HEATING_SYSTEM, None)
                    section.pop(CONF_HEAT_SOURCE, None)
                    section.pop(CONF_SECOND_MAIN_SENSOR_LOCATION, None)
                    _backup_keys: tuple[str, ...] = (
                        CONF_BACKUP_TAKEOVER,
                        CONF_BACKUP_TAKEOVER_DELAY,
                        CONF_BACKUP_TAKEOVER_MARGIN_F,
                        CONF_SWITCH_BACK_DELAY,
                        CONF_AWAY_STRATEGY_SECOND,  # Issue #1985: the extra thermostat's "When away" goes with it
                    )
                    if self._linked_menu("linked_house"):
                        # Issue #1986: with linked rooms, House Heating uses the takeover settings too
                        _backup_keys = (CONF_AWAY_STRATEGY_SECOND,)
                    for _key in _backup_keys:  # Issue #1983
                        section.pop(_key, None)
                    self._removed.update(
                        {
                            CONF_SECOND_HEATING_SYSTEM,
                            CONF_HEAT_SOURCE,
                            CONF_SECOND_MAIN_SENSOR_LOCATION,
                            *_backup_keys,
                        }
                    )
                else:
                    if CONF_HEAT_SOURCE in section:
                        section[CONF_HEAT_SOURCE] = normalize_heat_source(section[CONF_HEAT_SOURCE])
                await self._commit_section(
                    section, clearable_keys=(CONF_SECOND_CLIMATE_ENTITY, CONF_HEATING_OUTPUT_ENTITY)
                )
                if new_climate and self.config_entry.unique_id != new_climate:
                    # The unique id is the thermostat, so setup's duplicate check keeps seeing the right one.
                    self.hass.config_entries.async_update_entry(self.config_entry, unique_id=new_climate)
                if new_title and new_title != self.config_entry.title:
                    _LOGGER.info("Zone renamed — old=%s new=%s", self.config_entry.title, new_title)
                    self.hass.config_entries.async_update_entry(self.config_entry, title=new_title)
                return await self.async_step_init()

        # A re-shown form (errors, warnings) keeps what the occupant typed, so "Submit again" really resubmits it.
        current = {**current, **(user_input or {})}

        # Issue #1546: the optional second thermostat; once one is saved, its heating system and the heat source
        # selector (which applies at once without a reload). A zone with one thermostat shows neither.
        second_fields: dict[Any, Any] = {
            vol.Optional(
                CONF_SECOND_CLIMATE_ENTITY,
                description={"suggested_value": current.get(CONF_SECOND_CLIMATE_ENTITY)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="climate")),
        }
        if current.get(CONF_SECOND_CLIMATE_ENTITY):
            second_fields[
                vol.Optional(
                    CONF_SECOND_HEATING_SYSTEM,
                    default=current.get(CONF_SECOND_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM),
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(HEATING_SYSTEM_OPTIONS),
                    translation_key=HEATING_SYSTEM_SELECTOR,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
            second_fields[
                vol.Optional(
                    CONF_HEAT_SOURCE,
                    default=normalize_heat_source(current.get(CONF_HEAT_SOURCE, DEFAULT_HEAT_SOURCE)),
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(HEAT_SOURCE_OPTIONS),
                    translation_key=HEAT_SOURCE_SELECTOR,
                    mode=selector.SelectSelectorMode.LIST,
                )
            )
            second_fields.update(_backup_fields(current, self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)))

        return self.async_show_form(
            step_id="core",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "zone_name", default=current.get("zone_name", self.config_entry.title)
                    ): selector.TextSelector(),
                    vol.Required(
                        "weather_entity",
                        default=current.get("weather_entity"),
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="weather")),
                    vol.Required(
                        "climate_entity",
                        default=current.get("climate_entity"),
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="climate")),
                    vol.Required(
                        CONF_TEMP_UNIT,
                        default=current.get(CONF_TEMP_UNIT, FAHRENHEIT),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=TEMP_UNIT_OPTIONS,
                            translation_key=TEMP_UNIT_SELECTOR,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Optional(
                        CONF_HEATING_SYSTEM,
                        default=current.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM),
                    ): _heating_system_selector(),
                    # Issue #1987 (alpha): how hard a modulating boiler or heat pump works (read only)
                    vol.Optional(
                        CONF_HEATING_OUTPUT_ENTITY,
                        description={"suggested_value": current.get(CONF_HEATING_OUTPUT_ENTITY)},
                    ): _entity_selector(
                        self.hass, list(VENTILATION_LEVEL_DOMAINS), keep=current.get(CONF_HEATING_OUTPUT_ENTITY)
                    ),
                    vol.Required(
                        "notify_service",
                        default=current.get("notify_service", "notify.notify"),
                    ): selector.TextSelector(),
                    **second_fields,
                }
            ),
            errors=errors,
        )

    # ---- Temperature Setpoints ----

    async def async_step_setpoints(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Comfort, away, sleep and (optional) vacation temperature setpoints.

        Issue #1347: no cross-field errors. A combination that would thrash or settle incoherently is
        shown as a warning next to the field; submitting the identical values again saves them.
        """
        errors: dict[str, str] = {}

        current = self.config_entry.data
        unit = current.get(CONF_TEMP_UNIT, FAHRENHEIT)
        is_celsius = unit == CELSIUS

        unit_label = "°C" if is_celsius else "°F"
        slider = setpoint_slider_ranges(is_celsius)
        ranges = {k: (mn, mx, step) for k, (mn, mx, _default, step) in slider.items()}
        for key in (*_VACATION_KEYS, *_SAFETY_KEYS):
            ranges[key] = ranges["setback_heat"]
        for key in _LOCKOUT_KEYS:
            ranges[key] = lockout_slider_range(is_celsius)
        defaults_f = {
            "comfort_heat": DEFAULT_COMFORT_HEAT,
            "comfort_cool": DEFAULT_COMFORT_COOL,
            "setback_heat": DEFAULT_SETBACK_HEAT,
            "setback_cool": DEFAULT_SETBACK_COOL,
            "sleep_heat": DEFAULT_SLEEP_HEAT,
            "sleep_cool": DEFAULT_SLEEP_COOL,
        }
        stored_f: dict[str, float | None] = {k: current.get(k, defaults_f[k]) for k in _SETPOINT_KEYS}
        for key in (*_VACATION_KEYS, *_SAFETY_KEYS, *_LOCKOUT_KEYS):
            stored_f[key] = current.get(key)
        disp = {
            k: _display_default(v, is_celsius, ranges[k][0], ranges[k][1]) for k, v in stored_f.items() if v is not None
        }

        if user_input is not None:
            # Display → stored °F. A value left as shown keeps the stored °F exactly, so re-saving a
            # °C page never drifts a setpoint by rounding (Issue #1347 row 12, #1049 history).
            converted: dict[str, Any] = dict(user_input)
            for key in (*_SETPOINT_KEYS, *_VACATION_KEYS, *_SAFETY_KEYS, *_LOCKOUT_KEYS):
                if key not in converted:
                    continue
                if key in disp and float(converted[key]) == disp[key]:
                    converted[key] = float(cast("float", stored_f[key]))  # key in disp: stored value is set
                else:
                    converted[key] = to_fahrenheit(converted[key], unit)
            # Issue #1985: the stored "When away" choices too, so a blank safe temperature while a thermostat is set to
            # Off gets its warning (the held edge then uses the Vacation temperature in force).
            _with_away = {**{k: current.get(k) for k in _AWAY_STRATEGY_KEYS}, **converted}
            warnings = _setpoint_warnings(self.hass, current.get("climate_entity"), _with_away)
            shown = {"warnings": warnings, "values": dict(user_input)}
            if lockout_thresholds_overlap(
                converted.get(CONF_COOL_LOCKOUT_OUTDOOR_TEMP), converted.get(CONF_HEAT_LOCKOUT_OUTDOOR_TEMP)
            ):
                # Issue #1699: a hard error, not a warning -- heat locked out above H and cool below C with H <= C
                # leaves outdoor temperatures at which the zone could neither heat nor cool.
                errors = {CONF_HEAT_LOCKOUT_OUTDOOR_TEMP: "lockout_overlap"}
            elif safety_errors := safety_limit_errors(converted):
                # Issue #1983: a hard error -- a lowest safe temperature at or above a cooling temperature (or the
                # mirror) would lift the heating edge of a band past its cooling edge.
                errors = dict(safety_errors)
            elif warnings and self._setpoints_acknowledged != shown:
                self._setpoints_acknowledged = shown
                errors = dict(warnings)
            else:
                self._setpoints_acknowledged = {}
                await self._commit_section(converted, clearable_keys=(*_VACATION_KEYS, *_SAFETY_KEYS, *_LOCKOUT_KEYS))
                return await self.async_step_init()

        # A re-shown form (warnings) keeps what the occupant typed, so "Submit again" really resubmits it.
        shown_values = user_input if user_input is not None else disp

        def _num(key: str) -> selector.NumberSelector:
            mn, mx, step = ranges[key]
            return selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=mn,
                    max=mx,
                    step=step,
                    unit_of_measurement=unit_label,
                    mode=selector.NumberSelectorMode.BOX,
                )
            )

        schema: dict[Any, Any] = {
            vol.Required(key, default=shown_values.get(key, disp[key])): _num(key) for key in _SETPOINT_KEYS
        }
        # Optional vacation setpoints: blank = away -/+ 3 °F (suggested_value so the field can be cleared).
        # Issue #1983: the optional lowest / highest safe temperatures, right after vacation (blank = not set).
        for key in (*_VACATION_KEYS, *_SAFETY_KEYS):
            schema[vol.Optional(key, description={"suggested_value": shown_values.get(key)})] = _num(key)
        # Issue #1699: optional outdoor lockouts (blank = off) and the HVAC season (default Auto).
        for key in _LOCKOUT_KEYS:
            schema[vol.Optional(key, description={"suggested_value": shown_values.get(key)})] = _num(key)
        schema[
            vol.Required(
                CONF_HVAC_SEASON,
                default=shown_values.get(CONF_HVAC_SEASON, current.get(CONF_HVAC_SEASON, DEFAULT_HVAC_SEASON)),
            )
        ] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(HVAC_SEASON_OPTIONS),
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key=HVAC_SEASON_SELECTOR,
            )
        )

        return self.async_show_form(
            step_id="setpoints",
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    # ---- Temperature Sources ----

    async def async_step_temperature_sources(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Temperature source selection."""
        errors: dict[str, str] = {}
        stored = {**self.config_entry.data, **self._updates}
        for key in self._removed:
            stored.pop(key, None)

        if user_input is not None:
            user_input = dict(user_input)
            for src_key, ent_key, default_src in (
                ("outdoor_temp_source", "outdoor_temp_entity", TEMP_SOURCE_WEATHER_SERVICE),
                ("indoor_temp_source", "indoor_temp_entity", TEMP_SOURCE_CLIMATE_FALLBACK),
            ):
                stored_src = stored.get(src_key, default_src)
                new_src, new_ent, error_key, rule = reconcile_temperature_source(
                    stored_src,
                    stored.get(ent_key),
                    user_input.get(src_key, stored_src),
                    user_input.get(ent_key),
                    default_src,
                )
                if error_key:
                    errors[ent_key] = error_key
                    _LOGGER.info("Temperature source rejected: field=%s rule=%s", ent_key, rule)
                    continue
                if rule != "noop":
                    _LOGGER.info(
                        "Temperature source reconciled: field=%s rule=%s source=%s entity_set=%s",
                        src_key,
                        rule,
                        new_src,
                        new_ent is not None,
                    )
                if src_key in user_input or new_src != stored_src:
                    user_input[src_key] = new_src
                if new_ent is None:
                    user_input.pop(ent_key, None)
                else:
                    user_input[ent_key] = new_ent
            if not errors:
                _LOGGER.debug(
                    "Options — outdoor_source=%s, indoor_source=%s",
                    user_input.get("outdoor_temp_source"),
                    user_input.get("indoor_temp_source"),
                )
                await self._commit_section(
                    user_input,
                    clearable_keys=(
                        "outdoor_temp_entity",
                        "indoor_temp_entity",
                        "sleep_indoor_temp_entity",
                        # Issue #1414: clearing a humidity selector returns that source to auto-detection.
                        CONF_OUTDOOR_HUMIDITY_ENTITY,
                        CONF_SUNLIGHT_FORECAST_ENTITY,
                        CONF_INDOOR_HUMIDITY_ENTITY,
                        CONF_SLEEP_INDOOR_HUMIDITY_ENTITY,
                    ),
                )
                return await self.async_step_init()

        # On a validation error keep what the user just submitted instead of snapping back to storage.
        current = {**stored, **user_input} if user_input is not None else stored

        return self.async_show_form(
            step_id="temperature_sources",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "outdoor_temp_source",
                        default=current.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=OUTDOOR_SOURCE_OPTIONS,
                            translation_key=OUTDOOR_SOURCE_SELECTOR,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "outdoor_temp_entity",
                        description={"suggested_value": current.get("outdoor_temp_entity")},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain=["sensor", "input_number"])),
                    vol.Optional(
                        CONF_OUTDOOR_HUMIDITY_ENTITY,
                        description={"suggested_value": current.get(CONF_OUTDOOR_HUMIDITY_ENTITY)},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="humidity")),
                    vol.Optional(
                        CONF_SUNLIGHT_FORECAST_ENTITY,
                        description={"suggested_value": current.get(CONF_SUNLIGHT_FORECAST_ENTITY)},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        "indoor_temp_source",
                        default=current.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=INDOOR_SOURCE_OPTIONS,
                            translation_key=INDOOR_SOURCE_SELECTOR,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        "indoor_temp_entity",
                        description={"suggested_value": current.get("indoor_temp_entity")},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain=["sensor", "input_number"])),
                    # Issue #1838: is that main sensor the thermostat's own, or a remote sensor away from it? Shown only
                    # when the main source is a dedicated sensor or helper (with the thermostat's built-in sensor the
                    # main sensor IS the thermostat); a stored value is kept, and read only with such a source.
                    **(
                        {
                            vol.Required(
                                CONF_MAIN_SENSOR_LOCATION,
                                default=current.get(CONF_MAIN_SENSOR_LOCATION, DEFAULT_MAIN_SENSOR_LOCATION),
                            ): selector.SelectSelector(
                                selector.SelectSelectorConfig(
                                    options=MAIN_SENSOR_LOCATION_OPTIONS,
                                    translation_key=MAIN_SENSOR_LOCATION_SELECTOR,
                                    mode=selector.SelectSelectorMode.DROPDOWN,
                                )
                            )
                        }
                        if current.get("indoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
                        else {}
                    ),
                    # Issue #1546: the same setting for the second thermostat, on the same terms, once one is saved.
                    **(
                        {
                            vol.Required(
                                CONF_SECOND_MAIN_SENSOR_LOCATION,
                                default=current.get(CONF_SECOND_MAIN_SENSOR_LOCATION, DEFAULT_MAIN_SENSOR_LOCATION),
                            ): selector.SelectSelector(
                                selector.SelectSelectorConfig(
                                    options=MAIN_SENSOR_LOCATION_OPTIONS,
                                    translation_key=MAIN_SENSOR_LOCATION_SELECTOR,
                                    mode=selector.SelectSelectorMode.DROPDOWN,
                                )
                            )
                        }
                        if current.get("indoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
                        and current.get(CONF_SECOND_CLIMATE_ENTITY)
                        else {}
                    ),
                    vol.Optional(
                        CONF_INDOOR_HUMIDITY_ENTITY,
                        description={"suggested_value": current.get(CONF_INDOOR_HUMIDITY_ENTITY)},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="humidity")),
                    vol.Optional(
                        "sleep_indoor_temp_entity",
                        description={"suggested_value": current.get("sleep_indoor_temp_entity")},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
                    ),
                    vol.Optional(
                        CONF_SLEEP_INDOOR_HUMIDITY_ENTITY,
                        description={"suggested_value": current.get(CONF_SLEEP_INDOOR_HUMIDITY_ENTITY)},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="humidity")),
                    vol.Required(
                        CONF_THERMOSTAT_COMPANION_SENSOR,
                        default=current.get(CONF_THERMOSTAT_COMPANION_SENSOR, DEFAULT_THERMOSTAT_COMPANION_SENSOR),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=THERMOSTAT_COMPANION_OPTIONS,
                            translation_key=THERMOSTAT_COMPANION_SELECTOR,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    # Issue #1676: watch for the thermostat's false high reading after a heating stop (default on).
                    vol.Required(
                        CONF_THERMOSTAT_RECAL_GUARD,
                        default=current.get(CONF_THERMOSTAT_RECAL_GUARD, DEFAULT_THERMOSTAT_RECAL_GUARD),
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
        )

    # ---- Rooms: extra room temperature sensors (Issue #1353, R3a PR 1) ----

    def _room_sensor_facts(self, sensor: str) -> tuple[bool, bool]:
        """Whether ``sensor`` exists (a state or a registry entry) and reads temperature, from the live HA state.

        A registered sensor that has no state right now (offline) still exists; its registry device class decides.
        """
        if not sensor.startswith("sensor."):
            return False, False
        state = self.hass.states.get(sensor)
        reg_entry = er.async_get(self.hass).async_get(sensor)
        if state is None and reg_entry is None:
            return False, False
        device_class = state.attributes.get("device_class") if state is not None else None
        if device_class is None and reg_entry is not None:
            device_class = reg_entry.device_class or reg_entry.original_device_class
        unit = state.attributes.get("unit_of_measurement") if state is not None else None
        return True, rooms.is_temperature_sensor(device_class, unit, state.state if state is not None else None)

    def _zone_main_indoor_sensor(self) -> str | None:
        """The zone's main indoor entity (the picked sensor or helper, else the thermostat)."""
        return rooms.main_indoor_entity(self.config_entry.data) or None

    def _zone_outdoor_sensor(self) -> str | None:
        """The zone's outdoor temperature sensor: the picked entity while the outdoor source is a sensor or helper."""
        data = self.config_entry.data
        if data.get("outdoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            return cast(str | None, data.get("outdoor_temp_entity"))
        return None

    def _room_sensor_label(self, sensor: str) -> str:
        """The sensor's friendly name for the room list, or its entity id when it has no state."""
        state = self.hass.states.get(sensor) if sensor else None
        return state.name if state is not None else sensor

    async def async_step_rooms(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """List the zone's rooms; choose one to edit, or add a new one while under ``MAX_ROOMS``."""
        room_list = rooms.stored_rooms(self.config_entry.data)

        if user_input is not None:
            selection = user_input["room_manage"]
            if selection == ROOMS_SETTINGS:
                return await self.async_step_rooms_settings()
            if selection == ROOMS_ADD:
                self._editing_room_id = None
                return await self.async_step_rooms_add()
            self._editing_room_id = selection
            return await self.async_step_rooms_edit()

        texts = await _async_texts(self.hass)
        options = [
            selector.SelectOptionDict(
                value=r["id"],
                label=_text(
                    texts,
                    "room_summary",
                    name=str(r.get("name", "")),
                    sensor=self._room_sensor_label(str(r.get("sensor", ""))),
                ),
            )
            for r in room_list
        ]
        notice = ""
        if len(room_list) < rooms.MAX_ROOMS:
            options.append(selector.SelectOptionDict(value=ROOMS_ADD, label=_text(texts, "room_add_new")))
        else:
            # At the cap "Add" is not offered; the description says why (a notice, not an error).
            notice = "\n\n" + _text(texts, "rooms_full_notice", max=str(rooms.MAX_ROOMS))
        # Issue #1587: the zone's room settings (empty room margin, blower balancing), always offered last.
        options.append(selector.SelectOptionDict(value=ROOMS_SETTINGS, label=_text(texts, "room_zone_settings")))

        return self.async_show_form(
            step_id="rooms",
            data_schema=vol.Schema(
                {
                    vol.Required("room_manage"): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.LIST)
                    ),
                }
            ),
            description_placeholders={"count": str(len(room_list)), "max": str(rooms.MAX_ROOMS), "notice": notice},
        )

    def _blower_balancing_offered(self) -> bool:
        """Whether Room settings shows the blower balancing fields (Issue #1587): the zone has a forced-air thermostat
        (main or second, ``forced_air_thermostats``) whose state offers fan modes. Radiator and underfloor zones, and a
        thermostat that cannot run its blower on its own, never see them (their stored values are kept)."""
        for entity_id in forced_air_thermostats(self.config_entry.data):
            state = self.hass.states.get(entity_id)
            fan_modes = state.attributes.get("fan_modes") if state is not None else None
            if isinstance(fan_modes, (list, tuple)) and fan_modes:
                return True
        return False

    async def async_step_rooms_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """The zone's room settings (Issue #1587, step 1): the empty room margin and, for a forced-air zone whose
        thermostat has fan modes, the blower balancing switches. Stored in degF; shown in the zone's unit. Saved now
        and acted on by later steps, so a save only raises the usual "reload needed" notice."""
        current = self.config_entry.data
        unit = current.get(CONF_TEMP_UNIT, FAHRENHEIT)
        if user_input is not None:
            await self._commit_section(delta_fields_to_fahrenheit(user_input, current, unit))
            _LOGGER.info("Room settings saved: keys=%s", ",".join(sorted(user_input)))
            return await self.async_step_rooms()

        unit_label = UnitOfTemperature.CELSIUS if unit == CELSIUS else UnitOfTemperature.FAHRENHEIT

        def _delta(key: str) -> tuple[float, selector.NumberSelector]:
            default, lo, hi, step = delta_field_display(key, current.get(key), unit == CELSIUS)
            return default, selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=lo, max=hi, step=step, unit_of_measurement=unit_label, mode=selector.NumberSelectorMode.BOX
                )
            )

        margin_default, margin_selector = _delta(CONF_ROOM_IDLE_MARGIN_F)
        fields: dict[Any, Any] = {vol.Required(CONF_ROOM_IDLE_MARGIN_F, default=margin_default): margin_selector}
        if self._blower_balancing_offered():
            spread_default, spread_selector = _delta(CONF_BLOWER_BALANCE_START_SPREAD_F)
            fields[
                vol.Required(
                    CONF_BLOWER_BALANCE_LEARNING,
                    default=current.get(CONF_BLOWER_BALANCE_LEARNING, DEFAULT_BLOWER_BALANCE_LEARNING),
                )
            ] = selector.BooleanSelector()
            fields[
                vol.Required(
                    CONF_BLOWER_BALANCE_RUNS, default=current.get(CONF_BLOWER_BALANCE_RUNS, DEFAULT_BLOWER_BALANCE_RUNS)
                )
            ] = selector.BooleanSelector()
            fields[vol.Required(CONF_BLOWER_BALANCE_START_SPREAD_F, default=spread_default)] = spread_selector
            fields[
                vol.Required(
                    CONF_BLOWER_TRIALS_WHEN_HOME,
                    default=current.get(CONF_BLOWER_TRIALS_WHEN_HOME, DEFAULT_BLOWER_TRIALS_WHEN_HOME),
                )
            ] = selector.BooleanSelector()
        return self.async_show_form(step_id="rooms_settings", data_schema=vol.Schema(fields))

    async def async_step_rooms_add(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Add one room (a new uuid). Saving raises the "reload needed" repair: the room's outputs appear on reload."""
        return await self._room_form("rooms_add", None, user_input)

    async def async_step_rooms_edit(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Edit or delete one room (its id is kept). A room that no longer exists returns to the list."""
        editing_id = self._editing_room_id
        existing = next((r for r in rooms.stored_rooms(self.config_entry.data) if r["id"] == editing_id), None)
        if existing is None:
            # Deleted elsewhere (another open settings dialog) since it was picked: never turn the edit into an add.
            _LOGGER.info("Room edit abandoned: the room no longer exists")
            self._editing_room_id = None
            return await self.async_step_rooms()
        return await self._room_form("rooms_edit", existing, user_input)

    @staticmethod
    def _room_steering_answers(existing: dict[str, Any] | None, user_input: dict[str, Any]) -> dict[str, Any]:
        """The steering answers of a Rooms form (Issue #1353 step 4).

        A form that shows the steering fields (``room_drives`` sent) owns them all: Home Assistant leaves a cleared
        optional field out, so a missing ``room_when`` means always and a missing time or occupancy entity means none.
        A submit without ``room_drives`` (an older form) keeps the room's stored answers.
        """
        stored = existing or {}
        if "room_drives" not in user_input:
            return {
                "drives": room_steering.room_drives(stored) or room_steering.DRIVES_NONE,
                "when": room_steering.room_when(stored),
                "schedule_start": stored.get(room_steering.CONF_SCHEDULE_START),
                "schedule_end": stored.get(room_steering.CONF_SCHEDULE_END),
                "occupancy_entity": stored.get(room_steering.CONF_OCCUPANCY_ENTITY),
            }
        return {
            "drives": str(user_input.get("room_drives") or room_steering.DRIVES_NONE),
            "when": str(user_input.get("room_when") or room_steering.WHEN_ALWAYS),
            "schedule_start": user_input.get("room_schedule_start") or None,
            "schedule_end": user_input.get("room_schedule_end") or None,
            # Issue #1587: "While in use" steers on the room's one in-use entity (stored as occupancy_entity too, so an
            # older release keeps steering on it after a downgrade).
            "occupancy_entity": user_input.get("room_in_use") or None,
        }

    def _room_offset_warning(self, editing_id: str | None, existing: dict[str, Any] | None, offset_f: float) -> bool:
        """Whether to show the large-offset warning now (Issue #1587): a large offset that is new or changed, not yet
        shown for this room and value. Showing it records it, so the identical resubmit saves (warn once)."""
        unit = self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)
        if not room_targets.offset_is_large(offset_f, unit):
            return False
        if existing is not None and offset_f == room_targets.room_target_offset_f(existing):
            return False
        if self._room_offset_acknowledged == (editing_id, offset_f):
            return False
        self._room_offset_acknowledged = (editing_id, offset_f)
        return True

    async def _commit_rooms(self, before: list[dict[str, Any]], after: list[dict[str, Any]]) -> None:
        """Save the Rooms list; when the bedroom room changed, also write the old sleep-sensor key (Issue #1353 step 4).

        The bedroom room ("drives both, during sleep") is the zone's sleep sensor. Writing the old key with it keeps
        the bedroom sensor for an older release that reads only that key (owner decision 2026-12-08).
        """
        session = {**self.config_entry.data, **self._updates}
        current_key = None if "sleep_indoor_temp_entity" in self._removed else session.get("sleep_indoor_temp_entity")
        write, sleep_sensor = room_steering.sleep_key_after_save(before, after, current_key)
        if not write:
            await self._commit_section({rooms.CONF_ROOMS: after})
        elif sleep_sensor is not None:
            await self._commit_section({rooms.CONF_ROOMS: after, "sleep_indoor_temp_entity": sleep_sensor})
        else:
            await self._commit_section({rooms.CONF_ROOMS: after}, clearable_keys=("sleep_indoor_temp_entity",))
        if write:
            _LOGGER.info("Bedroom sensor %s from the Rooms list", "set" if sleep_sensor else "cleared")

    async def _room_form(
        self, step_id: str, existing: dict[str, Any] | None, user_input: dict[str, Any] | None
    ) -> config_entries.ConfigFlowResult:
        """The add/edit form of one room: validate and save (a reload applies it), or show the form with errors."""
        errors: dict[str, str] = {}
        room_list = rooms.stored_rooms(self.config_entry.data)
        editing_id = existing["id"] if existing is not None else None

        if user_input is not None:
            if existing is not None and user_input.get("delete_room"):
                before = room_list
                room_list = [r for r in room_list if r["id"] != editing_id]
                await self._commit_rooms(before, room_list)
                # The room's two outputs go with it now; the reload (the repair above) rebuilds the rest (Issue #1353).
                room_tracker.remove_stale_room_entities(
                    self.hass, self.config_entry.entry_id, [r["id"] for r in room_list]
                )
                _LOGGER.info("Room deleted: rooms=%d", len(room_list))
                self._editing_room_id = None
                return await self.async_step_rooms()

            name = rooms.normalize_room_name(user_input.get("room_name"))
            sensor = str(user_input.get("room_sensor") or "")
            if existing is None and len(room_list) >= rooms.MAX_ROOMS:
                # Defensive: the list step offers no "Add" at the cap.
                errors["base"] = "rooms_max_reached"
            if name_error := rooms.room_name_error(name, room_list, editing_id):
                errors["room_name"] = name_error
            exists, is_temperature = self._room_sensor_facts(sensor)
            sensor_error = rooms.room_sensor_error(
                sensor,
                room_list,
                editing_id,
                exists=exists,
                is_temperature=is_temperature,
                main_sensor=self._zone_main_indoor_sensor(),
                outdoor_sensor=self._zone_outdoor_sensor(),
                companions=discover_companion_temp_sensors(self.hass, self.config_entry.data.get("climate_entity")),
            )
            if sensor_error:
                errors["room_sensor"] = sensor_error
            steering = self._room_steering_answers(existing, user_input)
            if steering_error := room_steering.steering_form_error(**steering, rooms=room_list, editing_id=editing_id):
                errors[_ROOM_STEERING_FORM_FIELDS[steering_error[0]]] = steering_error[1]
            # Issue #1920: "Has the fireplace" (a submit without it, an older form, keeps the room's stored answer)
            owns_fireplace = "room_fireplace" in user_input
            fireplace = (
                user_input.get("room_fireplace") is True if owns_fireplace else rooms.room_has_fireplace(existing or {})
            )
            if fireplace_error := rooms.fireplace_form_error(fireplace, room_list, editing_id):
                errors["room_fireplace"] = fireplace_error
            # Issue #1587: the form owns the target fields once it shows them (Home Assistant always sends the
            # priority, which has a default); a submit without it keeps the room's stored answers.
            owns_targets = "room_priority" in user_input
            unit = self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)
            stored_offset_f = room_targets.room_target_offset_f(existing or {})
            offset_f = (
                room_targets.offset_from_form(user_input.get("room_target_offset"), stored_offset_f, unit)
                if owns_targets
                else stored_offset_f
            )
            if not errors and owns_targets and self._room_offset_warning(editing_id, existing, offset_f):
                errors["room_target_offset"] = _ROOM_OFFSET_WARNING
                _LOGGER.info("Room target offset warning shown: offset_f=%.2f", offset_f)
            if errors:
                _LOGGER.info("Room rejected: errors=%s", ",".join(sorted(errors.values())))
            else:
                room = rooms.build_room(existing, name, sensor)
                if "room_drives" in user_input:
                    # Issue #1353 step 4: the form owns the steering fields once it shows them.
                    room = {
                        **{k: v for k, v in room.items() if k not in room_steering.STEERING_FIELDS},
                        **room_steering.steering_fields(**steering),
                    }
                if owns_targets:
                    # Issue #1587: each target field is stored only when it differs from its default.
                    room = {
                        **{k: v for k, v in room.items() if k not in room_targets.ROOM_TARGET_FIELDS},
                        **room_targets.target_fields(
                            offset_f=offset_f,
                            in_use_entity=user_input.get("room_in_use"),
                            priority=user_input.get("room_priority"),
                            balance=user_input.get("room_balance", room_targets.DEFAULT_BALANCE),
                            balance_entity=user_input.get("room_balance_entity"),
                        ),
                    }
                if owns_fireplace:
                    room = {
                        **{k: v for k, v in room.items() if k != rooms.CONF_ROOM_FIREPLACE},
                        **rooms.fireplace_fields(fireplace),
                    }
                self._room_offset_acknowledged = None
                before = room_list
                if existing is not None:
                    room_list = [room if r["id"] == editing_id else r for r in room_list]
                else:
                    room_list = [*room_list, room]
                await self._commit_rooms(before, room_list)
                _LOGGER.info("Room %s: rooms=%d", "updated" if existing is not None else "added", len(room_list))
                self._editing_room_id = None
                return await self.async_step_rooms()

        # A validation error keeps what the user just typed.
        stored = existing or {}
        unit = self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)
        defaults = (
            user_input
            if user_input is not None
            else {
                "room_name": stored.get("name", ""),
                "room_sensor": stored.get("sensor"),
                "room_target_offset": room_targets.offset_display(room_targets.room_target_offset_f(stored), unit),
                "room_priority": room_targets.room_priority(stored),
                # Issue #1587: one in-use entity per room (a room saved before reads its steering occupancy sensor).
                "room_in_use": room_targets.room_in_use_entity(stored),
                "room_balance": room_targets.room_balance_setting(stored),
                "room_balance_entity": room_targets.room_balance_entity(stored),
                "room_drives": room_steering.room_drives(stored) or room_steering.DRIVES_NONE,
                "room_when": stored.get(room_steering.CONF_WHEN),
                "room_schedule_start": stored.get(room_steering.CONF_SCHEDULE_START),
                "room_schedule_end": stored.get(room_steering.CONF_SCHEDULE_END),
                "room_fireplace": rooms.room_has_fireplace(stored),
            }
        )
        on_off = selector.EntitySelectorConfig(domain=list(room_targets.ON_OFF_DOMAINS))
        schema_dict: dict[Any, Any] = {
            vol.Required("room_name", default=defaults.get("room_name") or ""): selector.TextSelector(),
            # Domain only: the server rules decide what reads temperature (a device class, or a numeric reading in a
            # temperature unit), so a sensor with no device class can be picked too.
            vol.Required(
                "room_sensor", description={"suggested_value": defaults.get("room_sensor")}
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            # Issue #1587: the room's own target (an offset from the zone's range, in the zone's unit, a difference; no
            # limits, a large one warns), its priority, its one in-use entity and balancing.
            vol.Optional("room_target_offset", default=defaults.get("room_target_offset") or 0.0): (
                selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        step=0.1 if unit == CELSIUS else 0.5,
                        unit_of_measurement=UnitOfTemperature.CELSIUS
                        if unit == CELSIUS
                        else UnitOfTemperature.FAHRENHEIT,
                        mode=selector.NumberSelectorMode.BOX,
                    )
                )
            ),
            vol.Optional(
                "room_priority", default=defaults.get("room_priority") or room_targets.DEFAULT_PRIORITY
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(room_targets.PRIORITY_OPTIONS),
                    translation_key="room_priority",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("room_in_use", description={"suggested_value": defaults.get("room_in_use")}): (
                selector.EntitySelector(on_off)
            ),
            vol.Optional(
                "room_balance", default=defaults.get("room_balance", room_targets.DEFAULT_BALANCE) is not False
            ): selector.BooleanSelector(),
            vol.Optional("room_balance_entity", description={"suggested_value": defaults.get("room_balance_entity")}): (
                selector.EntitySelector(on_off)
            ),
            # Issue #1353 step 4: whether the room steers the thermostat (drives) and when. Advice only by default.
            vol.Required(
                "room_drives", default=defaults.get("room_drives") or room_steering.DRIVES_NONE
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(room_steering.DRIVES_OPTIONS),
                    translation_key="room_drives",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("room_when", description={"suggested_value": defaults.get("room_when")}): (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(room_steering.WHEN_OPTIONS),
                        translation_key="room_when",
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            ),
            vol.Optional(
                "room_schedule_start", description={"suggested_value": defaults.get("room_schedule_start")}
            ): selector.TimeSelector(),
            vol.Optional(
                "room_schedule_end", description={"suggested_value": defaults.get("room_schedule_end")}
            ): selector.TimeSelector(),
            # Issue #1920: the room the fireplace is in (left out of steering and balancing while the fire burns)
            vol.Optional("room_fireplace", default=defaults.get("room_fireplace") is True): selector.BooleanSelector(),
        }
        if existing is not None:
            schema_dict[vol.Optional("delete_room", default=False)] = selector.BooleanSelector()

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(schema_dict),
            errors=errors,
            description_placeholders={"max": str(rooms.MAX_ROOMS), "max_len": str(rooms.ROOM_NAME_MAX_LENGTH)},
        )

    # ---- Sensors & Fan ----

    async def async_step_sensors(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Door/window sensor and fan configuration."""
        errors: dict[str, str] = {}
        current: Any = self.config_entry.data
        if user_input is not None:
            # Convert minutes (UI) to seconds (internal storage)
            for key in (
                CONF_SENSOR_DEBOUNCE,
                CONF_MANUAL_GRACE_PERIOD,
                CONF_AUTOMATION_GRACE_PERIOD,
                CONF_OVERRIDE_CONFIRM_PERIOD,
            ):
                if key in user_input:
                    user_input[key] = int(user_input[key] * 60)
            clearable = (
                CONF_FAN_ENTITY,
                CONF_FAN_STATE_ENTITY,
                CONF_FAN_REMOTE_ENTITY,
                CONF_FIREPLACE_ENTITY,  # Issue #1545
                CONF_FIREPLACE_ROOM_SENSOR,
                CONF_OUTDOOR_AIR_BLOCK_ENTITY,  # Issue #1867
                CONF_VENTILATION_ENTITY,  # Issue #1914
                CONF_VENTILATION_OUTDOOR_AIR_ENTITY,
                CONF_VENTILATION_LEVEL_ENTITY,
            )
            merged = {**self.config_entry.data, **user_input}
            for key in clearable:
                if key not in user_input:
                    merged.pop(key, None)
            errors, warnings = _whf_setup_findings(
                self.hass, merged, self.config_entry.entry_id, fan_feedback_asked=True
            )
            if zone_registry.fireplace_signal_is_control_entity(
                self.hass, merged.get(CONF_FIREPLACE_ENTITY), merged, self.config_entry.entry_id
            ):
                errors[CONF_FIREPLACE_ENTITY] = _FIREPLACE_ERR_CONTROL_ENTITY  # it would be turned off as a fireplace
            if not errors and warnings and self._whf_acknowledged != warnings:
                # Issue #1144: warn once (nothing saved yet), accept the identical resubmit.
                self._whf_acknowledged = dict(warnings)
                errors = dict(warnings)
            elif not errors:
                user_input = humid_ceiling_to_fahrenheit(
                    user_input, self.config_entry.data, self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)
                )
                await self._commit_section(user_input, clearable_keys=clearable)
                return await self.async_step_init()
            current = merged  # re-show the form with what the user just entered

        is_celsius = self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT) == CELSIUS
        if user_input is not None and CONF_HUMID_AIR_GUARD_CEILING_F in user_input:
            ceiling_shown = float(user_input[CONF_HUMID_AIR_GUARD_CEILING_F])  # re-shown form: what was typed
            _d, ceiling_lo, ceiling_hi, ceiling_step = humid_ceiling_display(None, is_celsius)
        else:
            ceiling_shown, ceiling_lo, ceiling_hi, ceiling_step = humid_ceiling_display(
                self.config_entry.data.get(CONF_HUMID_AIR_GUARD_CEILING_F), is_celsius
            )

        return self.async_show_form(
            step_id="sensors",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "door_window_sensors",
                        default=current.get("door_window_sensors", []),
                    ): _entity_selector(
                        self.hass, ["binary_sensor"], multiple=True, keep=current.get("door_window_sensors", [])
                    ),
                    vol.Optional(
                        CONF_SENSOR_POLARITY_INVERTED,
                        default=current.get(CONF_SENSOR_POLARITY_INVERTED, False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_SENSOR_DEBOUNCE,
                        default=current.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS) // 60,
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=60,
                            step=1,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_MANUAL_GRACE_PERIOD,
                        default=current.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS) // 60,
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=240,
                            step=1,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_AUTOMATION_GRACE_PERIOD,
                        default=current.get(CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS) // 60,
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=240,
                            step=1,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_OVERRIDE_CONFIRM_PERIOD,
                        default=current.get(CONF_OVERRIDE_CONFIRM_PERIOD, DEFAULT_OVERRIDE_CONFIRM_SECONDS) // 60,
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=60,
                            step=1,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_FAN_MODE,
                        default=current.get(CONF_FAN_MODE, DEFAULT_FAN_MODE),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=FAN_MODE_OPTIONS,
                            translation_key=FAN_MODE_SELECTOR,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_HVAC_FAN_RESTRICT_MODE,
                        default=current.get(CONF_HVAC_FAN_RESTRICT_MODE, DEFAULT_HVAC_FAN_RESTRICT_MODE),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=HVAC_FAN_RESTRICT_OPTIONS,
                            translation_key=HVAC_FAN_RESTRICT_SELECTOR,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_FAN_ENTITY,
                        description={"suggested_value": current.get(CONF_FAN_ENTITY)},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain=list(WHF_ENTITY_DOMAINS))),
                    vol.Optional(
                        CONF_FAN_STATE_ENTITY,
                        description={"suggested_value": current.get(CONF_FAN_STATE_ENTITY)},
                    ): _entity_selector(
                        self.hass,
                        ["fan", "binary_sensor", "input_boolean", "switch"],
                        keep=current.get(CONF_FAN_STATE_ENTITY),
                    ),
                    vol.Optional(
                        CONF_FAN_STATE_FEEDBACK,
                        description={
                            "suggested_value": (
                                True
                                if current.get(CONF_FAN_STATE_ENTITY)
                                else current.get(CONF_FAN_STATE_FEEDBACK, False)
                            )
                        },
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_FAN_REMOTE_ENTITY,
                        description={"suggested_value": current.get(CONF_FAN_REMOTE_ENTITY)},
                    ): selector.EntitySelector(selector.EntitySelectorConfig(domain="event")),
                    vol.Optional(
                        CONF_FAN_MIN_RUNTIME_PER_HOUR,
                        default=current.get(CONF_FAN_MIN_RUNTIME_PER_HOUR, DEFAULT_FAN_MIN_RUNTIME_PER_HOUR),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0, max=60, step=1, unit_of_measurement="minutes", mode=selector.NumberSelectorMode.BOX
                        )
                    ),
                    vol.Optional(
                        CONF_NAT_VENT_SOFT_START_ENABLED,
                        default=current.get(CONF_NAT_VENT_SOFT_START_ENABLED, DEFAULT_NAT_VENT_SOFT_START_ENABLED),
                    ): selector.BooleanSelector(),
                    # Issue #1691 (#1507 H1): the humid-air guard and its dew point ceiling (absolute, display unit).
                    vol.Optional(
                        CONF_HUMID_AIR_GUARD_ENABLED,
                        default=current.get(CONF_HUMID_AIR_GUARD_ENABLED, DEFAULT_HUMID_AIR_GUARD_ENABLED),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_HUMID_AIR_GUARD_CEILING_F,
                        default=ceiling_shown,
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=ceiling_lo,
                            max=ceiling_hi,
                            step=ceiling_step,
                            unit_of_measurement=UNIT_SYMBOL[CELSIUS if is_celsius else FAHRENHEIT],
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    # Issue #1867: on while the outdoor air is not suitable (no window advice, no fan for outdoor air).
                    vol.Optional(
                        CONF_OUTDOOR_AIR_BLOCK_ENTITY,
                        description={"suggested_value": current.get(CONF_OUTDOOR_AIR_BLOCK_ENTITY)},
                    ): _entity_selector(
                        self.hass,
                        list(OUTDOOR_AIR_BLOCK_DOMAINS),
                        keep=current.get(CONF_OUTDOOR_AIR_BLOCK_ENTITY),
                    ),
                    # Issue #1914: the mechanical ventilator (ERV / HRV), read only; Climate Advisor never commands it.
                    vol.Optional(
                        CONF_VENTILATION_ENTITY,
                        description={"suggested_value": current.get(CONF_VENTILATION_ENTITY)},
                    ): _entity_selector(
                        self.hass, list(VENTILATION_SWITCH_DOMAINS), keep=current.get(CONF_VENTILATION_ENTITY)
                    ),
                    vol.Optional(
                        CONF_VENTILATION_OUTDOOR_AIR_ENTITY,
                        description={"suggested_value": current.get(CONF_VENTILATION_OUTDOOR_AIR_ENTITY)},
                    ): _entity_selector(
                        self.hass,
                        list(VENTILATION_SWITCH_DOMAINS),
                        keep=current.get(CONF_VENTILATION_OUTDOOR_AIR_ENTITY),
                    ),
                    vol.Optional(
                        CONF_VENTILATION_LEVEL_ENTITY,
                        description={"suggested_value": current.get(CONF_VENTILATION_LEVEL_ENTITY)},
                    ): _entity_selector(
                        self.hass, list(VENTILATION_LEVEL_DOMAINS), keep=current.get(CONF_VENTILATION_LEVEL_ENTITY)
                    ),
                    # Issue #1545: the fireplace / wood stove "on" signal, its room's sensor, the turn-off on leaving.
                    vol.Optional(
                        CONF_FIREPLACE_ENTITY,
                        description={"suggested_value": current.get(CONF_FIREPLACE_ENTITY)},
                    ): _entity_selector(
                        self.hass,
                        ["switch", "input_boolean", "binary_sensor"],
                        keep=current.get(CONF_FIREPLACE_ENTITY),
                    ),
                    vol.Optional(
                        CONF_FIREPLACE_ROOM_SENSOR,
                        description={"suggested_value": current.get(CONF_FIREPLACE_ROOM_SENSOR)},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
                    ),
                    vol.Optional(
                        CONF_FIREPLACE_OFF_WHEN_AWAY,
                        default=current.get(CONF_FIREPLACE_OFF_WHEN_AWAY, DEFAULT_FIREPLACE_OFF_WHEN_AWAY),
                    ): selector.BooleanSelector(),
                    # Issue #1882: whether the blower spreads the fire's heat (applies live, no reload).
                    vol.Optional(
                        CONF_FIREPLACE_BLOWER_CIRCULATION,
                        default=current.get(CONF_FIREPLACE_BLOWER_CIRCULATION, DEFAULT_FIREPLACE_BLOWER_CIRCULATION),
                    ): selector.BooleanSelector(),
                    # Issue #1892: hold heating at Away while the fire burns (default off; applies live, no reload).
                    vol.Optional(
                        CONF_FIREPLACE_HEAT_HOLD,
                        default=current.get(CONF_FIREPLACE_HEAT_HOLD, DEFAULT_FIREPLACE_HEAT_HOLD),
                    ): selector.BooleanSelector(),
                }
            ),
        )

    # ---- Occupancy ----

    async def async_step_occupancy(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Occupancy awareness configuration."""
        errors: dict[str, str] = {}
        current = self.config_entry.data
        has_second = bool(current.get(CONF_SECOND_CLIMATE_ENTITY))
        if user_input is not None:
            for key in (CONF_ARRIVAL_GRACE_MINUTES, CONF_AWAY_DELAY_MINUTES):
                if key in user_input:
                    user_input[key] = int(user_input[key])
            if CONF_WELCOME_HOME_DEBOUNCE in user_input:
                user_input[CONF_WELCOME_HOME_DEBOUNCE] = int(user_input[CONF_WELCOME_HOME_DEBOUNCE] * 60)
            # Issue #1985: the "When away" choices, normalized. Off with a safe temperature blank is a warning (saved on
            # the identical resubmit, the #1347 rule): the held edge then uses the Vacation temperature in force.
            for key in _AWAY_STRATEGY_KEYS:
                if key in user_input:
                    user_input[key] = away_strategy(user_input, key)
            if not has_second:
                user_input.pop(CONF_AWAY_STRATEGY_SECOND, None)
            merged = {**current, **user_input}
            if not has_second:
                merged.pop(CONF_AWAY_STRATEGY_SECOND, None)
            blank = away_off_blank_limit_warnings(merged)
            full_off = away_full_off_warnings(merged)
            if blank or full_off:
                acknowledged: dict[str, Any] = {"warnings": {**blank, **full_off}, "values": dict(user_input)}
                if self._occupancy_acknowledged != acknowledged:
                    self._occupancy_acknowledged = acknowledged
                    errors.update(full_off)
                    if blank:
                        # a restart choice's own warning keeps its field: the blank one then goes above the form
                        field = next((k for k in _AWAY_STRATEGY_KEYS if merged.get(k) in AWAY_OFF_STRATEGIES), "base")
                        errors[field] = next(iter(blank.values()))
            if not errors:
                self._occupancy_acknowledged = {}
                await self._commit_section(
                    user_input, clearable_keys=(CONF_HOME_TOGGLE, CONF_VACATION_TOGGLE, CONF_GUEST_TOGGLE)
                )
                return await self.async_step_init()

        strategy_fields: dict[Any, Any] = {}
        for key in (CONF_AWAY_STRATEGY_MAIN, CONF_AWAY_STRATEGY_SECOND) if has_second else (CONF_AWAY_STRATEGY_MAIN,):
            shown = user_input.get(key) if user_input is not None else None
            strategy_fields[vol.Optional(key, default=away_strategy({key: shown or current.get(key)}, key))] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(AWAY_STRATEGY_OPTIONS),
                        translation_key=AWAY_STRATEGY_SELECTOR,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            )

        return self.async_show_form(
            step_id="occupancy",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_HOME_TOGGLE,
                        description={"suggested_value": current.get(CONF_HOME_TOGGLE)},
                    ): _entity_selector(
                        self.hass, ["input_boolean", "binary_sensor", "switch"], keep=current.get(CONF_HOME_TOGGLE)
                    ),
                    vol.Optional(
                        CONF_HOME_TOGGLE_INVERT,
                        default=current.get(CONF_HOME_TOGGLE_INVERT, False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_VACATION_TOGGLE,
                        description={"suggested_value": current.get(CONF_VACATION_TOGGLE)},
                    ): _entity_selector(
                        self.hass, ["input_boolean", "binary_sensor", "switch"], keep=current.get(CONF_VACATION_TOGGLE)
                    ),
                    vol.Optional(
                        CONF_VACATION_TOGGLE_INVERT,
                        default=current.get(CONF_VACATION_TOGGLE_INVERT, False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_GUEST_TOGGLE,
                        description={"suggested_value": current.get(CONF_GUEST_TOGGLE)},
                    ): _entity_selector(
                        self.hass, ["input_boolean", "binary_sensor", "switch"], keep=current.get(CONF_GUEST_TOGGLE)
                    ),
                    vol.Optional(
                        CONF_GUEST_TOGGLE_INVERT,
                        default=current.get(CONF_GUEST_TOGGLE_INVERT, False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_WELCOME_HOME_DEBOUNCE,
                        default=current.get(CONF_WELCOME_HOME_DEBOUNCE, DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS) // 60,
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=480,
                            step=5,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_AWAY_DELAY_MINUTES,
                        default=away_delay_minutes(current),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=MIN_AWAY_DELAY_MINUTES,
                            max=MAX_AWAY_DELAY_MINUTES,
                            step=1,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_ARRIVAL_GRACE_MINUTES,
                        default=int(current.get(CONF_ARRIVAL_GRACE_MINUTES, DEFAULT_ARRIVAL_GRACE_MINUTES)),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0,
                            max=MAX_ARRIVAL_GRACE_MINUTES,
                            step=5,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    **strategy_fields,
                }
            ),
            errors=errors,
        )

    # ---- Schedule (Issue #2055): where the times come from, then that choice's own page ----
    #
    # Nothing is saved before the last page (``_save_schedule``). No key stores the choice: an Awake Schedule that is
    # set means "a Home Assistant schedule", a missing one "the same times every day".

    async def async_step_schedule(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """First page: where wake-up and bedtime come from, and what does not depend on that choice."""
        if user_input is not None:
            self._schedule_answers = {k: v for k, v in user_input.items() if k != WAKE_BED_FROM}
            if user_input[WAKE_BED_FROM] == WAKE_BED_FROM_HA_SCHEDULE:
                return await self.async_step_schedule_helper()
            return await self.async_step_schedule_times()

        current = self.config_entry.data
        chosen = WAKE_BED_FROM_HA_SCHEDULE if current.get(CONF_AWAKE_SCHEDULE_ENTITY) else WAKE_BED_FROM_SAME_TIMES
        return self.async_show_form(
            step_id="schedule",
            data_schema=vol.Schema(
                {
                    vol.Required("wake_bed_from", default=chosen): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[WAKE_BED_FROM_SAME_TIMES, WAKE_BED_FROM_HA_SCHEDULE],
                            mode=selector.SelectSelectorMode.LIST,
                            translation_key=WAKE_BED_FROM,
                        )
                    ),
                    vol.Optional(
                        CONF_AWAKE_START_EARLY, default=current.get(CONF_AWAKE_START_EARLY, False)
                    ): selector.BooleanSelector(),
                    vol.Required(
                        "briefing_time",
                        default=current.get("briefing_time", "06:00:00"),
                    ): selector.TimeSelector(),
                }
            ),
        )

    async def async_step_schedule_times(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Last page for the same times every day: saving turns a Home Assistant schedule off."""
        if user_input is not None:
            return await self._save_schedule(user_input)
        current = self.config_entry.data
        return self.async_show_form(
            step_id="schedule_times",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "wake_time",
                        default=current.get("wake_time", DEFAULT_SCHEDULE_TIMES[CONF_WAKE_TIME]),
                    ): selector.TimeSelector(),
                    vol.Required(
                        "sleep_time",
                        default=current.get("sleep_time", DEFAULT_SCHEDULE_TIMES[CONF_SLEEP_TIME]),
                    ): selector.TimeSelector(),
                }
            ),
        )

    async def async_step_schedule_helper(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Pick the Home Assistant schedule; the page says how to draw it and that the two times are off."""
        errors: dict[str, str] = {}
        saved = self.config_entry.data.get(CONF_AWAKE_SCHEDULE_ENTITY)
        picked = self._schedule_picked or saved
        if user_input is not None:
            picked = user_input[CONF_AWAKE_SCHEDULE_ENTITY]
            week = await async_read_week(self.hass, picked)
            if picked != saved:  # the saved one may be away for a moment: that must not lock these pages
                if week is None:
                    errors[CONF_AWAKE_SCHEDULE_ENTITY] = "awake_schedule_unreadable"
                elif week.is_empty:
                    errors[CONF_AWAKE_SCHEDULE_ENTITY] = "awake_schedule_empty"
            if not errors:
                self._schedule_picked = picked
                return await self._show_schedule_review(week)
            _LOGGER.info("Awake schedule not accepted: %s", errors[CONF_AWAKE_SCHEDULE_ENTITY])

        wake, bed = self._own_minutes()
        return self.async_show_form(
            step_id="schedule_helper",
            data_schema=vol.Schema(
                {
                    # Issue #2008: a schedule helper that is on while the household is awake: each day's own times.
                    vol.Required(CONF_AWAKE_SCHEDULE_ENTITY, description={"suggested_value": picked}): _entity_selector(
                        self.hass, ["schedule"], keep=saved
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "example": self._words(example_msg(wake, bed)),
                "own_times": self._words(own_times_msg(wake, bed)),
                "docs_url": AWAKE_SCHEDULE_DOCS_URL,
            },
        )

    async def async_step_schedule_review(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Last page for a Home Assistant schedule: the week read back; submitting it saves."""
        if user_input is None:
            return await self.async_step_schedule_helper()
        return await self._save_schedule({CONF_AWAKE_SCHEDULE_ENTITY: self._schedule_picked})

    async def _show_schedule_review(self, week: Week | None) -> config_entries.ConfigFlowResult:
        """The picked schedule's week in words, with what looks wrong in it (it warns, it never blocks)."""
        wake, bed = self._own_minutes()
        if week is None:
            lines = [i18n.Msg("settings.week.unreadable", wake=i18n.Clock(wake), bed=i18n.Clock(bed))]
            check = ""
        else:
            lines = week_lines(build_plan(week.days, wake, bed))
            findings = check_week(week.days, wake, bed)
            check = self._words(i18n.Msg("settings.week.check" if findings else "settings.week.check_ok"))
            check += "".join(f"\n- {self._words(finding_msg(finding))}" for finding in findings)
            _LOGGER.info("Awake schedule read back before saving: %s", [f.kind for f in findings] or "no warnings")
        state = self.hass.states.get(self._schedule_picked)
        return self.async_show_form(
            step_id="schedule_review",
            data_schema=vol.Schema({}),
            description_placeholders={
                "schedule": state.name if state is not None else self._schedule_picked,
                "week": "\n".join(f"- {self._words(line)}" for line in lines),
                "check": check,
            },
        )

    async def _save_schedule(self, times: dict[str, Any]) -> config_entries.ConfigFlowResult:
        """Save every Schedule page at once: a choice without an Awake Schedule clears it, the two times stay."""
        await self._commit_section({**self._schedule_answers, **times}, clearable_keys=(CONF_AWAKE_SCHEDULE_ENTITY,))
        return await self.async_step_init()

    def _own_minutes(self) -> tuple[int, int]:
        """The zone's own wake-up time and bedtime, in minutes after midnight."""
        data = self.config_entry.data
        return _normal_minute(data, CONF_WAKE_TIME), _normal_minute(data, CONF_SLEEP_TIME)

    def _words(self, msg: i18n.Msg) -> str:
        """``msg`` in Home Assistant's language."""
        return i18n.render(msg, i18n.hass_language(self.hass))

    # ---- Scheduler: TOU cost-period schedules (Issue #786) ----
    #
    # Issues #1558/#1565: each schedule may also be limited to cooling or heating days, and enabled by an entity.
    #
    # Pre-conditioning banks toward the home's own comfort-band edge, timed from its learned thermal response rate.
    # Issue #786 kept every temperature field off this form; the owner reversed that rule on 2026-12-22 (Issue #1984):
    # each schedule may limit its own pre-heat ("Pre-heat no higher than") and pre-cool ("Pre-cool no lower than"),
    # blank = no limit, so a morning and an evening period can differ. The limits only ever make the bank smaller.
    # They are absolute temperatures shown in the zone's unit and stored in °F with the setpoints page's no-drift rule.
    # The "during the period" choice (Normal / Lower / Off) and its "Lower by" amount (#1984 parts B and C) are on this
    # same form, per schedule (owner decision 2026-12-22), so a morning period can be Lower and an evening one Off. See
    # scheduler.py's module docstring and docs/scheduler-spec.md.

    @staticmethod
    def _format_schedule_summary(schedule: dict[str, Any], texts: Mapping[str, str]) -> str:
        """One-line summary for the scheduler list step's option labels.

        The words (all days, the weekday names, High/Low, unnamed and the sentence shape) come from ``texts``
        (``_async_texts``: strings.json, translated by HA); the schedule's own name and window are data.
        """
        days = schedule.get("days", [])
        days_label = (
            _text(texts, "schedule_all_days")
            if ALL_DAYS in days
            else "/".join(texts.get(f"weekday.{d}", d.capitalize()) for d in days)
        )
        tag_label = _text(
            texts, "schedule_cost_high" if schedule.get("cost_tag") == COST_TAG_HIGH else "schedule_cost_low"
        )
        name = schedule.get("name") or _text(texts, "schedule_unnamed")
        window = f"{schedule.get('start')}-{schedule.get('end')}"
        if schedule.get("hours_entity"):
            days_label, window = "", schedule["hours_entity"]  # Issue #891: the entity gives the days and hours
        # Issues #1558/#1565: which days it pre-conditions on, and the entity that enables it -- read the way the
        # engine reads it (an unrecognised applies_to means both), so a stray stored value never breaks this page.
        # One whole sentence per combination (HA text has plain placeholders only; no joined fragments).
        parsed = schedule_from_dict(schedule)
        applies_to = parsed.applies_to if parsed is not None else APPLIES_TO_BOTH
        entity = parsed.condition_entity if parsed is not None else None
        key = "schedule_summary" + {APPLIES_TO_COOL: "_cool", APPLIES_TO_HEAT: "_heat"}.get(applies_to, "")
        key += "_entity" if entity else ""
        text = _text(texts, key, name=name, days=days_label, window=window, cost=tag_label, entity=entity or "")
        return " ".join(text.split())  # no gap where the days were

    @staticmethod
    def _schedule_limit_f(typed: Any, stored_f: float | None, shown: float | None, unit: str) -> float | None:
        """A submitted pre-heat / pre-cool limit as stored °F (Issue #1984): blank = None (no limit); the value the
        form showed for the stored one keeps the stored °F exactly (no rounding drift on a re-save of a °C page)."""
        if typed is None or typed == "":
            return None
        value = float(typed)
        if stored_f is not None and shown is not None and value == shown:
            return float(stored_f)
        return round(to_fahrenheit(value, unit), 4)

    async def async_step_scheduler(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """List existing TOU cost-period schedules; choose one to edit, or add a new one."""
        schedules: list[dict[str, Any]] = list(self.config_entry.data.get("schedules", []))

        if user_input is not None:
            selection = user_input["manage"]
            self._editing_schedule_id = None if selection == SCHEDULER_ADD else selection
            return await self.async_step_scheduler_edit()

        texts = await _async_texts(self.hass)
        options = [
            selector.SelectOptionDict(value=s["id"], label=self._format_schedule_summary(s, texts)) for s in schedules
        ]
        if len(schedules) < MAX_SCHEDULES:
            options.append(selector.SelectOptionDict(value=SCHEDULER_ADD, label=_text(texts, "schedule_add_new")))

        return self.async_show_form(
            step_id="scheduler",
            data_schema=vol.Schema(
                {
                    vol.Required("manage"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
            description_placeholders={"count": str(len(schedules)), "max": str(MAX_SCHEDULES)},
        )

    async def async_step_scheduler_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add, edit, or delete one TOU cost-period schedule."""
        errors: dict[str, str] = {}
        schedules: list[dict[str, Any]] = list(self.config_entry.data.get("schedules", []))
        editing_id = self._editing_schedule_id
        existing = next((s for s in schedules if s["id"] == editing_id), None) if editing_id else None

        # Issue #1984: the pre-heat / pre-cool limits, shown in the zone's unit (°F stored), on the setpoint range.
        unit = self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)
        is_celsius = unit == CELSIUS
        limit_lo, limit_hi, _limit_default, limit_step = setpoint_slider_ranges(is_celsius)["comfort_heat"]
        existing_parsed = schedule_from_dict(existing) if existing is not None else None
        stored_limits: dict[str, float | None] = {
            k: getattr(existing_parsed, k) if existing_parsed is not None else None for k in SCHEDULE_TEMP_FIELDS
        }
        shown_limits = {
            k: _display_default(v, is_celsius, limit_lo, limit_hi) for k, v in stored_limits.items() if v is not None
        }
        # Issue #1984 (part B): "Lower by", a °F difference shown in the zone's unit.
        stored_lower_by = float(existing_parsed.lower_by_f) if existing_parsed is not None else LOWER_BY_DEFAULT_F

        during_typed = user_input.get("during_period") if user_input is not None else None
        asks_arrival = during_typed in (DURING_LOWER, DURING_OFF)

        if user_input is not None:
            if existing is not None and user_input.get("delete_schedule"):
                schedules = [s for s in schedules if s["id"] != editing_id]
                await self._commit_section({"schedules": schedules})
                self._editing_schedule_id = None
                return await self.async_step_scheduler()

            if not user_input.get("days"):
                errors["days"] = "schedule_days_required"
            start_raw = user_input.get("start")
            end_raw = user_input.get("end")
            # Compare parsed hour/minute values (seconds ignored), matching
            # scheduler.py's _parse_hhmm()/is_schedule_active_at() semantics exactly —
            # otherwise "16:00:00" vs "16:00:30" passes this raw-string check but both
            # resolve to the identical 16.0-hour boundary, producing the same degenerate
            # near-24-hour-active window this validation exists to prevent.
            if start_raw is not None and end_raw is not None and _parse_hhmm(start_raw) == _parse_hhmm(end_raw):
                errors["end"] = "schedule_start_end_equal"
            # Issue #891: a newly picked source must give hours; the saved one may be away for a moment.
            hours_entity = user_input.get("hours_entity") or None
            if (
                hours_entity
                and hours_entity != (existing or {}).get("hours_entity")
                and await async_read_hours(self.hass, hours_entity) is None
            ):
                errors["hours_entity"] = "schedule_hours_unreadable"
            if not errors and asks_arrival and "on_arrival" not in user_input:
                # Issue #1984: the choice belongs to Lower and Off, so it appears once one of them is chosen.
                errors["on_arrival"] = "schedule_on_arrival_choose"
            if not errors:
                # Issues #1558/#1565: one field list (scheduler.SCHEDULE_FIELDS). The form's fields are written from
                # the input -- an optional field left blank or at its default is dropped, so clearing the enable entity
                # removes it -- and any stored field this form does not show is kept.
                kept_extra = {k: v for k, v in (existing or {}).items() if k not in SCHEDULE_FIELDS}
                new_schedule = {
                    **kept_extra,
                    "id": existing["id"] if existing else uuid.uuid4().hex,
                    "name": user_input["name"],
                    "days": list(user_input["days"]),
                    "start": user_input["start"],
                    "end": user_input["end"],
                    # cost_tag selector removed from the form (Issue #786 follow-up) —
                    # COST_TAG_LOW has zero live behavioral consumers anywhere in
                    # scheduler.py/automation.py/coordinator.py, so every schedule
                    # created/edited via the UI is hardcoded to "high". scheduler.py
                    # keeps parsing any cost_tag value permissively for backward
                    # compat with pre-existing "low" schedules (dead-but-harmless,
                    # deliberately not removed there).
                    "cost_tag": COST_TAG_HIGH,
                    "applies_to": user_input.get("applies_to") or APPLIES_TO_BOTH,
                    "condition_entity": user_input.get("condition_entity") or None,
                    "hours_entity": hours_entity,  # Issue #891
                    # Issue #1984: blank (omitted) = no limit; a value left as shown keeps the stored °F exactly.
                    **{
                        k: self._schedule_limit_f(user_input.get(k), stored_limits[k], shown_limits.get(k), unit)
                        for k in SCHEDULE_TEMP_FIELDS
                    },
                    # Issue #1984 (part B): what happens during the period, and its "Lower by" (a °F difference,
                    # no-drift: a value left as shown keeps the stored °F). Default values are dropped when stored.
                    "during_period": during_typed or DURING_NORMAL,
                    "lower_by_f": (
                        _delta_to_fahrenheit(user_input["lower_by_f"], stored_lower_by, _LOWER_BY_BOUNDS_F, unit)
                        if user_input.get("lower_by_f") is not None
                        else stored_lower_by
                    ),
                    # Issue #1984: only a Lower or Off period has a choice for an arrival during it.
                    "on_arrival": (user_input.get("on_arrival") or ON_ARRIVAL_STAY)
                    if asks_arrival
                    else ON_ARRIVAL_STAY,
                }
                parsed = schedule_from_dict(new_schedule)
                warnings = schedule_limit_warnings(parsed, dict(self.config_entry.data)) if parsed is not None else {}
                shown = {"warnings": warnings, "values": dict(user_input)}
                if warnings and getattr(self, "_schedule_limits_acknowledged", {}) != shown:
                    # Issue #1984: warn, never block (the #1347 pattern); the identical resubmit saves it.
                    self._schedule_limits_acknowledged = shown
                    errors.update(warnings)
                    _LOGGER.info("TOU schedule limit warning shown: %s", sorted(warnings.values()))
            if not errors:
                self._schedule_limits_acknowledged = {}
                new_schedule = {**kept_extra, **schedule_to_dict(parsed)} if parsed is not None else new_schedule
                if existing is not None:
                    schedules = [new_schedule if s["id"] == editing_id else s for s in schedules]
                elif len(schedules) < MAX_SCHEDULES:
                    schedules = [*schedules, new_schedule]
                # else: an add attempted past the cap is silently ignored — defensive
                # only, since the list step already omits "+ Add" once at MAX_SCHEDULES.
                await self._commit_section({"schedules": schedules})
                self._editing_schedule_id = None
                return await self.async_step_scheduler()

        # ALL_DAYS ("all") is intentionally NOT offered here — it's functionally
        # identical to checking all 7 weekday boxes (_days_match() in scheduler.py
        # treats both as equivalent), so the sentinel is redundant UI surface.
        # scheduler.py's ALL_DAYS/_days_match() handling is untouched for backward
        # compat: existing pending golden scenarios and any already-saved schedule
        # may still use days=["all"], and _format_schedule_summary() above keeps
        # its "All days" display branch as a defensive case for those.
        day_options = list(WEEKDAY_ABBREVS)
        # Error-redisplay must preserve what the user just typed, not revert to the
        # pre-edit (or blank/new-schedule) defaults — otherwise every field wipes on
        # a validation error (e.g. missing days), forcing the user to re-enter
        # everything just to fix one field.
        defaults = user_input if user_input is not None else (existing or {})

        schema_dict: dict[Any, Any] = {
            vol.Required("name", default=defaults.get("name", "")): selector.TextSelector(),
            vol.Required("days", default=list(defaults.get("days", []))): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=day_options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key=WEEKDAY_SELECTOR,
                )
            ),
            vol.Required("start", default=defaults.get("start", "16:00:00")): selector.TimeSelector(),
            vol.Required("end", default=defaults.get("end", "21:00:00")): selector.TimeSelector(),
            # Issue #891: the entity that gives the hours instead (suggested, not default, so it can be cleared).
            vol.Optional(
                "hours_entity", description={"suggested_value": defaults.get("hours_entity")}
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain=list(HOURS_ENTITY_DOMAINS))),
            # cost_tag selector removed from the form (Issue #786 follow-up) — see the
            # commit-path comment above. Always hardcoded to COST_TAG_HIGH there.
            # Issue #1558: the days this schedule pre-conditions on (default both = before #1558).
            vol.Optional(
                "applies_to",
                default=defaults.get("applies_to")
                if defaults.get("applies_to") in APPLIES_TO_VALUES
                else APPLIES_TO_BOTH,
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(APPLIES_TO_VALUES),
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key="schedule_applies_to",  # labels: strings.json selector.schedule_applies_to
                )
            ),
            # Issue #1565: optional enable entity (suggested, not default, so it can be cleared).
            vol.Optional(
                "condition_entity", description={"suggested_value": defaults.get("condition_entity")}
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain=list(CONDITION_ENTITY_DOMAINS))),
        }
        # Issue #1984: optional pre-heat / pre-cool limits (suggested, not default, so blank = no limit), in the zone's
        # unit. A re-shown form (warnings, errors) keeps what the occupant typed.
        limit_values = user_input if user_input is not None else shown_limits
        limit_selector = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=limit_lo,
                max=limit_hi,
                step=limit_step,
                unit_of_measurement=UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        schema_dict[vol.Optional("preheat_max", description={"suggested_value": limit_values.get("preheat_max")})] = (
            limit_selector
        )
        schema_dict[vol.Optional("precool_min", description={"suggested_value": limit_values.get("precool_min")})] = (
            limit_selector
        )
        # Issue #1984 (parts B and C): what happens during the high-cost period (Normal / Lower / Off) and its amount.
        during_default = defaults.get("during_period")
        schema_dict[
            vol.Optional(
                "during_period",
                default=during_default if during_default in DURING_PERIOD_VALUES else DURING_NORMAL,
            )
        ] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(DURING_PERIOD_VALUES),
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key="schedule_during_period",  # labels: strings.json selector.schedule_during_period
            )
        )
        lower_shown, lower_lo, lower_hi, lower_step = _delta_display(_LOWER_BY_BOUNDS_F, stored_lower_by, is_celsius)
        lower_default = user_input.get("lower_by_f", lower_shown) if user_input is not None else lower_shown
        schema_dict[vol.Optional("lower_by_f", default=lower_default)] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=lower_lo,
                max=lower_hi,
                step=lower_step,
                unit_of_measurement=UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        # Issue #1984: "If someone comes home during this period", shown only for a Lower or Off period.
        if during_default in (DURING_LOWER, DURING_OFF):
            arrival_default = defaults.get("on_arrival", (existing or {}).get("on_arrival"))
            schema_dict[
                vol.Optional(
                    "on_arrival", default=arrival_default if arrival_default in ON_ARRIVAL_VALUES else ON_ARRIVAL_STAY
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(ON_ARRIVAL_VALUES),
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key="schedule_on_arrival",  # labels: strings.json selector.schedule_on_arrival
                )
            )
        if existing is not None:
            schema_dict[vol.Optional("delete_schedule", default=False)] = selector.BooleanSelector()

        return self.async_show_form(
            step_id="scheduler_edit",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
        )

    # ---- Comfort periods (Issue #2004) ----
    #
    # Other comfort temperatures while a Home Assistant schedule (or any on/off entity) is on. The times stay in Home
    # Assistant; the list order is the priority. Same list-then-edit pages as the time-of-use schedules above.

    async def async_step_comfort_periods(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """List the comfort periods in priority order; choose one to edit, or add a new one."""
        if user_input is not None:
            selection = user_input["period_manage"]
            self._editing_period_id = None if selection == SCHEDULER_ADD else selection
            return await self.async_step_comfort_periods_edit()

        periods: list[dict[str, Any]] = list(self.config_entry.data.get(CONF_COMFORT_PERIODS, []))
        texts = await _async_texts(self.hass)
        unit = self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)
        symbol = UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT])
        options = [
            selector.SelectOptionDict(
                value=p["id"],
                label=_text(
                    texts,
                    "period_summary",
                    name=p.get("name") or _text(texts, "schedule_unnamed"),
                    entity=p.get("entity", ""),
                    heat=f"{display_temp(p['heat'], unit):g}{symbol}",
                    cool=f"{display_temp(p['cool'], unit):g}{symbol}",
                ),
            )
            for p in periods
        ]
        if len(periods) < MAX_COMFORT_PERIODS:
            options.append(selector.SelectOptionDict(value=SCHEDULER_ADD, label=_text(texts, "period_add_new")))
        return self.async_show_form(
            step_id="comfort_periods",
            data_schema=vol.Schema(
                {
                    vol.Required("period_manage"): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.LIST)
                    ),
                }
            ),
            description_placeholders={"count": str(len(periods)), "max": str(MAX_COMFORT_PERIODS)},
        )

    async def async_step_comfort_periods_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add, edit, move or delete one comfort period."""
        errors: dict[str, str] = {}
        config = self.config_entry.data
        periods: list[dict[str, Any]] = list(config.get(CONF_COMFORT_PERIODS, []))
        index = next((i for i, p in enumerate(periods) if p["id"] == self._editing_period_id), None)
        existing = periods[index] if index is not None else None
        unit = config.get(CONF_TEMP_UNIT, FAHRENHEIT)
        is_celsius = unit == CELSIUS
        ranges = setpoint_slider_ranges(is_celsius)
        last_place = len(periods) + (1 if existing is None else 0)

        # A new period starts from the comfort temperatures in the settings. ``shown`` is what the form displays for the
        # stored °F: a value left as shown keeps the stored °F exactly.
        stored: dict[str, float] = {}
        shown: dict[str, float] = {}
        for side in ("heat", "cool"):
            setting = f"comfort_{side}"
            lo, hi, default, _step = ranges[setting]
            fallback = config.get(setting)
            stored[side] = float(
                existing[side] if existing else to_fahrenheit(default, unit) if fallback is None else fallback
            )
            shown[side] = _display_default(stored[side], is_celsius, lo, hi)

        if user_input is not None:
            if existing is not None and user_input.get("delete_period"):
                await self._commit_section({CONF_COMFORT_PERIODS: [p for p in periods if p["id"] != existing["id"]]})
                self._editing_period_id = None
                return await self.async_step_comfort_periods()
            heat, cool = (
                self._schedule_limit_f(user_input[f"period_{side}"], stored[side], shown[side], unit)
                for side in ("heat", "cool")
            )
            start_early = bool(user_input.get("period_start_early"))
            if heat is None or cool is None or heat >= cool:
                errors["period_heat"] = "period_heat_not_below_cool"
            elif start_early and not user_input["period_entity"].startswith("schedule."):
                errors["period_start_early"] = "period_start_early_needs_schedule"
            else:
                warnings = {
                    f"period_{field.removeprefix('comfort_')}": key
                    for field, key in _setpoint_warnings(
                        self.hass, config.get("climate_entity"), {"comfort_heat": heat, "comfort_cool": cool}
                    ).items()
                }
                submitted = {"warnings": warnings, "values": dict(user_input)}
                if warnings and getattr(self, "_period_acknowledged", {}) != submitted:
                    # Warn, never block (the #1347 pattern); the identical resubmit saves it.
                    self._period_acknowledged = submitted
                    errors.update(warnings)
                    _LOGGER.info("Comfort period warning shown: %s", sorted(warnings.values()))
            if not errors:
                self._period_acknowledged = {}
                record = {
                    "id": existing["id"] if existing else uuid.uuid4().hex,
                    "name": str(user_input.get("period_name") or "").strip(),
                    "entity": user_input["period_entity"],
                    "heat": heat,
                    "cool": cool,
                }
                if start_early or "start_early" in (existing or {}):
                    record["start_early"] = start_early
                if existing is not None or len(periods) < MAX_COMFORT_PERIODS:
                    periods = placed(periods, record, int(user_input.get("period_position") or last_place))
                    await self._commit_section({CONF_COMFORT_PERIODS: periods})
                self._editing_period_id = None
                return await self.async_step_comfort_periods()

        values = user_input or {
            "period_name": (existing or {}).get("name", ""),
            "period_entity": (existing or {}).get("entity"),
            "period_heat": shown["heat"],
            "period_cool": shown["cool"],
            "period_start_early": (existing or {}).get("start_early", False),
            "period_position": index + 1 if index is not None else last_place,
        }

        def _temp_box(setting: str) -> selector.NumberSelector:
            lo, hi, _default, step = ranges[setting]
            return selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=lo,
                    max=hi,
                    step=step,
                    unit_of_measurement=UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
                    mode=selector.NumberSelectorMode.BOX,
                )
            )

        schema: dict[Any, Any] = {
            vol.Required("period_name", default=values.get("period_name", "")): selector.TextSelector(),
            vol.Required(
                "period_entity", description={"suggested_value": values.get("period_entity")}
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain=["schedule", *CONDITION_ENTITY_DOMAINS])),
            vol.Required("period_heat", default=values["period_heat"]): _temp_box("comfort_heat"),
            vol.Required("period_cool", default=values["period_cool"]): _temp_box("comfort_cool"),
            vol.Optional(
                "period_start_early", default=values.get("period_start_early", False)
            ): selector.BooleanSelector(),
        }
        if last_place > 1:
            schema[vol.Optional("period_position", default=values.get("period_position") or last_place)] = (
                selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=last_place, step=1, mode=selector.NumberSelectorMode.BOX)
                )
            )
        if existing is not None:
            schema[vol.Optional("delete_period", default=False)] = selector.BooleanSelector()
        return self.async_show_form(step_id="comfort_periods_edit", data_schema=vol.Schema(schema), errors=errors)

    # ---- Notifications (Issue #50) ----

    async def async_step_notifications(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Notification preferences — per-event push and email toggles."""
        if user_input is not None:
            await self._commit_section(user_input)
            return await self.async_step_init()

        current = self.config_entry.data

        return self.async_show_form(
            step_id="notifications",
            data_schema=vol.Schema(
                {
                    # Issue #817 Part 3: on a multi-zone install, only one zone should send
                    # the scheduled daily briefing — this gate gets its own row above the
                    # per-event toggles below since it controls whether THIS zone's scheduled
                    # trigger sends at all, not which content type it sends.
                    vol.Optional(
                        CONF_BRIEFING_NOTIFICATIONS_ENABLED,
                        default=current.get(
                            CONF_BRIEFING_NOTIFICATIONS_ENABLED,
                            zone_registry.default_briefing_notifications_enabled(self.hass, self.config_entry.entry_id),
                        ),
                    ): selector.BooleanSelector(),
                    # Push notification toggles
                    vol.Optional(
                        CONF_PUSH_BRIEFING,
                        default=current.get(CONF_PUSH_BRIEFING, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_DOOR_WINDOW_PAUSE,
                        default=current.get(CONF_PUSH_DOOR_WINDOW_PAUSE, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_OCCUPANCY_HOME,
                        default=current.get(CONF_PUSH_OCCUPANCY_HOME, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_MANUAL_GRACE_NOTIFY,
                        default=current.get(CONF_MANUAL_GRACE_NOTIFY, False),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_AUTOMATION_GRACE_NOTIFY,
                        default=current.get(CONF_AUTOMATION_GRACE_NOTIFY, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_ENTITY_HEALTH,
                        default=current.get(CONF_PUSH_ENTITY_HEALTH, True),
                    ): selector.BooleanSelector(),
                    # Issue #1881: switches for the notices that had none (default on).
                    vol.Optional(
                        CONF_PUSH_GRACE_EXPIRED,
                        default=current.get(CONF_PUSH_GRACE_EXPIRED, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_GRACE_REPAUSE,
                        default=current.get(CONF_PUSH_GRACE_REPAUSE, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_FIREPLACE,
                        default=current.get(CONF_PUSH_FIREPLACE, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_FIREPLACE_HEAT,
                        default=current.get(CONF_PUSH_FIREPLACE_HEAT, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_HVAC_OUTPUT_STALL,
                        default=current.get(CONF_PUSH_HVAC_OUTPUT_STALL, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_OVERRIDE_SELF_RESOLVED,
                        default=current.get(CONF_PUSH_OVERRIDE_SELF_RESOLVED, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_PUSH_INDOOR_BLIND_FAN,
                        default=current.get(CONF_PUSH_INDOOR_BLIND_FAN, True),
                    ): selector.BooleanSelector(),
                    # Email notification toggles
                    vol.Optional(
                        CONF_EMAIL_BRIEFING,
                        default=current.get(CONF_EMAIL_BRIEFING, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_DOOR_WINDOW_PAUSE,
                        default=current.get(CONF_EMAIL_DOOR_WINDOW_PAUSE, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_GRACE_EXPIRED,
                        default=current.get(CONF_EMAIL_GRACE_EXPIRED, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_GRACE_REPAUSE,
                        default=current.get(CONF_EMAIL_GRACE_REPAUSE, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_OCCUPANCY_HOME,
                        default=current.get(CONF_EMAIL_OCCUPANCY_HOME, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_ENTITY_HEALTH,
                        default=current.get(CONF_EMAIL_ENTITY_HEALTH, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_FIREPLACE,
                        default=current.get(CONF_EMAIL_FIREPLACE, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_FIREPLACE_HEAT,
                        default=current.get(CONF_EMAIL_FIREPLACE_HEAT, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_OVERRIDE_SELF_RESOLVED,
                        default=current.get(CONF_EMAIL_OVERRIDE_SELF_RESOLVED, True),
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_EMAIL_INDOOR_BLIND_FAN,
                        default=current.get(CONF_EMAIL_INDOOR_BLIND_FAN, True),
                    ): selector.BooleanSelector(),
                }
            ),
        )

    # ---- Advanced ----

    async def async_step_advanced(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """Learning and behavior settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            engine_error = prediction_engines.validate(
                user_input.get(CONF_PRIMARY_ENGINE, DEFAULT_PRIMARY_ENGINE),
                user_input.get(CONF_SHADOW_ENGINE, DEFAULT_SHADOW_ENGINE),
                self.config_entry.data,
            )
            if engine_error:
                errors[CONF_SHADOW_ENGINE] = engine_error
            if not errors:
                await self._commit_section(
                    delta_fields_to_fahrenheit(
                        user_input, self.config_entry.data, self.config_entry.data.get(CONF_TEMP_UNIT, FAHRENHEIT)
                    ),
                    clearable_keys=_ENERGY_KEYS,
                )
                return await self.async_step_init()

        current = self.config_entry.data
        unit = current.get(CONF_TEMP_UNIT, FAHRENHEIT)
        unit_label = "°C" if unit == CELSIUS else "°F"

        def _delta_selector(key: str) -> tuple[float, selector.NumberSelector]:
            default, lo, hi, step = delta_field_display(key, current.get(key), unit == CELSIUS)
            return default, selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=lo,
                    max=hi,
                    step=step,
                    unit_of_measurement=unit_label,
                    mode=selector.NumberSelectorMode.BOX,
                )
            )

        return self.async_show_form(
            step_id="advanced",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_PRIMARY_ENGINE,
                        # the engine in effect: a stored choice this zone cannot use (emitter after heating_system went
                        # back to forced air) shows as the default, and the stored value stays until this form is saved
                        default=prediction_engines.primary_id(current),
                    ): selector.SelectSelector(_engine_select(False, current)),
                    vol.Required(
                        CONF_SHADOW_ENGINE,
                        default=prediction_engines.shadow_id(current),
                    ): selector.SelectSelector(_engine_select(True, current)),
                    vol.Required(
                        "learning_enabled",
                        default=current.get("learning_enabled", True),
                    ): selector.BooleanSelector(),
                    vol.Required(
                        "weather_bias_enabled",
                        default=current.get("weather_bias_enabled", True),
                    ): selector.BooleanSelector(),
                    vol.Required(
                        "default_tou_lead_minutes",
                        default=current.get("default_tou_lead_minutes", 45),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=30,
                            max=240,
                            step=5,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        "aggressive_savings",
                        default=current.get("aggressive_savings", False),
                    ): selector.BooleanSelector(),
                    # Issue #1694 (#1507 H3): humid overcool, opt-in (trigger, depth and cap are internal constants).
                    vol.Required(
                        CONF_HUMID_OVERCOOL_ENABLED,
                        default=current.get(CONF_HUMID_OVERCOOL_ENABLED, DEFAULT_HUMID_OVERCOOL_ENABLED),
                    ): selector.BooleanSelector(),
                    # Issue #1956: Radiant overshoot control (alpha), off by default; acts only on radiators/underfloor.
                    vol.Required(
                        CONF_EMITTER_OVERSHOOT_CONTROL,
                        default=current.get(CONF_EMITTER_OVERSHOOT_CONTROL, DEFAULT_EMITTER_OVERSHOOT_CONTROL),
                    ): selector.BooleanSelector(),
                    vol.Required(
                        "comfort_mode_switch_min_interval_s",
                        default=current.get("comfort_mode_switch_min_interval_s", 600),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=60,
                            max=1800,
                            step=30,
                            unit_of_measurement="seconds",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        "comfort_deadband_hot_f",
                        default=_delta_selector("comfort_deadband_hot_f")[0],
                    ): _delta_selector("comfort_deadband_hot_f")[1],
                    vol.Required(
                        "comfort_deadband_warm_f",
                        default=_delta_selector("comfort_deadband_warm_f")[0],
                    ): _delta_selector("comfort_deadband_warm_f")[1],
                    vol.Required(
                        "comfort_deadband_mild_f",
                        default=_delta_selector("comfort_deadband_mild_f")[0],
                    ): _delta_selector("comfort_deadband_mild_f")[1],
                    vol.Required(
                        "comfort_deadband_cool_f",
                        default=_delta_selector("comfort_deadband_cool_f")[0],
                    ): _delta_selector("comfort_deadband_cool_f")[1],
                    vol.Required(
                        "comfort_deadband_cold_f",
                        default=_delta_selector("comfort_deadband_cold_f")[0],
                    ): _delta_selector("comfort_deadband_cold_f")[1],
                    vol.Required(
                        "comfort_family_recency_window_min",
                        default=current.get("comfort_family_recency_window_min", 120.0),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=15.0,
                            max=360.0,
                            step=15.0,
                            unit_of_measurement="minutes",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    # #1230 R5c (DP-10): optional energy inputs for the daily cost estimate. No
                    # default (suggested_value only) so a blank field really clears the stored value.
                    vol.Optional(
                        CONF_ENERGY_RATE, description={"suggested_value": current.get(CONF_ENERGY_RATE)}
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0.0001,
                            max=10.0,
                            step="any",
                            unit_of_measurement="per kWh",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_HEAT_POWER_KW, description={"suggested_value": current.get(CONF_HEAT_POWER_KW)}
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0.1,
                            max=50.0,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_COOL_POWER_KW, description={"suggested_value": current.get(CONF_COOL_POWER_KW)}
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0.1,
                            max=50.0,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    # ---- Classification Thresholds ----

    async def async_step_classification_thresholds(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Day-type classification threshold temperatures."""
        errors: dict[str, str] = {}

        current = self.config_entry.data
        unit = current.get(CONF_TEMP_UNIT, FAHRENHEIT)
        is_celsius = unit == CELSIUS

        if user_input is not None:
            # Validate ordering: cool < mild < warm < hot
            t_cool = user_input.get(CONF_THRESHOLD_COOL, DEFAULT_THRESHOLD_COOL)
            t_mild = user_input.get(CONF_THRESHOLD_MILD, DEFAULT_THRESHOLD_MILD)
            t_warm = user_input.get(CONF_THRESHOLD_WARM, DEFAULT_THRESHOLD_WARM)
            t_hot = user_input.get(CONF_THRESHOLD_HOT, DEFAULT_THRESHOLD_HOT)
            if not (t_cool < t_mild < t_warm < t_hot):
                errors[CONF_THRESHOLD_COOL] = "thresholds_must_be_ascending"
            if not errors:
                converted = {}
                for key in (CONF_THRESHOLD_HOT, CONF_THRESHOLD_WARM, CONF_THRESHOLD_MILD, CONF_THRESHOLD_COOL):
                    if key in user_input:
                        converted[key] = to_fahrenheit(user_input[key], unit)
                await self._commit_section(converted)
                return await self.async_step_init()

        unit_label = "°C" if is_celsius else "°F"
        ranges = threshold_slider_ranges(is_celsius)

        def _thr(key: str, default_f: float) -> float:
            return _display_default(current.get(key, default_f), is_celsius, ranges[key][0], ranges[key][1])

        hot_disp = _thr(CONF_THRESHOLD_HOT, DEFAULT_THRESHOLD_HOT)
        warm_disp = _thr(CONF_THRESHOLD_WARM, DEFAULT_THRESHOLD_WARM)
        mild_disp = _thr(CONF_THRESHOLD_MILD, DEFAULT_THRESHOLD_MILD)
        cool_disp = _thr(CONF_THRESHOLD_COOL, DEFAULT_THRESHOLD_COOL)

        return self.async_show_form(
            step_id="classification_thresholds",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_THRESHOLD_HOT, default=hot_disp): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=ranges[CONF_THRESHOLD_HOT][0],
                            max=ranges[CONF_THRESHOLD_HOT][1],
                            step=ranges[CONF_THRESHOLD_HOT][2],
                            unit_of_measurement=unit_label,
                            mode=selector.NumberSelectorMode.SLIDER,
                        )
                    ),
                    vol.Required(CONF_THRESHOLD_WARM, default=warm_disp): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=ranges[CONF_THRESHOLD_WARM][0],
                            max=ranges[CONF_THRESHOLD_WARM][1],
                            step=ranges[CONF_THRESHOLD_WARM][2],
                            unit_of_measurement=unit_label,
                            mode=selector.NumberSelectorMode.SLIDER,
                        )
                    ),
                    vol.Required(CONF_THRESHOLD_MILD, default=mild_disp): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=ranges[CONF_THRESHOLD_MILD][0],
                            max=ranges[CONF_THRESHOLD_MILD][1],
                            step=ranges[CONF_THRESHOLD_MILD][2],
                            unit_of_measurement=unit_label,
                            mode=selector.NumberSelectorMode.SLIDER,
                        )
                    ),
                    vol.Required(CONF_THRESHOLD_COOL, default=cool_disp): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=ranges[CONF_THRESHOLD_COOL][0],
                            max=ranges[CONF_THRESHOLD_COOL][1],
                            step=ranges[CONF_THRESHOLD_COOL][2],
                            unit_of_measurement=unit_label,
                            mode=selector.NumberSelectorMode.SLIDER,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    # ---- AI Settings ----

    async def async_step_ai_settings(self, user_input: dict[str, Any] | None = None) -> config_entries.ConfigFlowResult:
        """AI settings: which Home Assistant AI Task entity writes the reports, and the request limits (Issue #1336).

        The values are install-wide: saving here also copies them to every other zone's entry
        (``ai_settings_sync``). After saving, the AI Task provider's limits are checked and a warning step is
        shown when they are known to be too small. The check never blocks saving.
        """
        current = self.config_entry.data

        if user_input is not None:
            # A cleared AI Task picker is dropped by voluptuous; store "" (HA's preferred entity).
            merged = {**user_input, CONF_AI_TASK_ENTITY: user_input.get(CONF_AI_TASK_ENTITY) or DEFAULT_AI_TASK_ENTITY}
            # Apply int() conversion for number fields
            for key in (
                CONF_AI_AUTO_REQUESTS_PER_DAY,
                CONF_AI_MANUAL_REQUESTS_PER_DAY,
                CONF_AI_INVESTIGATOR_RPD,
                CONF_AI_ENDPOINT_MAX_TOKENS,
            ):
                if key in merged:
                    merged[key] = int(merged[key])
            merged[CONF_AI_BACKEND] = (
                AI_BACKEND_OPENAI_COMPATIBLE
                if merged.get(CONF_AI_BACKEND) == AI_BACKEND_OPENAI_COMPATIBLE
                else AI_PROVIDER_HA_AI_TASK
            )
            for key in (CONF_AI_ENDPOINT_URL, CONF_AI_ENDPOINT_MODEL, CONF_AI_ENDPOINT_API_KEY):
                if isinstance(merged.get(key), str):
                    merged[key] = merged[key].strip()
            errors: dict[str, str] = {}
            if merged[CONF_AI_BACKEND] == AI_BACKEND_OPENAI_COMPATIBLE and merged.get(CONF_AI_ENABLED, True):
                from .claude_api import async_validate_openai_endpoint  # noqa: PLC0415

                ok, error_key = await async_validate_openai_endpoint(
                    self.hass,
                    base_url=str(merged.get(CONF_AI_ENDPOINT_URL) or ""),
                    model=str(merged.get(CONF_AI_ENDPOINT_MODEL) or ""),
                    api_key=str(merged.get(CONF_AI_ENDPOINT_API_KEY) or ""),
                )
                if not ok:
                    errors[CONF_AI_ENDPOINT_URL] = error_key or "ai_endpoint_unreachable"
            if errors:
                return self._ai_settings_form(current, errors, merged)
            await self._commit_section(merged)
            saved = dict(self.config_entry.data)
            # Issue #1336: AI settings are install-wide; every other zone gets the same values.
            ai_settings_sync.async_copy_to_other_entries(
                self.hass, self.config_entry.entry_id, ai_settings_sync.extract_ai_values(saved)
            )
            failed = await self._async_failed_ai_limits(saved)
            if failed:
                self._ai_limits_text = await self._async_ai_limits_text(failed)
                return await self.async_step_ai_limits_warning()
            return await self.async_step_init()

        return self._ai_settings_form(current)

    def _ai_settings_form(
        self,
        current: Mapping[str, Any],
        errors: dict[str, str] | None = None,
        override: Mapping[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """The AI settings form. ``override`` (a just-submitted, rejected set) wins over stored values."""
        values: Mapping[str, Any] = override if override is not None else current
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_AI_ENABLED,
                    default=values.get(CONF_AI_ENABLED, DEFAULT_AI_ENABLED),
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_AI_BACKEND,
                    default=values.get(CONF_AI_BACKEND, DEFAULT_AI_BACKEND),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[AI_PROVIDER_HA_AI_TASK, AI_BACKEND_OPENAI_COMPATIBLE],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key="ai_backend",
                    )
                ),
                # Empty = Home Assistant's preferred AI Task entity (Settings > System > AI).
                # Same filter as HA's own ai_task/services.yaml.
                vol.Optional(
                    CONF_AI_TASK_ENTITY,
                    description={"suggested_value": values.get(CONF_AI_TASK_ENTITY) or None},
                ): _ai_task_entity_selector(),
                # Direct endpoint settings (used only when the backend is openai_compatible).
                vol.Optional(
                    CONF_AI_ENDPOINT_URL,
                    description={"suggested_value": values.get(CONF_AI_ENDPOINT_URL) or None},
                ): selector.TextSelector(),
                vol.Optional(
                    CONF_AI_ENDPOINT_MODEL,
                    description={"suggested_value": values.get(CONF_AI_ENDPOINT_MODEL) or None},
                ): selector.TextSelector(),
                vol.Optional(
                    CONF_AI_ENDPOINT_API_KEY,
                    description={"suggested_value": values.get(CONF_AI_ENDPOINT_API_KEY) or None},
                ): selector.TextSelector(),
                vol.Optional(
                    CONF_AI_ENDPOINT_MAX_TOKENS,
                    default=values.get(CONF_AI_ENDPOINT_MAX_TOKENS, DEFAULT_AI_ENDPOINT_MAX_TOKENS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=65536, step=1, mode=selector.NumberSelectorMode.BOX)
                ),
                vol.Optional(
                    CONF_AI_AUTO_REQUESTS_PER_DAY,
                    default=values.get(CONF_AI_AUTO_REQUESTS_PER_DAY, DEFAULT_AI_AUTO_REQUESTS_PER_DAY),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=50, step=1, mode=selector.NumberSelectorMode.BOX)
                ),
                vol.Optional(
                    CONF_AI_MANUAL_REQUESTS_PER_DAY,
                    default=values.get(CONF_AI_MANUAL_REQUESTS_PER_DAY, DEFAULT_AI_MANUAL_REQUESTS_PER_DAY),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=100, step=1, mode=selector.NumberSelectorMode.BOX)
                ),
                vol.Optional(
                    CONF_AI_INVESTIGATOR_ENABLED,
                    default=values.get(CONF_AI_INVESTIGATOR_ENABLED, DEFAULT_AI_INVESTIGATOR_ENABLED),
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_AI_INVESTIGATOR_RPD,
                    default=values.get(CONF_AI_INVESTIGATOR_RPD, DEFAULT_AI_INVESTIGATOR_RPD),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=1, max=20, mode=selector.NumberSelectorMode.BOX)
                ),
            }
        )

        return self.async_show_form(step_id="ai_settings", data_schema=schema, errors=errors or {})

    async def _async_failed_ai_limits(self, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        """The provider limit checks that failed for these saved values (Issue #1336). Never raises.

        Uses the shared limit reader (``ai_limits.async_read_limits``). Nothing is checked when AI is
        off, when the reader is unavailable, or when the provider's limits cannot be read.
        """
        if not ai_settings_sync.is_ai_configured(data):
            return []
        if data.get(CONF_AI_BACKEND) == AI_BACKEND_OPENAI_COMPATIBLE:
            return []  # the direct endpoint has no AI Task provider limits to read
        try:
            from . import ai_limits  # noqa: PLC0415
        except ImportError:
            _LOGGER.debug("AI limit reader not available; skipping the limit check")
            return []
        try:
            result = await ai_limits.async_read_limits(self.hass, dict(data))
        except Exception:  # noqa: BLE001 - a limit check must never block saving
            _LOGGER.debug("AI limit check failed", exc_info=True)
            return []
        if not isinstance(result, Mapping) or result.get("ok", True):
            return []
        integration = result.get("integration")
        return [
            {**check, "integration": integration}
            for check in result.get("checks") or []
            if isinstance(check, Mapping) and not check.get("ok", True)
        ]

    async def _async_ai_limits_text(self, failed: list[dict[str, Any]]) -> str:
        """One translated line per failed limit check, as a Markdown list."""
        texts = await _async_texts(self.hass)
        lines = []
        for check in failed:
            line = _text(
                texts,
                f"ai_limit_{check.get('kind', 'output')}",
                integration=str(check.get("integration") or ""),
                setting=str(check.get("setting", "")),
                value=str(check.get("value", "")),
                required=str(check.get("required", "")),
            )
            lines.append(f"- {line}")
        return "\n".join(lines)

    async def async_step_ai_limits_warning(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Issue #1336: the AI settings are saved, but the provider's limits look too small. Warn only."""
        if user_input is not None:
            return await self.async_step_init()
        return self.async_show_form(
            step_id="ai_limits_warning",
            data_schema=vol.Schema({}),
            description_placeholders={"checks": self._ai_limits_text},
        )

    # ---- GitHub Integration ----

    async def async_step_github_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """GitHub Integration — token and repository for issue submission."""
        errors: dict[str, str] = {}
        current = self.config_entry.data

        if user_input is not None:
            new_token = user_input.get(CONF_GITHUB_TOKEN, "").strip()
            repo = user_input.get(CONF_GITHUB_REPO, "").strip()

            if repo and not github_repo_valid(repo):
                errors[CONF_GITHUB_REPO] = "github_repo_invalid"

            if not errors:
                merged: dict[str, Any] = {}
                # Preserve existing token if field left blank
                if new_token:
                    merged[CONF_GITHUB_TOKEN] = new_token
                elif current.get(CONF_GITHUB_TOKEN):
                    merged[CONF_GITHUB_TOKEN] = current[CONF_GITHUB_TOKEN]
                else:
                    merged.pop(CONF_GITHUB_TOKEN, None)
                merged[CONF_GITHUB_REPO] = repo
                await self._commit_section(merged)
                if new_token:
                    # Issue #1643: a new token saved here answers a pending "re-authentication required" card.
                    reauth.async_dismiss_reauth(self.hass, [self.config_entry])
                return await self.async_step_init()

        existing_token = current.get(CONF_GITHUB_TOKEN, "")
        token_status = _text(
            await _async_texts(self.hass),
            "token_status_configured" if existing_token else "token_status_not_configured",
        )

        schema = vol.Schema(
            {
                vol.Optional(CONF_GITHUB_TOKEN, default=""): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_GITHUB_REPO,
                    default=current.get(CONF_GITHUB_REPO, ""),
                ): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)),
            }
        )

        return self.async_show_form(
            step_id="github_settings",
            data_schema=schema,
            errors=errors,
            description_placeholders={"token_status": token_status},
        )
