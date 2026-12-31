"""Generic entity-availability health sweep (Issue #805).

Climate Advisor depends on ~11 user-configured Home Assistant entities
(thermostat, weather source, temperature sensors, door/window sensors, fan
entities, occupancy toggles, notify service). Before this module existed,
every read site for every one of these entities degraded silently when the
entity was removed or went unavailable — no log above DEBUG, no user-facing
signal, in most cases. Issue #805 was filed because a removed thermostat
entity left the automation running on stale/empty data for hours with no
indication anything was wrong.

**Unlike ``invariant_watchdog.py``, this is deliberately a declarative
registry + one generic sweep function, not a flat list of bespoke check
functions.** ``invariant_watchdog.py``'s own docstring is explicit that its
flat-list shape is right for physically distinct *safety invariants*, each
requiring individual human sign-off. Entity health is structurally
different: all ~11 checks are the *same* operation ("does this configured
entity currently resolve?") applied to different config keys. Writing 11
near-identical hand-rolled functions would be exactly the kind of
copy-pasted-per-entity duplication this module exists to avoid.

This module detects only — it never changes automation/control-logic
behavior (e.g. it does not change what ``openings.is_open()`` does when a
door sensor is missing). It returns a plain list of issues; the coordinator
decides what to do with them (log, notify, surface on the status card).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import i18n
from .comfort_periods import period_entities
from .const import (
    CONF_AWAKE_SCHEDULE_ENTITY,
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    CONF_FAN_REMOTE_ENTITY,
    CONF_FAN_STATE_ENTITY,
    CONF_GUEST_TOGGLE,
    CONF_HEATING_OUTPUT_ENTITY,
    CONF_HOME_TOGGLE,
    CONF_OUTDOOR_AIR_BLOCK_ENTITY,
    CONF_VACATION_TOGGLE,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_LEVEL_ENTITY,
    CONF_VENTILATION_OUTDOOR_AIR_ENTITY,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_WHOLE_HOUSE,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    UNAVAILABLE_STATES,
)
from .tou_hours import SENSOR_DOMAIN, read_periods

_UNAVAILABLE_STATES = UNAVAILABLE_STATES  # back-compat alias; rule lives in const.py

# The one list-valued config key. Swept separately from the scalar registry
# below since each list member gets its own independent health check.
DOOR_WINDOW_SENSORS_CONFIG_KEY = "door_window_sensors"
DOOR_WINDOW_SENSOR_NAME = i18n.Msg("notify.entity.door_window_sensor")  # the translatable "friendly name"
DOOR_WINDOW_SENSOR_CRITICALITY = "degraded"
THERMOSTAT_CONFIG_KEY = "climate_entity"
# The notify service name usually carries a person's name (``notify.mobile_app_<person>``), so it is never put on an
# issue: the issue's ``entity_id`` is this placeholder, which reaches /status, events, AI context and diagnostics.
NOTIFY_SERVICE_PLACEHOLDER = "notify"  # the domain only: language-neutral, like every other entity id shown
# Issue #1565: each TOU schedule's optional enable entity -- the other list-valued source (one slot per entity).
TOU_CONDITION_CONFIG_KEY = "schedules.condition_entity"
TOU_CONDITION_NAME = i18n.Msg("notify.entity.tou_schedule_condition")  # the translatable "friendly name"
TOU_CONDITION_CRITICALITY = "optional"
# Issue #891: each entity a TOU schedule takes its high-cost hours from.
TOU_HOURS_CONFIG_KEY = "schedules.hours_entity"
TOU_HOURS_NAME = i18n.Msg("notify.entity.tou_schedule_hours")
TOU_HOURS_CRITICALITY = "degraded"
# Issue #2004: each comfort period's schedule or on/off entity.
COMFORT_PERIOD_CONFIG_KEY = "comfort_periods.entity"
COMFORT_PERIOD_NAME = i18n.Msg("notify.entity.comfort_period")
COMFORT_PERIOD_CRITICALITY = "degraded"
# The list-valued keys: every member gets its own transition/debounce slot (Issue #1181).
_LIST_CONFIG_KEYS = frozenset(
    {DOOR_WINDOW_SENSORS_CONFIG_KEY, TOU_CONDITION_CONFIG_KEY, TOU_HOURS_CONFIG_KEY, COMFORT_PERIOD_CONFIG_KEY}
)


@dataclass(frozen=True)
class EntityHealthIssue:
    """A single configured entity that is currently missing or unavailable."""

    config_key: str
    entity_id: str
    friendly_name: str
    criticality: str  # "critical" | "degraded" | "optional"
    status: str  # "missing" (state is None) | "unavailable" (state exists but unavailable/unknown)
    # What Climate Advisor is doing about it, in the occupant's terms (Issue #1181). Filled in by the
    # coordinator (``entity_health_consequence``); empty keeps the generic "may not control your HVAC" text.
    detail: str = ""
    # Issue #1341: ``friendly_name`` and ``detail`` stay the English record text; these are the translatable forms.
    friendly_name_msg: i18n.Msg | None = None
    detail_msg: i18n.Msg | None = None

    @property
    def state_key(self) -> str:
        """Key of this issue's transition/debounce slot: one per entity, not one per config key.

        ``door_window_sensors`` is a list, so every sensor needs its own slot -- otherwise a second sensor that
        fails during the first one's outage is never announced (Issue #1181).
        """
        if self.config_key in _LIST_CONFIG_KEYS:
            return f"{self.config_key}:{self.entity_id}"
        return self.config_key


def entity_health_consequence_msg(
    issue: EntityHealthIssue, *, door_last_reading: str | None = None, whf_running: bool = False
) -> i18n.Msg | None:
    """The one place that words what Climate Advisor does while an entity is unreadable (Issue #1181).

    Door/window sensors (owner rule 3, decision D1): a sensor that last read open keeps heating and cooling
    paused; one that last read closed (or never reported) counts as closed. Thermostat (rule 2, decision D5):
    while the whole-house fan runs, "fan and heating/cooling never together" cannot be checked. Anything else
    returns None and keeps the generic text. This module still never changes what automation does.
    """
    if issue.config_key == DOOR_WINDOW_SENSORS_CONFIG_KEY:
        if door_last_reading == "open":
            return i18n.Msg("notify.entity_consequence_door_open")
        if door_last_reading == "closed":
            return i18n.Msg("notify.entity_consequence_door_closed")
        return i18n.Msg("notify.entity_consequence_door_unknown")
    if issue.config_key == TOU_CONDITION_CONFIG_KEY:
        # Issue #1565: a schedule's enable entity that cannot be read fails open.
        return i18n.Msg("notify.entity_consequence_tou_condition")
    if issue.config_key == TOU_HOURS_CONFIG_KEY:
        return i18n.Msg("notify.entity_consequence_tou_hours")  # Issue #891: the typed hours apply
    if issue.config_key == COMFORT_PERIOD_CONFIG_KEY:
        return i18n.Msg("notify.entity_consequence_comfort_period")  # Issue #2004: the normal temperatures apply
    if issue.config_key == CONF_OUTDOOR_AIR_BLOCK_ENTITY:
        # Issue #1867 (owner decision): an unreadable "Outdoor air not suitable" entity never blocks.
        return i18n.Msg("notify.entity_consequence_outdoor_air")
    if issue.config_key == CONF_AWAKE_SCHEDULE_ENTITY:
        # Issue #2008: the fixed times take over once the schedule stayed unreadable (UNREADABLE_GRACE_MINUTES).
        return i18n.Msg("notify.entity_consequence_awake_schedule")
    if issue.config_key == THERMOSTAT_CONFIG_KEY and whf_running:
        return i18n.Msg("notify.entity_consequence_thermostat_whf")
    return None


def entity_health_consequence(
    issue: EntityHealthIssue, *, door_last_reading: str | None = None, whf_running: bool = False
) -> str:
    """English text of ``entity_health_consequence_msg`` ("" when there is none) -- for records and logs."""
    msg = entity_health_consequence_msg(issue, door_last_reading=door_last_reading, whf_running=whf_running)
    return i18n.render_en(msg) if msg is not None else ""


def _always_relevant(_config: dict) -> bool:
    return True


def _fan_entities_relevant(config: dict) -> bool:
    """fan_entity/fan_state_entity only matter when fan_mode actually uses a whole-house fan.

    Mirrors invariant_watchdog.py's own fan_mode scoping for check_ac_whf_mutex —
    FAN_MODE_HVAC coexists with the compressor by design and has no separate WHF
    entity to monitor; FAN_MODE_DISABLED means fan control isn't configured at all.
    """
    return config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH)


def _outdoor_temp_entity_relevant(config: dict) -> bool:
    """outdoor_temp_entity only matters when outdoor_temp_source is a dedicated sensor."""
    return config.get("outdoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)


def _indoor_temp_entity_relevant(config: dict) -> bool:
    """indoor_temp_entity only matters when indoor_temp_source is a dedicated sensor."""
    return config.get("indoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)


def _issue(config_key: str, entity_id: str, name: i18n.Msg, criticality: str, status: str) -> EntityHealthIssue:
    """An issue whose English ``friendly_name`` and translatable ``friendly_name_msg`` come from one ``Msg``."""
    return EntityHealthIssue(
        config_key=config_key,
        entity_id=entity_id,
        friendly_name=i18n.render_en(name),
        criticality=criticality,
        status=status,
        friendly_name_msg=name,
    )


def _check_scalar_entity(hass: Any, config: dict, config_key: str, meta: dict) -> EntityHealthIssue | None:
    """Default checker: config_key's value is an HA entity_id, resolved via hass.states.get()."""
    if not meta["relevant"](config):
        return None
    entity_id = config.get(config_key)
    if not entity_id:
        # Blank/unset is optional-by-design (e.g. fan_remote_entity intentionally
        # disabled) — never flagged. This is how "optional" is enforced
        # structurally rather than special-cased per key.
        return None
    state = hass.states.get(entity_id)
    if state is None:
        status = "missing"
    elif state.state in _UNAVAILABLE_STATES:
        status = "unavailable"
    else:
        return None
    return _issue(config_key, entity_id, meta["friendly_name"], meta["criticality"], status)


def _check_notify_service(hass: Any, config: dict, config_key: str, meta: dict) -> EntityHealthIssue | None:
    """notify_service is a service name (e.g. "notify.mobile_app_x"), not a state entity —
    resolved via hass.services.has_service(), not hass.states.get().

    The returned issue never carries the service name (``NOTIFY_SERVICE_PLACEHOLDER`` instead): it can contain a
    person's name and issues are published (claude.md "Data Exposure").
    """
    service_value = config.get(config_key)
    if not service_value:
        return None
    service_name = service_value.split(".")[-1] if "." in service_value else service_value
    if hass.services.has_service("notify", service_name):
        return None
    return _issue(config_key, NOTIFY_SERVICE_PLACEHOLDER, meta["friendly_name"], meta["criticality"], "missing")


# Declarative registry — the single source of truth for what gets swept, how
# urgent it is, and whether it applies given the rest of the current config.
# Adding a new monitored entity means adding one row here, not a new function.
ENTITY_HEALTH_REGISTRY: dict[str, dict[str, Any]] = {
    "climate_entity": {
        "friendly_name": i18n.Msg("notify.entity.climate_entity"),
        "criticality": "critical",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    "weather_entity": {
        "friendly_name": i18n.Msg("notify.entity.weather_entity"),
        "criticality": "critical",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    "notify_service": {
        "friendly_name": i18n.Msg("notify.entity.notify_service"),
        "criticality": "critical",
        "relevant": _always_relevant,
        "checker": _check_notify_service,
    },
    "outdoor_temp_entity": {
        "friendly_name": i18n.Msg("notify.entity.outdoor_temp_entity"),
        "criticality": "degraded",
        "relevant": _outdoor_temp_entity_relevant,
        "checker": _check_scalar_entity,
    },
    "indoor_temp_entity": {
        "friendly_name": i18n.Msg("notify.entity.indoor_temp_entity"),
        "criticality": "degraded",
        "relevant": _indoor_temp_entity_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_FAN_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.fan_entity"),
        "criticality": "degraded",
        "relevant": _fan_entities_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_FAN_STATE_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.fan_state_entity"),
        "criticality": "degraded",
        "relevant": _fan_entities_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_FAN_REMOTE_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.fan_remote_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_HOME_TOGGLE: {
        "friendly_name": i18n.Msg("notify.entity.home_toggle_entity"),
        "criticality": "degraded",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_VACATION_TOGGLE: {
        "friendly_name": i18n.Msg("notify.entity.vacation_toggle_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_GUEST_TOGGLE: {
        "friendly_name": i18n.Msg("notify.entity.guest_toggle_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    # Issue #1867: unset is never flagged; missing or unavailable reads as "outdoor air suitable" (fails open).
    CONF_OUTDOOR_AIR_BLOCK_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.outdoor_air_block_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    # Issue #2008: unset is never flagged; unreadable means the normal wake-up time and bedtime apply.
    CONF_AWAKE_SCHEDULE_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.awake_schedule_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    # Issue #1914: the mechanical ventilator's entities. Unset is never flagged; unreadable reads as "not running" (the
    # learning and the forecast then treat those hours as a closed house).
    CONF_VENTILATION_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.ventilation_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_VENTILATION_OUTDOOR_AIR_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.ventilation_outdoor_air_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    CONF_VENTILATION_LEVEL_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.ventilation_level_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
    # Issue #1987: unreadable leaves the heating time out of the learning, so it is worth a notice
    CONF_HEATING_OUTPUT_ENTITY: {
        "friendly_name": i18n.Msg("notify.entity.heating_output_entity"),
        "criticality": "optional",
        "relevant": _always_relevant,
        "checker": _check_scalar_entity,
    },
}


def run_entity_health_sweep(hass: Any, config: dict) -> list[EntityHealthIssue]:
    """Check every configured entity in ENTITY_HEALTH_REGISTRY plus door_window_sensors.

    Cheap, synchronous, pure dict/state lookups only — safe to call every
    coordinator update cycle. Callers are responsible for isolating this from
    the rest of the update cycle (a bug here must not be able to abort a
    cycle whose only job was to detect a *different* problem).
    """
    issues: list[EntityHealthIssue] = []

    for config_key, meta in ENTITY_HEALTH_REGISTRY.items():
        checker: Callable[[Any, dict, str, dict], EntityHealthIssue | None] = meta["checker"]
        issue = checker(hass, config, config_key, meta)
        if issue is not None:
            issues.append(issue)

    issues.extend(
        _sweep_entity_list(
            hass,
            config.get(DOOR_WINDOW_SENSORS_CONFIG_KEY) or [],
            DOOR_WINDOW_SENSORS_CONFIG_KEY,
            DOOR_WINDOW_SENSOR_NAME,
            DOOR_WINDOW_SENSOR_CRITICALITY,
        )
    )
    # Issue #1565: every schedule's enable entity (each one once, even when several schedules share it)
    conditions = [s.get("condition_entity") for s in config.get("schedules") or [] if isinstance(s, dict)]
    issues.extend(
        _sweep_entity_list(
            hass,
            list(dict.fromkeys(e for e in conditions if isinstance(e, str) and e)),
            TOU_CONDITION_CONFIG_KEY,
            TOU_CONDITION_NAME,
            TOU_CONDITION_CRITICALITY,
        )
    )
    issues.extend(_sweep_tou_hours(hass, config))
    issues.extend(
        _sweep_entity_list(
            hass,
            period_entities(config),
            COMFORT_PERIOD_CONFIG_KEY,
            COMFORT_PERIOD_NAME,
            COMFORT_PERIOD_CRITICALITY,
        )
    )

    return issues


def _sweep_tou_hours(hass: Any, config: dict) -> list[EntityHealthIssue]:
    """Issue #891: the entities that give the high-cost hours. A sensor is judged by its list, not its state: one with
    no readable ``periods`` is as good as unavailable, and a readable list is enough whatever the state says."""
    entities = [s.get("hours_entity") for s in config.get("schedules") or [] if isinstance(s, dict)]
    listed = list(dict.fromkeys(e for e in entities if isinstance(e, str) and e))
    sensors = [e for e in listed if e.startswith(f"{SENSOR_DOMAIN}.")]
    what = (TOU_HOURS_CONFIG_KEY, TOU_HOURS_NAME, TOU_HOURS_CRITICALITY)
    out = _sweep_entity_list(hass, [e for e in listed if e not in sensors], *what)
    for entity_id in sensors:
        if read_periods(hass, entity_id) is None:
            status = "missing" if hass.states.get(entity_id) is None else "unavailable"
            out.append(_issue(TOU_HOURS_CONFIG_KEY, entity_id, TOU_HOURS_NAME, TOU_HOURS_CRITICALITY, status))
    return out


def _sweep_entity_list(
    hass: Any, entity_ids: list[str], config_key: str, name: i18n.Msg, criticality: str
) -> list[EntityHealthIssue]:
    """One issue per listed entity that is missing or unavailable (the list-valued sources, Issues #1181/#1565)."""
    out: list[EntityHealthIssue] = []
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None:
            status = "missing"
        elif state.state in _UNAVAILABLE_STATES:
            status = "unavailable"
        else:
            continue
        out.append(_issue(config_key, entity_id, name, criticality, status))
    return out
