"""Tools for Home Assistant's AI assistant (Issue #1864).

Home Assistant loads this platform through its ``llm`` integration (``async_get_tools``) on versions that have one;
on older versions nothing imports it, so nothing changes. Three read-only tools, owner decisions 2026-12-09:

* ``climate_advisor__check_setup`` and ``climate_advisor__explain_setting``: the admin "Home Assistant" AI option
  only (API id ``homeassistant``).
* ``climate_advisor__describe_zone``: that option and "Device control" (``assist``); on ``assist`` it covers only
  zones whose thermostat is exposed to the assistant.

None of them changes anything. Changes go through the setup and options screens and Repairs, which the user saves.
What they send passes through ``assistant_helper``'s redaction (never the GitHub token, a key, a secret or a password,
an exact location or a log file). Their text is English: AI input (claude.md "Translations").
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, override

from homeassistant.components.homeassistant import async_should_expose
from homeassistant.components.llm import LLMTools
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from homeassistant.helpers.llm import LLMContext, Tool, ToolAnnotations, ToolInput, ToolResult

from . import (
    api,
    config_flow,
    entity_health,
    forecast_source,
    i18n,
    linked_zones_live,
    log_capture,
    room_balance,
    room_targets,
    zone_registry,
)
from . import assistant_helper as ah
from . import emitter_limiter as el
from .arrival_window_live import ArrivalWindowLive
from .blower_learning import WOULD_HELP_KEY
from .comfort_periods import active_period, stored_periods
from .const import (
    ATTR_FORECAST_HIGH_TOMORROW,
    ATTR_FORECAST_LOW_TOMORROW,
    ATTR_LEARNING_SUGGESTIONS,
    CONF_BACKUP_TAKEOVER,
    CONF_EMITTER_OVERSHOOT_CONTROL,
    CONF_FAN_MODE,
    CONF_FIREPLACE_ROOM_SENSOR,
    CONF_HEATING_SYSTEM,
    CONF_LINKED_COOLING_ORDER,
    CONF_LINKED_HEATING_ORDER,
    CONF_LINKED_HOUSE_HEATING,
    CONF_LINKED_MAIN_ZONE,
    CONF_LINKED_TURNS_WHEN_HOME,
    CONF_SECOND_CLIMATE_ENTITY,
    DEFAULT_EMITTER_OVERSHOOT_CONTROL,
    DEFAULT_HEATING_SYSTEM,
    DOMAIN,
    EMITTER_HEATING_SYSTEMS,
    FAN_MODE_BOTH,
    FAN_MODE_WHOLE_HOUSE,
    HEATING_SYSTEM_ROOM_HEATER,
    VALVE_HEATING_SYSTEMS,
)
from .current_hold import linked_sentence_msg
from .fan_mode_resolver import resolve_fan_mode_command
from .guide_examples import ENTRY_ID, GUIDE_EXAMPLES, ROOM_DEMAND
from .heating_demand import REASON_HEATING_OFF as HEATING_DEMAND_OFF
from .heating_demand_live import heating_demand_now
from .indoor_temp import forced_air_thermostats
from .learning_exclusion import (
    REASON_FIREPLACE,
    REASON_LEARNING_OFF,
    REASON_PAUSED,
    REASON_RECAL,
    REASON_SECOND_SOURCE,
)
from .linked_group import normalize_house, normalize_order
from .linked_zones import follows_high_cost, follows_occupancy, main_zone_id
from .room_steering_live import STEERING_REASONS
from .room_tracker import KIND_DEMAND, room_unique_id
from .rooms import BEDROOM_SENSOR_STEER_ID, fire_room, stored_rooms
from .runtime_today import KEY_COOLING, KEY_FAN, KEY_HEATING
from .safety_hold import AWAY_STRATEGY_SETBACK, away_strategy
from .schedule_times import CONF_WAKE_TIME, DEFAULT_SCHEDULE_TIMES, normalize_schedule_time, schedule_time
from .scheduler import DURING_OFF, schedule_from_dict, schedule_limit_warnings
from .setpoint_combinations import (
    AWAY_STRATEGY_FIELDS,
    SAFETY_FIELDS,
    SETPOINT_FIELDS,
    away_full_off_warnings,
    safety_limits,
)
from .source_router import normalize_backup_takeover, second_source_of
from .temperature import FAHRENHEIT, UNIT_SYMBOL, display_delta, display_temp
from .ventilation import ventilation_configured, ventilation_fractions

if TYPE_CHECKING:
    import probatio as vol
else:
    import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

# Home Assistant's AI option ids (compared as text: older versions lack the admin option's constant).
API_ASSIST = "assist"
API_HOME_ASSISTANT = "homeassistant"

READ_ONLY = ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)
_ZONE_PARAM = vol.Optional(
    "zone", description="The Climate Advisor zone's name or entry id. Leave it out for every zone."
)

PROMPT_ASSIST = (
    "When asked what a Climate Advisor zone's heating or cooling is doing, or why, or what its plan for today is, "
    "call climate_advisor__describe_zone."
)
PROMPT_ADMIN = (
    PROMPT_ASSIST + " When asked whether Climate Advisor is set up right, why it is not working, or what is not "
    "configured yet, call climate_advisor__check_setup. When asked what Climate Advisor does, call "
    "climate_advisor__explain_setting without a setting. When asked what a Climate Advisor setting does or how to set "
    "it, or how to set up a Climate Advisor feature (for example a fireplace, rooms or a whole-house fan), call "
    "climate_advisor__explain_setting. These tools change nothing: to change a setting, send the user to the place "
    "the result names, or to the Repairs notice."
)


def _error(text: str) -> ToolResult:
    return ToolResult(data={"error": text}, error=True)


def _zones(hass: HomeAssistant) -> list[ConfigEntry]:
    return list(hass.config_entries.async_entries(DOMAIN))


def _pick_zones(hass: HomeAssistant, zone: str | None) -> list[ConfigEntry] | None:
    """The zones a call is about: all of them, or the one named (by title or entry id); None when none matches."""
    entries = _zones(hass)
    if not zone:
        return entries
    wanted = zone.strip().casefold()
    found = [e for e in entries if e.entry_id.casefold() == wanted or (e.title or "").casefold() == wanted]
    return found or None


def _unknown_zone(hass: HomeAssistant, zone: str, entries: list[ConfigEntry] | None = None) -> ToolResult:
    """``entries``: the zones this assistant may name (default: all of them)."""
    names = ", ".join(e.title for e in (_zones(hass) if entries is None else entries)) or "none"
    return _error(f"No Climate Advisor zone is called {zone!r}. Zones: {names}.")


def _is_exposed(hass: HomeAssistant, llm_context: LLMContext, entity_id: str | None) -> bool:
    """Whether the zone's thermostat is exposed to the assistant handling this request."""
    if not entity_id or not llm_context.assistant:
        return False
    return bool(async_should_expose(hass, llm_context.assistant, entity_id))


async def _texts(hass: HomeAssistant, language: str | None, *categories: str) -> dict[str, str]:
    """Climate Advisor's Home Assistant translations for ``categories`` (English underneath)."""
    lang = language if language and language != "*" else hass.config.language
    out: dict[str, str] = {}
    for category in categories:
        out.update(await translation.async_get_translations(hass, lang, category, {DOMAIN}))
    return out


def _fill(template: str | None, placeholders: Mapping[str, Any] | None) -> str | None:
    if template is None:
        return None
    try:
        return template.format(**dict(placeholders or {}))
    except KeyError, IndexError, ValueError:
        return template


def _scrubbed(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """The last step of every answer: no secret setting's value anywhere in it."""
    secrets: set[str] = set()
    for entry in _zones(hass):
        secrets |= ah.secret_strings(entry.data)
        secrets |= ah.secret_strings(entry.options)
    out: dict[str, Any] = ah.scrub(data, secrets)
    return out


# --------------------------------------------------------------------------------------------------------------------
# check_setup
# --------------------------------------------------------------------------------------------------------------------


def _issue_zone(issue: ir.IssueEntry, entry_ids: set[str]) -> str | None:
    """The zone (entry id) a repair notice belongs to, or None for a notice about the whole install."""
    data_entry = (issue.data or {}).get("entry_id") if isinstance(issue.data, Mapping) else None
    if isinstance(data_entry, str) and data_entry in entry_ids:
        return data_entry
    for entry_id in entry_ids:
        if issue.issue_id.endswith(f"_{entry_id}"):
            return entry_id
    return None


def _repair_problem(issue: ir.IssueEntry, texts: Mapping[str, str]) -> dict[str, Any]:
    prefix = f"{ah.DOMAIN_PREFIX}issues.{issue.translation_key}"
    placeholders = issue.translation_placeholders or {}
    title = _fill(texts.get(f"{prefix}.title"), placeholders) or str(issue.translation_key)
    text = _fill(
        texts.get(f"{prefix}.description") or texts.get(f"{prefix}.fix_flow.step.init.description"), placeholders
    )
    todo = text or title
    if issue.is_fixable:
        todo += " Open Settings > Repairs and select this notice to fix it."
    extra: dict[str, Any] = {"notice": str(issue.translation_key), "can_fix_in_repairs": bool(issue.is_fixable)}
    if issue.dismissed_version is not None:
        extra["ignored"] = True
    return ah.problem("repair_notice", title, todo, **extra)


def _setting_problems(hass: HomeAssistant, entry: ConfigEntry, texts: Mapping[str, str]) -> list[dict[str, Any]]:
    """The setup forms' own warnings, re-run on the saved settings, and the entity, forecast and sharing checks."""
    config = dict(entry.data)
    out: list[dict[str, Any]] = []
    for issue in entity_health.run_entity_health_sweep(hass, config):
        status = issue.status
        if issue.config_key == entity_health.TOU_HOURS_CONFIG_KEY and status == "unavailable":
            # Issue #2097: the sweep judges this sensor by its list, so one that works may be reported too
            source = hass.states.get(issue.entity_id)
            if issue.entity_id.startswith("sensor.") and source is not None and source.state != "unavailable":
                status = ah.UNREADABLE_LIST
        out.append(ah.entity_problem(issue.config_key, issue.entity_id, issue.friendly_name, issue.criticality, status))
    findings: dict[str, str] = {}
    weather = config.get("weather_entity")
    state = hass.states.get(weather) if isinstance(weather, str) and weather else None
    if state is not None and not forecast_source.offers_any_forecast(state.attributes):
        findings["weather_entity"] = "weather_no_forecast_warning"
    climate = config.get("climate_entity")
    climate_id = climate if isinstance(climate, str) else None
    # Issue #1985: and the "When away" choices, for the blank-safe-temperature warning while a thermostat is set to Off
    values_f = {
        k: config[k] for k in (*SETPOINT_FIELDS, *SAFETY_FIELDS, *AWAY_STRATEGY_FIELDS) if config.get(k) is not None
    }
    findings.update(config_flow._setpoint_warnings(hass, climate_id, values_f))
    has_second = bool(config.get("second_climate_entity"))
    findings.update(
        {f: k for f, k in away_full_off_warnings(config).items() if has_second or f != "away_strategy_second"}
    )
    fan_errors, fan_warnings = config_flow._whf_setup_findings(hass, config, entry.entry_id, fan_feedback_asked=True)
    findings.update(fan_warnings)
    findings.update(fan_errors)
    if zone_registry.thermostat_owned_by_other_zone(hass, climate_id, entry.entry_id):
        findings["climate_entity"] = "thermostat_shared_zone"
    for field, key in findings.items():
        raw = texts.get(f"{ah.DOMAIN_PREFIX}options.error.{key}") or texts.get(f"{ah.DOMAIN_PREFIX}config.error.{key}")
        advice = ah.warning_advice(raw or key)
        out.append(ah.problem("setting", advice, advice, setting=field, check=key))
    out.extend(_room_offset_problems(config, texts))
    out.extend(_schedule_limit_problems(config, texts))
    out.extend(_period_problems(hass, config, texts))
    out.extend(_blower_problems(hass, entry))
    out.extend(_no_report_problems(entry))
    out.extend(ah.radiant_only_setting_problems(config))
    out.extend(ah.assistant_entity_problems(config, lambda entity_id: _state(hass, entity_id), texts))
    return out


def _state(hass: HomeAssistant, entity_id: str) -> str | None:
    """An entity's state, or None when Home Assistant has no such entity."""
    state = hass.states.get(entity_id)
    return None if state is None else state.state


def _blower_problems(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """Issue #1587 step 5: a zone that learns blower balancing whose forced-air thermostat cannot run its blower on its
    own and back (the learning, the balancing runs and the "blower would help balance" entity cannot work)."""
    config = entry.data
    thermostats = forced_air_thermostats(config)
    if not stored_rooms(config) or not thermostats or not room_targets.blower_settings(config).learning:
        return []
    thermostat = thermostats[0]
    state = hass.states.get(thermostat)
    if state is None or state.state in ("unavailable", "unknown"):
        return []  # the entity health sweep reports it
    coordinator = getattr(entry, "runtime_data", None) if entry.state is ConfigEntryState.LOADED else None
    engine = getattr(coordinator, "automation_engine", None)
    profile = engine._fan_profile_for(thermostat) if engine is not None else None
    modes = list(state.attributes.get("fan_modes") or [])
    if resolve_fan_mode_command(modes, "on", profile=profile) and resolve_fan_mode_command(
        modes, "off", profile=profile
    ):
        return []
    return [ah.blower_fan_modes_problem(thermostat)]


def _no_report_problems(entry: ConfigEntry) -> list[dict[str, Any]]:
    """The Status notice for a thermostat that has never reported when it heats or cools (Issue #1350), as a finding."""
    coordinator = getattr(entry, "runtime_data", None) if entry.state is ConfigEntryState.LOADED else None
    if not _read(getattr(coordinator, "thermostat", None), "no_report_notice"):
        return []
    return [ah.no_heating_report_problem(str(entry.data.get("climate_entity")))]


def _room_offset_problems(config: Mapping[str, Any], texts: Mapping[str, str]) -> list[dict[str, Any]]:
    """The Rooms form's large target offset warning (Issue #1587), re-run on each saved room."""
    unit = str(config.get("temp_unit", "fahrenheit"))
    key = "room_offset_large_warning"
    advice = ah.warning_advice(texts.get(f"{ah.DOMAIN_PREFIX}options.error.{key}") or key)
    return [
        ah.problem("setting", advice, advice, setting="room_target_offset", check=key, room=str(room.get("name", "")))
        for room in stored_rooms(config)
        if room_targets.offset_is_large(room_targets.room_target_offset_f(room), unit)
    ]


def _schedule_limit_problems(config: Mapping[str, Any], texts: Mapping[str, str]) -> list[dict[str, Any]]:
    """The TOU schedule form's pre-heat / pre-cool limit warnings (Issue #1984), re-run on each saved schedule."""
    out: list[dict[str, Any]] = []
    for raw in config.get("schedules") or []:
        schedule = schedule_from_dict(raw)
        if schedule is None:
            continue
        for field, key in schedule_limit_warnings(schedule, dict(config)).items():
            advice = ah.warning_advice(texts.get(f"{ah.DOMAIN_PREFIX}options.error.{key}") or key)
            out.append(ah.problem("setting", advice, advice, setting=field, check=key, schedule=schedule.name))
    return out


def _period_problems(hass: HomeAssistant, config: Mapping[str, Any], texts: Mapping[str, str]) -> list[dict[str, Any]]:
    """The comfort period form's temperature warnings (Issue #2004), re-run on each saved period."""
    out: list[dict[str, Any]] = []
    for period in stored_periods(config):
        values = {"comfort_heat": period.heat, "comfort_cool": period.cool}
        for field, key in config_flow._setpoint_warnings(hass, config.get("climate_entity"), values).items():
            advice = ah.warning_advice(texts.get(f"{ah.DOMAIN_PREFIX}options.error.{key}") or key)
            setting = f"period_{field.removeprefix('comfort_')}"
            out.append(ah.problem("setting", advice, advice, setting=setting, check=key, comfort_period=period.name))
    return out


def _check_zone(
    hass: HomeAssistant, entry: ConfigEntry, issues: list[ir.IssueEntry], texts: Mapping[str, str]
) -> dict[str, Any]:
    problems: list[dict[str, Any]] = []
    if entry.state is not ConfigEntryState.LOADED:
        problems.append(
            ah.problem(
                "zone",
                f"This zone is not running (state: {entry.state.value}).",
                "Check the thermostat and weather service exist, then reload Climate Advisor in Settings > Devices & "
                "services; the Home Assistant log says why it stopped.",
            )
        )
    problems.extend(_setting_problems(hass, entry, texts))
    problems.extend(_repair_problem(issue, texts) for issue in issues)
    return {
        "zone": entry.title,
        "entry_id": entry.entry_id,
        "ok": not problems,
        "problems": problems,
        "features_not_set_up": ah.features_not_set_up(entry.data),
    }


class CheckSetupTool(Tool):
    """Lists a zone's setup problems, each with what to do."""

    name = "climate_advisor__check_setup"
    title = "Check Climate Advisor setup"
    description = (
        "Check Climate Advisor's setup for each zone: missing or unavailable entities (including the fireplace signal, "
        "the second thermostat, the bedroom, humidity and room sensors), a weather service with no forecast, settings "
        "that contradict each other, a zone that is not running, and open Climate Advisor repair notices. Each problem "
        "says what to do. Also lists the optional features each zone does not use yet, with what each would add. "
        "Changes nothing."
    )
    annotations = READ_ONLY
    integration = DOMAIN
    parameters = vol.Schema({_ZONE_PARAM: str})

    @override
    async def async_call(self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext) -> ToolResult:
        args = self.parameters(tool_input.tool_args)
        zone = args.get("zone")
        entries = _pick_zones(hass, zone)
        if entries is None:
            return _unknown_zone(hass, str(zone))
        texts = await _texts(hass, "en", "config", "options", "issues")
        registry = ir.async_get(hass)
        all_ids = {e.entry_id for e in _zones(hass)}
        by_zone: dict[str | None, list[ir.IssueEntry]] = {}
        for issue in registry.issues.values():
            if issue.domain == DOMAIN and issue.active:
                by_zone.setdefault(_issue_zone(issue, all_ids), []).append(issue)
        zones = [_check_zone(hass, entry, by_zone.get(entry.entry_id, []), texts) for entry in entries]
        data: dict[str, Any] = {"zones": zones}
        if not zone:
            data["whole_install"] = [_repair_problem(issue, texts) for issue in by_zone.get(None, [])]
        _LOGGER.info("Assistant check_setup: zones=%d problems=%d", len(zones), sum(len(z["problems"]) for z in zones))
        return ToolResult(data=_scrubbed(hass, data))


# --------------------------------------------------------------------------------------------------------------------
# explain_setting
# --------------------------------------------------------------------------------------------------------------------


def _guide_entity_ids(hass: HomeAssistant, guide_id: str, entries: list[ConfigEntry]) -> dict[str, dict[str, str]]:
    """Each zone's entity ids for a guide's entities (``<platform>.<key>``, unique id ``<entry id>_<key>``), and the
    other values its example automations fill in: the zone's id and the first room's comfort demand sensor (Issue
    #2052). A per-room entity has its own unique id and is otherwise named, not listed."""
    registry = er.async_get(hass)
    out: dict[str, dict[str, str]] = {}
    for entry in entries:
        found: dict[str, str] = {}
        for entity in ah.FEATURE_GUIDES[guide_id].entities:
            platform, _, key = entity.partition(".")
            if entity_id := registry.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}"):
                found[entity] = entity_id
        if guide_id in GUIDE_EXAMPLES:
            found[ENTRY_ID] = entry.entry_id
            for room in stored_rooms(entry.data):
                unique_id = room_unique_id(entry.entry_id, str(room.get("id")), KIND_DEMAND)
                if entity_id := registry.async_get_entity_id("sensor", DOMAIN, unique_id):
                    found[ROOM_DEMAND] = entity_id
                    break
        out[entry.title] = found
    return out


class ExplainSettingTool(Tool):
    """Explains one Climate Advisor setting or how to set up a feature, or lists them."""

    name = "climate_advisor__explain_setting"
    title = "Explain a Climate Advisor setting"
    description = (
        "Explain a Climate Advisor setting in plain words: what it does, its default, its current value in each zone "
        "(per room or schedule for room and time-of-use settings), where to change it and a link to its documentation. "
        "For anything someone wants to set up or change, give the feature's name instead to get how: what it does, "
        "what it needs and the steps in order, each with its settings, plus a ready example automation when the home's "
        "own automations do part of the work (a ventilator, dampers, smart vents). Features include comfort periods "
        "(different temperatures through the day or week), awake schedule (wake-up and bedtime per day), temperatures "
        "(with the lowest and highest safe temperature), occupancy (away, vacation, off while nobody is home), time of "
        "use, two thermostats (and backup heat), heating demand, single room heater, rooms, room steering, blower "
        "balancing, schedule card, fireplace, whole-house fan, ventilator and bedroom sensor. The person's own "
        "question works too; when nothing matches, the closest features are listed. Part of a setting's name lists the "
        "settings that match. Without a setting, say what Climate Advisor does and list every setting and feature. "
        "Changes nothing."
    )
    annotations = READ_ONLY
    integration = DOMAIN
    parameters = vol.Schema(
        {
            vol.Optional(
                "setting",
                description="A setting's key or label, part of its name, or a feature such as fireplace. Leave out to "
                "list all.",
            ): str,
            _ZONE_PARAM: str,
        }
    )

    @override
    async def async_call(self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext) -> ToolResult:
        args = self.parameters(tool_input.tool_args)
        texts = await _texts(hass, llm_context.language, "config", "options", "entity", "services")
        query = args.get("setting")
        if not query:
            listed: list[Any] = list(ah.list_settings(texts))
            features: list[Any] = list(ah.list_guides())
            return ToolResult(data={"about": list(ah.ABOUT), "settings": listed, "features": features})
        found = ah.resolve_query(str(query), texts)
        if found.kind == "none":
            return ToolResult(data=ah.no_match_answer(str(query), found.closest))
        zone = args.get("zone")
        entries = _pick_zones(hass, zone)
        if entries is None:
            return _unknown_zone(hass, str(zone))
        if found.kind == "feature":
            guide_id, *others = found.items
            data = ah.guide_answer(
                guide_id,
                texts,
                [(entry.title, entry.data) for entry in entries],
                _guide_entity_ids(hass, guide_id, entries),
            )
            if others:
                data["other_matching_features"] = [{"feature": g, "title": ah.FEATURE_GUIDES[g].title} for g in others]
            return ToolResult(data=_scrubbed(hass, data))
        if found.kind == "matches":
            matches = {
                "matches": [ah.setting_brief(key, texts) for key in found.items],
                "note": "Several settings match; call again with one setting's key for its explanation.",
            }
            return ToolResult(data=_scrubbed(hass, matches))
        key = found.items[0]
        data = ah.explain_setting(key, texts)
        data["zones"] = [
            {"zone": entry.title, **ah.current_fields(key, _with_main_name(hass, entry), title=entry.title)}
            for entry in entries
        ]
        return ToolResult(data=_scrubbed(hass, data))


# --------------------------------------------------------------------------------------------------------------------
# describe_zone
# --------------------------------------------------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    """A published status value as plain English text (a CodedText is its English text)."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _describe(
    hass: HomeAssistant,
    entry: ConfigEntry,
    texts: Mapping[str, str] | None = None,
    hidden: Collection[str] = (),
) -> dict[str, Any]:
    """What the zone is doing and why, from what Climate Advisor already publishes. ``texts``: Climate Advisor's
    English entity translations (the Windows recommended reasons, the heat source names). ``hidden``: the entry ids of
    the zones this assistant may not hear about; nothing here names them."""
    config = entry.data
    climate = config.get("climate_entity")
    out: dict[str, Any] = {"zone": entry.title, "entry_id": entry.entry_id, "thermostat": climate}
    coordinator = getattr(entry, "runtime_data", None) if entry.state is ConfigEntryState.LOADED else None
    if coordinator is None:
        out["running"] = False
        out["note"] = "This zone is not running, so it is not controlling the thermostat."
        return out
    data: Mapping[str, Any] = getattr(coordinator, "data", None) or {}
    unit = str(config.get("temp_unit", "fahrenheit"))
    out["running"] = True
    out["unit"] = unit  # "fahrenheit" or "celsius": every temperature below is in it
    state = hass.states.get(climate) if isinstance(climate, str) else None
    if state is not None:
        out["thermostat_name"] = state.attributes.get("friendly_name", climate)
        out["thermostat_mode"] = state.state
        thermostat: dict[str, Any] = {
            k: state.attributes.get(k)
            for k in ("hvac_action", "temperature", "target_temp_low", "target_temp_high", "current_temperature")
            if state.attributes.get(k) is not None
        }
        if thermostat:
            thermostat["unit"] = hass.config.units.temperature_unit
            out["thermostat_reports"] = thermostat
    out["automation_enabled"] = bool(getattr(coordinator, "_automation_enabled", True))
    for key, field in (
        ("status", "automation_status"),
        ("next_automation_action", "next_automation_action"),
        ("next_automation_time", "next_automation_time"),
        ("advice_for_you", "next_human_action"),
        ("last_action_reason", "last_action_reason"),
        ("fan", "fan_status"),
        ("pre_cooling", "pre_cool_status"),
        ("lockout", "zone_lockout_status"),
    ):
        if (text := _text(data.get(field))) is not None:
            out[key] = text
    for key, field in (("day_type", "day_type"), ("trend", "trend_direction"), ("occupancy", "occupancy_mode")):
        if data.get(field) is not None:
            out[key] = str(data.get(field))
    for key, field in (
        ("indoor_temperature", "indoor_temp"),
        ("outdoor_temperature", "outdoor_temp"),
        ("aiming_for", "effective_target_temp"),
        ("forecast_high_today", "forecast_high"),
        ("forecast_low_today", "forecast_low"),
        ("forecast_high_tomorrow", ATTR_FORECAST_HIGH_TOMORROW),
        ("forecast_low_tomorrow", ATTR_FORECAST_LOW_TOMORROW),
    ):
        value = data.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = display_temp(float(value), unit)
    engine = getattr(coordinator, "automation_engine", None)
    holds: list[str] = []
    if engine is not None:
        if getattr(engine, "is_paused_by_door", False) is True:
            holds.append("Heating and cooling are paused because a door or window is open.")
        if getattr(engine, "_manual_override_active", False) is True:
            holds.append("Someone changed the thermostat by hand; Climate Advisor follows that change for now.")
        if getattr(engine, "_grace_active", False) is True:
            end = getattr(engine, "_grace_end_time", None)
            until = f" until {end.isoformat()}" if isinstance(end, datetime) else ""
            holds.append(f"Climate Advisor is holding off{until} after a recent change (a grace period).")
    hold_fn = getattr(getattr(coordinator, "target_band", None), "current_hold_payload", None)
    try:
        hold = hold_fn() if callable(hold_fn) else None
    except Exception:  # noqa: BLE001 - a description never fails on one field
        hold = None
    if (hold_text := _hold_text_en(hold)) is not None:
        holds.append(hold_text)
    if holds:
        out["holds"] = holds
    out.update(_plan_today(coordinator))
    blower = _blower_balancing(hass, entry, coordinator)
    if blower is not None:
        out["blower_balancing"] = blower
    out.update(_feature_states(hass, entry, coordinator, data, texts or {}, hidden))
    if data.get("entity_health_issues"):
        out["note"] = "Some configured entities are missing or unavailable; an admin can ask to check the setup."
    return _without_hidden_zones(hass, out, hidden) if hidden else out


_LINKED_SENTENCES = (  # each starts with the other zone's name
    "status.hold.linked_main_heats",
    "status.hold.linked_opposite",
    "status.hold.linked_first",
    "status.hold.linked_turn",
    "status.hold.linked_standing_in_main",
    "status.hold.linked_standing_in_room",
)


def _without_hidden_zones(hass: HomeAssistant, described: dict[str, Any], hidden: Collection[str]) -> dict[str, Any]:
    """``described`` with "Another zone" for a hidden zone's name in the linked zones sentences (Issue #1986), which
    Status, the holds and the plan quote. Only those sentences: a zone's name can be an everyday word."""
    stand_ins: dict[str, str] = {}
    for zone_id in hidden:
        name = zone_registry.resolve_zone_display_name(hass, zone_id)
        if not name:
            continue
        for key in _LINKED_SENTENCES:
            for family in ("heat", "cool"):
                # up to the temperature, which can have changed since the text was made
                said, plain = (
                    i18n.render_en(i18n.Msg(key, zone=zone, family=family, temp="\0")).split("\0")[0]
                    for zone in (name, "Another zone")
                )
                stand_ins[said] = plain
    out: dict[str, Any] = ah.scrub(described, stand_ins)
    return out


def _blower_balancing(hass: HomeAssistant, entry: ConfigEntry, coordinator: Any) -> dict[str, Any] | None:
    """Issue #1587 step 5: what the blower balancing does now (learning, a test, a balancing run, whether the blower
    would help); None for a zone without rooms or a forced-air thermostat."""
    view_fn = getattr(coordinator, "blower_balance_view", None)
    try:
        view = view_fn() if callable(view_fn) else None
    except Exception:  # noqa: BLE001 - a description never fails on one field
        view = None
    if not isinstance(view, dict):
        return None
    signal = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_{WOULD_HELP_KEY}")
    return ah.blower_balancing_summary(view, signal)


# Issue #1943: describe_zone's plan for today and each configured feature's live state. Every read is tolerant (a
# description never fails on one field) and each feature's field is left out when the zone does not use it.

HIGH_COST_PERIODS_MAX = 6  # Issue #2098: enough for two days of several periods, small in the answer
PLAN_TODAY_MAX_LINES = 12  # the briefing's operations list is short already; a cap keeps an odd day's answer small
_ENTITY_PREFIX = f"{ah.DOMAIN_PREFIX}entity."
_WINDOW_REASON_OF_BLOCK = {"humid_air": "humid_outside", "outdoor_air": "outdoor_air"}  # outdoor_air.blocks() codes
_WHO_STEERS = {
    room_balance.WHO_ROOMS: "rooms",
    room_balance.WHO_BEDROOM: "bedroom sensor",
    room_balance.WHO_REMOTE: "remote sensor",
    room_balance.WHO_MAIN: "main sensor",
    room_balance.WHO_AWAY: "nobody: away setback",
}
_NOT_LEARNING_BECAUSE = {
    REASON_PAUSED: "the Thermal learning switch is off, or was turned back on a short while ago",
    REASON_LEARNING_OFF: "learning is turned off in Settings",
    REASON_RECAL: "the thermostat is recalibrating",
    REASON_SECOND_SOURCE: "the second heat source is running",
    REASON_FIREPLACE: "the fireplace is burning, or its heat still lingers",
}


# Only heating and cooling runs are lost: without them the home's heat loss is still learned (Issue #1536).
_CANNOT_LEARN_SPEED = (
    "how fast the home heats or cools, because the thermostat never reports when it is heating or cooling. How fast "
    "the home loses heat can still be learned while the thermostat is off or reports that it is idle."
)


def _read(obj: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """``obj.name(*args, **kwargs)``, or None when it is missing or fails (a description never fails on one field)."""
    fn = getattr(obj, name, None)
    if not callable(fn):
        return None
    try:
        return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 - a description never fails on one field
        _LOGGER.debug("describe_zone: %s unavailable", name, exc_info=True)
        return None


def _hold_text_en(hold: Any) -> str | None:
    """The hold sentence in English (its message when the payload carries one: ``text`` is in Home Assistant's
    language), else ``text``; None without a hold."""
    if not isinstance(hold, dict):
        return None
    wire = hold.get("text_msg")
    if isinstance(wire, Mapping):
        try:
            text = i18n.render_en(i18n.Msg.from_wire(wire))
        except Exception:  # noqa: BLE001 - fall back to the payload's own text
            text = ""
        if text:
            return text
    plain = hold.get("text")
    return plain if isinstance(plain, str) and plain else None


def _plan_today(coordinator: Any) -> dict[str, Any]:
    """``plan_today`` (the briefing's operations list, in English, without bullets, capped) and ``briefing`` (today's
    short daily briefing, English); each left out when there is none yet."""
    out: dict[str, Any] = {}
    lines = _read(getattr(coordinator, "timeline", None), "operations_lines", lang=i18n.DEFAULT_LANGUAGE)
    if isinstance(lines, list):
        plan = [text for line in lines if (text := str(line).strip().lstrip("•").strip())]
        if plan:
            out["plan_today"] = plan[:PLAN_TODAY_MAX_LINES]
    briefing = _read(getattr(coordinator, "briefing", None), "short_en")
    if isinstance(briefing, str) and briefing.strip():
        out["briefing"] = briefing.strip()
    return out


def _entity_text(texts: Mapping[str, str], path: str, code: str) -> str:
    """An entity translation's English text (``entity.<path>.<code>``), or the code itself."""
    return texts.get(f"{_ENTITY_PREFIX}{path}.{code}") or code


def _feature_states(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: Any,
    data: Mapping[str, Any],
    texts: Mapping[str, str],
    hidden: Collection[str] = (),
) -> dict[str, Any]:
    """Each configured feature's live state (Issue #1943 step 4), from the coordinator's own status views."""
    config = entry.data
    out: dict[str, Any] = {}
    if (fireplace := _fireplace(coordinator, config)) is not None:
        out["fireplace"] = fireplace
    if (steering := _steering(coordinator, config)) is not None:
        out["steering"] = steering
    arrival = getattr(coordinator, "arrival", None)
    window = arrival.describe() if isinstance(arrival, ArrivalWindowLive) else None
    if window is not None:
        out["arrival_window"] = {k: v for k, v in window.items() if k != "target_f"}
    blocks = _read(getattr(coordinator, "outdoor_air", None), "blocks")
    if isinstance(blocks, list) and blocks:
        reason_path = "binary_sensor.windows_recommended.state_attributes.reason.state"
        out["outdoor_air_blocked_by"] = [
            _entity_text(texts, reason_path, _WINDOW_REASON_OF_BLOCK.get(str(b), str(b))) for b in blocks
        ]
    held = _read(getattr(coordinator, "fan", None), "nat_vent_held_by")
    if isinstance(held, str) and held:
        out["fan_held"] = i18n.render_en(i18n.Msg(f"dashboard.status.fan_held_{held}", name="The whole-house fan"))
    if (whf := _whf_recommended(coordinator, texts)) is not None:
        out["whole_house_fan_recommended"] = whf
    climate = config.get("climate_entity")
    second = second_source_of(config, climate if isinstance(climate, str) else "", CONF_SECOND_CLIMATE_ENTITY)
    if second is not None:
        use = _read(getattr(coordinator, "sources", None), "heat_source_setting")
        policy = normalize_backup_takeover(config.get(CONF_BACKUP_TAKEOVER))
        out["heat_source"] = {
            "use": _entity_text(texts, "select.heat_source.state", str(use)) if use else None,
            "second_thermostat": second,
            # Issue #1983: the Backup takeover choice as the form shows it
            "backup_takeover": texts.get(f"{ah.DOMAIN_PREFIX}selector.backup_takeover.options.{policy}") or policy,
        }
        # Issue #1983: the outage now, only while a thermostat is out (the budget keeps idle fields out)
        if (outage := _outage(coordinator, config)) is not None:
            out["heat_source"]["outage"] = outage
    if ventilation_configured(config):
        out["ventilator"] = _ventilator(hass, coordinator, config, texts)
    if (night := _night_temperatures(coordinator, config)) is not None:
        out["night_temperatures"] = night
    if config.get("sleep_indoor_temp_entity"):
        out["bedroom_sensor_in_charge"] = data.get("sleep_indoor_sensor_active") is True
    if config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) in EMITTER_HEATING_SYSTEMS:
        out["radiant_overshoot_control"] = _radiant_overshoot(coordinator, config)
    demand = heating_demand_now(coordinator)  # Issue #1987
    if demand.reason != HEATING_DEMAND_OFF:
        out["heating_demand"] = {
            "percent": demand.percent,
            "why": _entity_text(texts, "sensor.heating_demand.state_attributes.reason.state", demand.reason),
            "recent_error_points": demand.error_pts,
        }
    if (runs := _radiator_runs(coordinator)) is not None:
        out["radiator_runs"] = runs
    if (limited := _tou_bank_limited(coordinator)) is not None:
        out.update(limited)
    if (period := _tou_period(coordinator, config)) is not None:
        out["time_of_use_period"] = period
    if (ahead := _high_cost_hours(coordinator)) is not None:
        out["high_cost_hours"] = ahead
    # Issue #2004: only while one is in force
    if (comfort := active_period(getattr(coordinator, "config", None))) is not None:
        unit = str(config.get("temp_unit", "fahrenheit"))
        out["comfort_period"] = {
            "name": comfort.name,
            "heat": display_temp(comfort.heat, unit),
            "cool": display_temp(comfort.cool, unit),
        }
    if (linked := _linked(hass, entry, hidden)) is not None:
        out["linked_zones"] = linked
    if (early := getattr(coordinator, "early", None)) is not None and (start := early.running) is not None:
        out["starting_early"] = {
            "mode": start.mode,
            "target": display_temp(start.goal, str(config.get("temp_unit", "fahrenheit"))),
            "ready_by": start.target.ready_at.isoformat(timespec="minutes"),
            "home_learned_well_enough": not start.learning,
        }
    if (ran := _ran_today(coordinator, config)) is not None:
        out["ran_today"] = ran
    out["safety_limits"] = _safety_limits(config)
    if (away_off := _away_off(coordinator, config, texts, second)) is not None:
        out["away_off"] = away_off
    if (leaving := _delay_after_leaving(coordinator)) is not None:
        out["delay_after_leaving"] = leaving
    out["learning"] = _learning(coordinator, data)
    return out


def _delay_after_leaving(coordinator: Any) -> dict[str, Any] | None:
    """Issue #2119: everyone left and the house waits before it changes: when the wait ends (local time) and what starts
    then, in the words of the Next Automation card. None while no such change is coming."""
    coming = _read(getattr(coordinator, "away_off", None), "coming")
    if not isinstance(coming, tuple):
        return None
    ends, then = coming
    return {
        "ends": ends.isoformat(timespec="minutes"),
        "then": i18n.render_en(then),
        "until_then": "nothing is changed for Away yet",  # also right when the house comes from Vacation
    }


def _ran_today(coordinator: Any, config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Hours the heating, the cooling and the fan ran today: what the zone's three runtime sensors count (Issue #2066).
    Heating and cooling are unknown until the thermostat has reported a run, said in words so nobody reads it as 0."""
    runtime = getattr(coordinator, "runtime_today", None)
    if runtime is None:
        return None
    whole_house = config.get(CONF_FAN_MODE) in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH)
    names = {
        KEY_HEATING: "heating_hours",
        KEY_COOLING: "cooling_hours",
        KEY_FAN: "whole_house_fan_hours" if whole_house else "blower_without_heating_or_cooling_hours",
    }
    out: dict[str, Any] = {}
    for key, name in names.items():
        try:
            hours = runtime.hours(key)
        except Exception:  # noqa: BLE001 -- one view that fails leaves its field out (as _read)
            _LOGGER.debug("describe_zone: %s unavailable", key, exc_info=True)
            return None
        out[name] = "unknown: the thermostat has not reported a run yet" if hours is None else round(hours, 2)
    return out


def _night_temperatures(coordinator: Any, config: Mapping[str, Any]) -> dict[str, Any] | None:
    """``assistant_helper.night_temperatures`` for the band the thermostat commands use (``target_band.current_hold``)
    and whether Climate Advisor is setting it now; None before today's plan exists."""
    hold = _read(getattr(coordinator, "target_band", None), "current_hold")
    if hold is None:
        return None
    writes = _read(getattr(coordinator, "automation_engine", None), "tou_bank_gates_pass") is True
    enabled = bool(getattr(coordinator, "_automation_enabled", True))
    return ah.night_temperatures(
        hold.band, in_control=writes and enabled, unit=str(config.get("temp_unit", FAHRENHEIT))
    )


def _with_main_name(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """A zone's saved settings with its main zone's name instead of its id (Issue #1986)."""
    data = dict(entry.data)
    if main_zone_id(data) is not None:
        data[CONF_LINKED_MAIN_ZONE] = zone_registry.resolve_zone_display_name(hass, data[CONF_LINKED_MAIN_ZONE])
    return data


def _linked(hass: HomeAssistant, entry: ConfigEntry, hidden: Collection[str] = ()) -> dict[str, Any] | None:
    """The zones this one is linked with (Issue #1986): its rooms, or its main zone and what it uses from there. The
    names of ``hidden`` zones, and what this zone does for one of them right now, are left out."""
    out: dict[str, Any]
    if linked_zones_live.room_titles(hass, entry.entry_id):
        rooms = linked_zones_live.room_titles(hass, entry.entry_id, hidden)
        out = {"rooms": rooms} if rooms else {}
        out["house_heating"] = _linked_choice(entry.data, CONF_LINKED_HOUSE_HEATING)
    else:
        main = linked_zones_live.main_entry(hass, entry.data)
        if main is None:
            return None
        out = {
            "main_zone": main.title,
            "uses_main_zone_home_away": follows_occupancy(entry.data, main.data),
            "uses_main_zone_high_cost_hours": follows_high_cost(entry.data, main.data),
            "heating_order": _linked_choice(entry.data, CONF_LINKED_HEATING_ORDER),
            "cooling_order": _linked_choice(entry.data, CONF_LINKED_COOLING_ORDER),
            "tests_each_heater_while_home": entry.data.get(CONF_LINKED_TURNS_WHEN_HOME) is True,
        }
        if main.entry_id in hidden:
            del out["main_zone"]
    zone = zone_registry.get_coordinator(hass, entry.entry_id)
    note = _read(getattr(zone, "target_band", None), "linked_note")
    if note is not None and note[1].get("zone") not in _names(hass, hidden):
        out["right_now"] = i18n.render_en(linked_sentence_msg(note))
    return out


def _names(hass: HomeAssistant, zone_ids: Collection[str]) -> set[str]:
    return {name for z in zone_ids if (name := zone_registry.resolve_zone_display_name(hass, z))}


def _linked_choice(data: Mapping[str, Any], key: str) -> str:
    """A linked zones choice in the words of the settings page (English)."""
    normalize = normalize_house if key == CONF_LINKED_HOUSE_HEATING else normalize_order
    return i18n.render_en(i18n.Msg(f"settings.enum.{key}.{normalize(data.get(key))}"))


def _away_off(
    coordinator: Any, config: Mapping[str, Any], texts: Mapping[str, str], second: str | None
) -> dict[str, Any] | None:
    """Issue #1985: each thermostat's "When away" choice as the form shows it, whether it is in force now, the
    thermostats off now, the edges held at the safe temperatures (``heating`` / ``cooling`` / ``both`` / None) and
    the safe temperatures in the zone's unit. None when every choice is Away temperatures (the default)."""
    main = away_strategy(config, "away_strategy_main")
    extra = away_strategy(config, "away_strategy_second") if second is not None else None
    if main == AWAY_STRATEGY_SETBACK and extra in (None, AWAY_STRATEGY_SETBACK):
        return None

    def _word(code: str) -> str:
        return texts.get(f"{ah.DOMAIN_PREFIX}selector.away_strategy.options.{code}") or code

    engine = getattr(coordinator, "automation_engine", None)
    view = _read(engine, "away_off_view") if engine is not None else None
    view = view if isinstance(view, dict) else None
    unit = str(config.get("temp_unit", FAHRENHEIT))
    limits = safety_limits(config)
    out: dict[str, Any] = {
        "main": _word(main),
        "in_force": view is not None,
        "sources_off": list(view["sources_off"]) if view else [],
        "held": {"heat": "heating", "cool": "cooling", "both": "both"}.get(str(view.get("held"))) if view else None,
        "safety_minimum": display_temp(limits.low_f, unit),
        "safety_maximum": display_temp(limits.high_f, unit),
    }
    if extra is not None:
        out["extra"] = _word(extra)
    if view and view.get("full_off"):
        # completely off: never started; ``unprotected``: what nothing in the zone can do now. A side a thermostat
        # restarts for is protected, but only while Home Assistant runs: said apart, as the warning triangle does.
        roles = view["roles"]
        exposure = _read(getattr(coordinator, "away_off", None), "exposure")
        needs_ha = exposure[1] if exposure else []
        sides = {"heat": "freezing", "cool": "overheating"}
        out["never_started"] = [r for r, e in zip(roles, view["sources_off"], strict=False) if e in view["full_off"]]
        out["unprotected"] = [sides[f] for f in view["unprotected"] if f in sides and f not in needs_ha]
        if needs_ha:
            out["protected_only_while_home_assistant_and_wifi_work"] = [sides[f] for f in needs_ha]
    if view and view.get("restart"):
        # off, and started once the room passes a safe temperature (needs Home Assistant); why it runs now, if it does
        restarts = view["restart"]["sources"]
        mine = [r for r, e in zip(view["roles"], view["sources_off"], strict=False) if e in restarts]
        out["restarts_past_safe_temperature"] = mine
        out["restarted_because"] = {
            "low": "room below the lowest safe temperature",
            "high": "room above the highest safe temperature",
            "unread": "room temperature cannot be read",
        }.get(str(view["restart"]["why"]))
        for key, name in (("target_f", "restarted_target"), ("stop_f", "off_again_at")):
            if view["restart"].get(key) is not None:
                out[name] = display_temp(view["restart"][key], unit)
        if "never_started" in out:
            out["never_started"] = [r for r in out["never_started"] if r not in mine]
    return out


def _outage(coordinator: Any, config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Issue #1983: the backup takeover right now (``coordinator.sources.outage_view``) in the zone's unit: which
    thermostat stopped responding, the one held, the state (``confirming`` / ``held`` / ``taken_over``), when it takes
    over (Right away) and the room temperatures that would start it. ``switching_back``: it is responding again and gets
    its job back at ``switches_back_at``. None when nothing is out."""
    view = _read(getattr(coordinator, "sources", None), "outage_view")
    if not isinstance(view, dict):
        return None
    if view.get("state") == "switching_back":
        return {
            "responding_again": view.get("source"),
            "backup": view.get("other"),
            "state": "switching_back",
            "switches_back_at": view.get("switches_back_at"),
        }
    unit = str(config.get("temp_unit", FAHRENHEIT))

    def _temp(value: Any) -> Any:
        return display_temp(float(value), unit) if isinstance(value, int | float) else None

    return {
        "not_responding": view.get("source"),
        "backup": view.get("other"),
        "state": view.get("state"),
        "takes_over_at": view.get("takes_over_at"),
        "starts_below": _temp(view.get("low_f")),
        "starts_above": _temp(view.get("high_f")),
        "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
        "room_readable": view.get("room_readable"),
    }


def _tou_bank_limited(coordinator: Any) -> dict[str, Any] | None:
    """Issue #1984: while a time-of-use pre-heat (pre-cool) is held short of the comfort range by its schedule's
    "Pre-heat no higher than" ("Pre-cool no lower than"), the temperature it is limited to (the zone's unit)."""
    hold_fn = getattr(getattr(coordinator, "target_band", None), "current_hold_payload", None)
    try:
        hold = hold_fn() if callable(hold_fn) else None
    except Exception:  # noqa: BLE001 - a description never fails on one field
        return None
    if not isinstance(hold, dict) or hold.get("kind") != "tou_bank" or hold.get("limited") is not True:
        return None
    key = "preheat_limited_to" if hold.get("mode") == "heat" else "precool_limited_to"
    return {key: hold.get("target")}


def _safety_limits(config: Mapping[str, Any]) -> dict[str, Any]:
    """Issue #1983: the lowest / highest safe temperatures in force, in the zone's unit, and whether each was set (an
    unset side is the vacation temperature in force and bounds nothing; a set side bounds every band)."""
    unit = str(config.get("temp_unit", FAHRENHEIT))
    limits = safety_limits(config)
    return {
        "low": display_temp(limits.low_f, unit),
        "high": display_temp(limits.high_f, unit),
        "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
        "low_set": limits.low_set,
        "high_set": limits.high_set,
    }


def _tou_period(coordinator: Any, config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Issue #1984 (parts B and C): while a high-cost period whose schedule says Lower (or Off) changes the band, what
    it does (``during``), until when, and the heating (cooling) temperature it holds (the zone's unit; for Off the safe
    temperature heating or cooling is off to). When someone came home during it and the schedule says "Go to comfort",
    that the usual temperatures are back, and why. None otherwise."""
    try:
        came_home = coordinator.tou.relaxed_peak()
        if came_home is not None:  # "Go to comfort": back to the usual temperatures until the period ends
            return {
                "during": came_home.during,
                "until": came_home.end.isoformat() if came_home.end is not None else None,
                "usual_temperatures_because": "someone_came_home",
            }
        peak = coordinator.tou.peak_at()
        if not getattr(peak, "adjusts", False):
            return None
        mode = getattr(getattr(coordinator, "_current_classification", None), "hvac_mode", None)
        reader = coordinator.tou.off_edge if peak.during == DURING_OFF else coordinator.tou.lowered_edge
        edge = reader(mode) if mode in ("heat", "cool") else None
    except Exception:  # noqa: BLE001 - a description never fails on one field
        return None
    if edge is None:
        return None
    unit = config.get("temp_unit", FAHRENHEIT)
    end = getattr(peak, "end", None)
    return {
        "during": peak.during,
        "until": end.isoformat() if end is not None else None,
        ("heating_to" if mode == "heat" else "cooling_to"): display_temp(float(edge), unit),
    }


def _high_cost_hours(coordinator: Any) -> dict[str, Any] | None:
    """Issue #2098: when power is expensive next (the first ``HIGH_COST_PERIODS_MAX`` periods of the coming week) and
    whether those hours come from the chosen helper or sensor or are the typed ones. No schedule name, no price."""
    view = _read(getattr(coordinator, "tou", None), "high_cost_hours_ahead")
    if not isinstance(view, dict):
        return None
    periods = view["periods"]
    out: dict[str, Any] = {
        "coming": [
            {"start": s.isoformat(timespec="minutes"), "end": e.isoformat(timespec="minutes")}
            for s, e in periods[:HIGH_COST_PERIODS_MAX]
        ],
        "more_after_these": len(periods) > HIGH_COST_PERIODS_MAX,
    }
    if view["typed_backup"]:
        out["hours_from"] = "typed days and times, as the backup: the chosen helper or sensor can't be read"
    elif view["from_entity"]:
        out["hours_from"] = "the chosen helper or sensor"
    else:
        out["hours_from"] = "typed days and times"
    return out


def _radiant_overshoot(coordinator: Any, config: Mapping[str, Any]) -> dict[str, Any]:
    """Issue #1956: Radiant overshoot control (alpha) on a radiator / underfloor zone: on or off, and while it lets the
    heating coast, why (``overshoot`` / ``bedtime``), by how much (the zone's unit) and until when."""
    enabled = bool(config.get(CONF_EMITTER_OVERSHOOT_CONTROL, DEFAULT_EMITTER_OVERSHOOT_CONTROL))
    acting = el.coast_adjusted_attr(el.coast_view_of(coordinator))
    out: dict[str, Any] = {"enabled": enabled, "acting": None}
    if acting is not None:
        unit = str(config.get("temp_unit", FAHRENHEIT))
        lowered = acting.get("lowered_by_f")
        out["acting"] = {
            "reason": acting.get("reason"),
            "lowered_by": display_delta(float(lowered), unit) if isinstance(lowered, int | float) else None,
            "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
            "until": acting.get("until"),
        }
    return out


def _radiator_runs(coordinator: Any) -> dict[str, Any] | None:
    """Radiator / underfloor zones (Issue #1956): the heating runs watched after each stop and what was learned from
    them (``EmitterLive.runs_view``, the Debug tab's numbers); None on a forced-air zone."""
    view = _read(getattr(coordinator, "emitter", None), "runs_view")
    if not isinstance(view, dict):
        return None
    out: dict[str, Any] = {"runs_watched": view.get("runs", 0), "undisturbed_runs": view.get("clean_runs", 0)}
    if view.get("mean_overshoot") is not None:
        out["average_overshoot"] = f"{view['mean_overshoot']}{view.get('unit', '')}"
    if view.get("mean_time_to_peak_min") is not None:
        out["minutes_to_peak"] = view["mean_time_to_peak_min"]
    out["overshoot_correction"] = view.get("overshoot_k", 1.0)
    out["overshoot_correction_learned"] = view.get("overshoot_k_learned") is True
    out["bedtime_early_stop_fraction"] = view.get("early_stop_fraction")
    return out


def _whf_recommended(coordinator: Any, texts: Mapping[str, str]) -> dict[str, Any] | None:
    """The "Whole-house fan recommended" signal (``signals.whole_house_fan_recommendation``, Issue #1940): whether
    Climate Advisor would run the whole-house fan now, why (the entity's own reason text) and whether the fan runs.
    None for zones without the whole-house fan mode or when it cannot be read."""
    signal = _read(getattr(coordinator, "signals", None), "whole_house_fan_recommendation")
    on = getattr(signal, "on", None)
    if not isinstance(on, bool):
        return None
    reason = getattr(signal, "reason", None)
    return {
        "run_now": on,
        "why": _entity_text(texts, "binary_sensor.whole_house_fan_recommended.state_attributes.reason.state", reason)
        if isinstance(reason, str) and reason
        else None,
        "fan_running": getattr(signal, "fan_running", None) is True,
    }


def _fireplace(coordinator: Any, config: Mapping[str, Any]) -> dict[str, Any] | None:
    """The fireplace (``coordinator.fireplace.status``): burning, holding the heating, spreading its heat, the fire
    room; None without a fireplace."""
    status = _read(getattr(coordinator, "fireplace", None), "status")
    if not isinstance(status, dict):
        return None
    on = status.get("on") is True
    out: dict[str, Any] = {"burning": on, "holds_heating": status.get("hold") is True}
    if on:
        out["effect"] = i18n.render_en(
            i18n.Msg("dashboard.status.fireplace_on", whf="yes" if status.get("whf") else "no")
        )
    if status.get("hold") is True and status.get("held") is not None:
        out["heating_held_at"] = status["held"]
    if status.get("circulating") is True:
        out["blower_spreading_heat"] = True
    room = fire_room(stored_rooms(config), config.get(CONF_FIREPLACE_ROOM_SENSOR))
    if room is not None:
        out["fire_room"] = str(room.get("name", ""))
    if status.get("room") is not None:
        out["fire_room_temperature"] = status["room"]
    if status.get("room_sensor_on_stove") is True:  # Issue #2072
        out["room_sensor_on_stove"] = True
        out["heat_alerts_read"] = (
            "fireplace room's own sensor" if status.get("heat_alerts_read") == "room" else "main sensor"
        )
    if status.get("signal_unavailable") is True:
        out["signal_unavailable"] = True
    return out


def _steering(coordinator: Any, config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Who steers the thermostat now: the Rooms payload's ``steering_now`` (``room_balance.steering_now``, the same
    inputs, so the assistant, the Rooms card and the Status card agree), with room names and the reason in English;
    None when no room steers and no sensor steers now."""
    cards = api._steering_card_inputs(coordinator)  # noqa: SLF001 - the Rooms payload's own reader, shared
    wake = normalize_schedule_time(schedule_time(config, CONF_WAKE_TIME, DEFAULT_SCHEDULE_TIMES[CONF_WAKE_TIME]))
    try:
        inputs = api._steering_now_inputs(coordinator, cards, wake)  # noqa: SLF001 - shared with the Rooms payload
        now = room_balance.steering_now(inputs, str(config.get("temp_unit", "fahrenheit")))
    except Exception:  # noqa: BLE001 - a description never fails on one field
        _LOGGER.debug("describe_zone: steering unavailable", exc_info=True)
        return None
    who = str(now.get("who"))
    if cards is None and who not in (room_balance.WHO_ROOMS, room_balance.WHO_BEDROOM, room_balance.WHO_REMOTE):
        return None
    names = {str(r["id"]): str(r.get("name", "")) for r in stored_rooms(config)}
    names.setdefault(BEDROOM_SENSOR_STEER_ID, "bedroom sensor")
    out: dict[str, Any] = {"who_steers": _WHO_STEERS.get(who, who)}
    if now.get("room_ids"):
        out["rooms"] = [names.get(str(i), str(i)) for i in now["room_ids"]]
    for key, field in (
        ("push", "push"),
        ("thermostat_set_to", "setting"),
        ("reading", "reading"),
        ("held_to", "target"),
        ("until", "until"),
    ):
        if now.get(field) is not None:
            out[key] = now[field]
    reason = now.get("reason")
    if isinstance(reason, str) and reason in STEERING_REASONS:
        out["rooms_not_steering_because"] = i18n.render_en(i18n.Msg(f"dashboard.rooms.steer.reason.{reason}"))
    return out


def _ventilator(
    hass: HomeAssistant, coordinator: Any, config: Mapping[str, Any], texts: Mapping[str, str]
) -> dict[str, Any]:
    """The ventilator (ERV / HRV): running, in outdoor-air (bypass) mode, and whether outdoor-air ventilation is
    recommended now (``signals.ventilation_recommendation``, the sensor's answer) with why."""
    recovery, outdoor_air = ventilation_fractions(hass.states.get, config)
    out: dict[str, Any] = {"running": recovery > 0 or outdoor_air > 0, "outdoor_air_mode": outdoor_air > 0}
    rec = _read(getattr(coordinator, "signals", None), "ventilation_recommendation")
    if rec is not None and isinstance(getattr(rec, "on", None), bool):
        out["outdoor_air_recommended"] = rec.on
        path = "binary_sensor.ventilation_recommended.state_attributes.reason.state"
        out["why"] = _entity_text(texts, path, str(rec.reason))
        for key in ("next_start", "next_stop"):
            if isinstance(when := getattr(rec, key, None), datetime):
                out[key] = when.isoformat()
    return out


def _learning(coordinator: Any, data: Mapping[str, Any]) -> dict[str, Any]:
    """Learning: the Thermal learning switch, whether it learns now (and why not), what it can never learn from this
    thermostat, and the pending suggestions."""
    out: dict[str, Any] = {}
    status = _read(getattr(coordinator, "learning_pause", None), "status")
    if isinstance(status, dict):
        out["thermal_learning_switch"] = "on" if status.get("switch_on") else "off"
        reasons = [str(r) for r in status.get("reasons") or []]
        out["learning_now"] = not reasons
        if reasons:
            out["not_learning_because"] = [_NOT_LEARNING_BECAUSE.get(r, r) for r in reasons]
    if _read(getattr(coordinator, "thermostat", None), "no_report_notice"):
        out["cannot_learn"] = _CANNOT_LEARN_SPEED  # Issue #2104, as the setup check says
    suggestions = data.get(ATTR_LEARNING_SUGGESTIONS)
    out["pending_suggestions"] = len(suggestions) if isinstance(suggestions, list) else 0
    return out


# The Rooms card's words for its register advice (frontend ca_rooms_view.js ADVICE_KEYS / CAUTION_KEYS), literal so
# the catalog checker sees them used; the valve words for a radiator or underfloor zone's heating, as the card.
_ADVICE_KEYS = {
    room_balance.ADVICE_OPEN_MORE: "dashboard.rooms.advice.open_more",
    room_balance.ADVICE_CLOSE_A_BIT: "dashboard.rooms.advice.close_a_bit",
    room_balance.ADVICE_COOLER_NORMAL: "dashboard.rooms.advice.cooler_is_normal",
    room_balance.ADVICE_WARMER_NORMAL: "dashboard.rooms.advice.warmer_is_normal",
    room_balance.ADVICE_BALANCED: "dashboard.rooms.advice.balanced",
}
_VALVE_ADVICE_KEYS = {
    room_balance.ADVICE_OPEN_MORE: "dashboard.rooms.advice.open_more_valve",
    room_balance.ADVICE_CLOSE_A_BIT: "dashboard.rooms.advice.close_a_bit_valve",
}
_CAUTION_KEYS = {"overheat": "dashboard.rooms.caution.overheat", "overcool": "dashboard.rooms.caution.overcool"}


def _delta_text(value: float, unit: str) -> str:
    """A temperature difference as the Rooms card writes it: unsigned, one decimal, with the unit."""
    return f"{abs(round(value, 1)):.1f}{UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT])}"


def register_advice(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """describe_zone's ``register_advice``: the Rooms card's between-heating-runs suggestions in its own words, from the
    Rooms payload (``api.async_rooms_payload``, the same body as the card and ``climate_advisor.get_rooms``). Per room
    and season: ``advice`` (the card's words), ``why`` (the 7-day between-runs gap) and ``caution`` for a change, and
    ``change_first`` on the ranked suggestions, which come first; ``note`` is the card's advice note. None without
    rooms."""
    rooms = [r for r in payload.get("rooms") or [] if isinstance(r, Mapping)]
    if not rooms:
        return None
    unit = str(payload.get("unit", "fahrenheit"))
    valve = payload.get("heating_system") in VALVE_HEATING_SYSTEMS
    suggestions = [s for s in payload.get("suggestions") or [] if isinstance(s, Mapping)]
    rank = {(s.get("room_id"), s.get("season")): i for i, s in enumerate(suggestions)}
    out: list[tuple[int, dict[str, Any]]] = []  # (suggestion rank, item): the ranked suggestions first, in order
    for room in rooms:
        d7 = (room.get("between_runs") or {}).get("d7") or {}
        for season in room_balance.SEASONS:
            block = room.get(season)
            if not isinstance(block, Mapping):
                continue
            code = str(block.get("advice"))
            keys: Mapping[str, str] = _VALVE_ADVICE_KEYS if valve and season == room_balance.SEASON_HEATING else {}
            key = keys.get(code) or _ADVICE_KEYS.get(code)
            item: dict[str, Any] = {"room": str(room.get("name", "")), "season": season}
            item["advice"] = i18n.render_en(i18n.Msg(key if key else "dashboard.rooms.still_learning"))
            if code in room_balance.GAP_ADVICE:
                gap = d7.get("gap")
                if isinstance(gap, (int, float)) and round(gap, 1) != 0:
                    dir_ = "below" if gap < 0 else "above"
                    why = i18n.Msg(
                        "dashboard.rooms.reason.between", dir=dir_, season=season, gap=_delta_text(gap, unit)
                    )
                    item["why"] = i18n.render_en(why)
                caution = _CAUTION_KEYS.get(str(block.get("caution")))
                if caution is not None:
                    gap_now = _delta_text(float(block.get("offset") or 0.0), unit)
                    item["caution"] = i18n.render_en(i18n.Msg(caution, season=season, gap=gap_now))
                if (room.get("id"), season) in rank:
                    item["change_first"] = True
            out.append((rank.get((room.get("id"), season), len(rank)), item))
    out.sort(key=lambda ranked: ranked[0])
    notes = [i18n.Msg("dashboard.rooms.advice_note_valve" if valve else "dashboard.rooms.advice_note")]
    if payload.get("heating_system") == HEATING_SYSTEM_ROOM_HEATER:  # Issue #2009, the same choice as the card
        cooling = any(isinstance(r.get(room_balance.SEASON_COOLING), Mapping) for r in rooms)
        notes = [i18n.Msg("dashboard.rooms.advice_note_one_heater"), *(notes if cooling else [])]
    return {"rooms": [item for _rank, item in out], "note": " ".join(i18n.render_en(n) for n in notes)}


async def _register_advice(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any] | None:
    """The zone's register advice (``register_advice``) from its Rooms payload; None without rooms or when the payload
    cannot be read (a description never fails on one field)."""
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None or not stored_rooms(entry.data):
        return None
    try:
        with log_capture.zone_scope(getattr(coordinator, "zone_label", None)):
            payload = await api.async_rooms_payload(hass, coordinator)
    except Exception:  # noqa: BLE001 - a description never fails on one field
        _LOGGER.debug("describe_zone: rooms payload unavailable", exc_info=True)
        return None
    return register_advice(payload)


class DescribeZoneTool(Tool):
    """Says what a zone is doing now and why."""

    name = "climate_advisor__describe_zone"
    title = "Describe a Climate Advisor zone"
    description = (
        "Describe what a Climate Advisor zone is doing now and why: its status, heating or cooling mode, the "
        "temperature it is aiming for, the indoor and outdoor temperature, the day type, occupancy, any pause, "
        "hold or manual override with its reason, whether it runs the furnace blower to even out the rooms, today's "
        "plan and short briefing, tomorrow's forecast, the live state of each feature the zone uses (comfort "
        "period, night temperatures, high-cost hours now and coming, "
        "off while away, safe temperatures, fireplace, room steering, "
        "outdoor air blocks, heat source and backup, heating demand, ventilator, bedroom sensor, learning), how many "
        "hours the heating, the cooling and the fan ran today and, for a zone with rooms, the Rooms card's "
        "register (or valve) advice per room. Changes nothing."
    )
    annotations = READ_ONLY
    integration = DOMAIN
    parameters = vol.Schema({_ZONE_PARAM: str})

    def __init__(self, api_id: str) -> None:
        """``api_id`` decides which zones the tool covers (on ``assist``: only zones with an exposed thermostat)."""
        self.api_id = api_id

    def _visible(self, hass: HomeAssistant, llm_context: LLMContext, entry: ConfigEntry) -> bool:
        if self.api_id != API_ASSIST:
            return True
        climate = entry.data.get("climate_entity")
        return _is_exposed(hass, llm_context, climate if isinstance(climate, str) else None)

    @override
    async def async_call(self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext) -> ToolResult:
        args = self.parameters(tool_input.tool_args)
        zone = args.get("zone")
        picked = _pick_zones(hass, zone)
        may_name = [e for e in _zones(hass) if self._visible(hass, llm_context, e)]
        hidden = {e.entry_id for e in _zones(hass)} - {e.entry_id for e in may_name}
        visible = [e for e in (picked or []) if e.entry_id not in hidden]
        if zone and not visible:
            return (
                _unknown_zone(hass, str(zone), may_name)
                if picked is None
                else _error(f"Zone {zone!r} is not available.")
            )
        texts = await _texts(hass, i18n.DEFAULT_LANGUAGE, "entity", "selector")
        zones: list[dict[str, Any]] = []
        for entry in visible:
            described = _describe(hass, entry, texts, hidden)
            if described["running"] and (advice := await _register_advice(hass, entry)) is not None:
                described["register_advice"] = advice
            zones.append(described)
        return ToolResult(data=_scrubbed(hass, {"zones": zones}))


# --------------------------------------------------------------------------------------------------------------------
# Platform
# --------------------------------------------------------------------------------------------------------------------


@callback
def async_get_tools(hass: HomeAssistant, llm_context: LLMContext, api_id: str) -> LLMTools | None:
    """The tools for one AI option: all three for the admin option, describe_zone for Device control."""
    entries = _zones(hass)
    if not entries:
        return None
    if api_id == API_HOME_ASSISTANT:
        return LLMTools(
            tools=[CheckSetupTool(), ExplainSettingTool(), DescribeZoneTool(api_id)],
            prompt=PROMPT_ADMIN,
        )
    if api_id == API_ASSIST:
        if not any(
            _is_exposed(hass, llm_context, c if isinstance(c := e.data.get("climate_entity"), str) else None)
            for e in entries
        ):
            return None
        return LLMTools(tools=[DescribeZoneTool(api_id)], prompt=PROMPT_ASSIST)
    return None
