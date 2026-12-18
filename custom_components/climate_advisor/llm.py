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
from collections.abc import Mapping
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

from . import assistant_helper as ah
from . import config_flow, entity_health, forecast_source, room_targets, zone_registry
from .blower_learning import WOULD_HELP_KEY
from .const import DOMAIN
from .fan_mode_resolver import resolve_fan_mode_command
from .indoor_temp import forced_air_thermostats
from .rooms import stored_rooms
from .setpoint_combinations import SETPOINT_FIELDS
from .temperature import display_temp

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
    "When asked what a Climate Advisor zone's heating or cooling is doing, or why, call climate_advisor__describe_zone."
)
PROMPT_ADMIN = (
    PROMPT_ASSIST + " When asked whether Climate Advisor is set up right, or why it is not working, call "
    "climate_advisor__check_setup. When asked what a Climate Advisor setting does or how to set it, or how to set up a "
    "Climate Advisor feature (for example a fireplace, rooms or a whole-house fan), call "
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


def _unknown_zone(hass: HomeAssistant, zone: str) -> ToolResult:
    names = ", ".join(e.title for e in _zones(hass)) or "none"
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
        out.append(
            ah.entity_problem(issue.config_key, issue.entity_id, issue.friendly_name, issue.criticality, issue.status)
        )
    findings: dict[str, str] = {}
    weather = config.get("weather_entity")
    state = hass.states.get(weather) if isinstance(weather, str) and weather else None
    if state is not None and not forecast_source.offers_any_forecast(state.attributes):
        findings["weather_entity"] = "weather_no_forecast_warning"
    climate = config.get("climate_entity")
    climate_id = climate if isinstance(climate, str) else None
    values_f = {k: config[k] for k in SETPOINT_FIELDS if config.get(k) is not None}
    findings.update(config_flow._setpoint_warnings(hass, climate_id, values_f))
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
    out.extend(_blower_problems(hass, entry))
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
    return {"zone": entry.title, "entry_id": entry.entry_id, "ok": not problems, "problems": problems}


class CheckSetupTool(Tool):
    """Lists a zone's setup problems, each with what to do."""

    name = "climate_advisor__check_setup"
    title = "Check Climate Advisor setup"
    description = (
        "Check Climate Advisor's setup for each zone: missing or unavailable entities (including the fireplace signal, "
        "the second thermostat, the bedroom, humidity and room sensors), a weather service with no forecast, settings "
        "that contradict each other, a zone that is not running, and open Climate Advisor repair notices. Each problem "
        "says what to do. Changes nothing."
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
    """Each zone's entity ids for a guide's entities (``<platform>.<key>``, unique id ``<entry id>_<key>``); a per-room
    entity has its own unique id and is named, not listed."""
    registry = er.async_get(hass)
    out: dict[str, dict[str, str]] = {}
    for entry in entries:
        found: dict[str, str] = {}
        for entity in ah.FEATURE_GUIDES[guide_id].entities:
            platform, _, key = entity.partition(".")
            if entity_id := registry.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}"):
                found[entity] = entity_id
        out[entry.title] = found
    return out


class ExplainSettingTool(Tool):
    """Explains one Climate Advisor setting or how to set up a feature, or lists them."""

    name = "climate_advisor__explain_setting"
    title = "Explain a Climate Advisor setting"
    description = (
        "Explain a Climate Advisor setting in plain words: what it does, its default, its current value in each zone "
        "(per room or schedule for room and time-of-use settings), where to change it and a link to its documentation. "
        "Give a feature instead (for example fireplace, rooms, room steering, whole-house fan, ventilator, two "
        "thermostats, bedroom sensor, time of use) to get how to set it up: what it does, what it needs and the steps "
        "in order, each with its settings. Part of a setting's name lists the settings that match. Without a setting, "
        "list every setting and feature. Changes nothing."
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
            return ToolResult(data={"settings": listed, "features": ah.list_guides()})
        found = ah.resolve_query(str(query), texts)
        if found.kind == "none":
            return _error(
                f"Climate Advisor has no setting or feature matching {query!r}. Call this tool without a setting to "
                "list them."
            )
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
            {"zone": entry.title, **ah.current_fields(key, entry.data, title=entry.title)} for entry in entries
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


def _describe(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """What the zone is doing and why, from what Climate Advisor already publishes."""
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
    hold_fn = getattr(coordinator, "current_hold_payload", None)
    try:
        hold = hold_fn() if callable(hold_fn) else None
    except Exception:  # noqa: BLE001 - a description never fails on one field
        hold = None
    if isinstance(hold, dict) and isinstance(hold.get("text"), str) and hold["text"]:
        holds.append(hold["text"])
    if holds:
        out["holds"] = holds
    blower = _blower_balancing(hass, entry, coordinator)
    if blower is not None:
        out["blower_balancing"] = blower
    if data.get("entity_health_issues"):
        out["note"] = "Some configured entities are missing or unavailable; an admin can ask to check the setup."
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


class DescribeZoneTool(Tool):
    """Says what a zone is doing now and why."""

    name = "climate_advisor__describe_zone"
    title = "Describe a Climate Advisor zone"
    description = (
        "Describe what a Climate Advisor zone is doing now and why: its status, heating or cooling mode, the "
        "temperature it is aiming for, the indoor and outdoor temperature, the day type, occupancy, any pause, "
        "hold or manual override with its reason, and whether it runs the furnace blower to even out the rooms. "
        "Changes nothing."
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
        visible = [e for e in (picked or []) if self._visible(hass, llm_context, e)]
        if zone and not visible:
            return _unknown_zone(hass, str(zone)) if picked is None else _error(f"Zone {zone!r} is not available.")
        return ToolResult(data=_scrubbed(hass, {"zones": [_describe(hass, entry) for entry in visible]}))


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
