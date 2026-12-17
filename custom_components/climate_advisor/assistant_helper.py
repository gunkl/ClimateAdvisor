"""What Home Assistant's AI assistant may see of Climate Advisor, and how it is worded (Issue #1864).

The ``llm.py`` platform gives Home Assistant's assistant three read-only tools (``check_setup``, ``explain_setting``,
``describe_zone``). This module holds their Home Assistant-free logic so the unit tier can test it:

* **Redaction (owner decision 2026-12-09).** The tools may send setting values, entity ids and friendly names, room
  names, temperatures and current state to the user's AI provider. Never the GitHub token, any API key, secret or
  password, an exact latitude or longitude, or a log file. Every setting value a tool sends goes through
  :func:`shown_value` / :func:`redact`, and every tool's whole answer through :func:`scrub` (no string in it may
  contain the value of a secret setting). The notify service name is redacted as well: it usually carries a person's
  name (claude.md "Data Exposure").
* **Setting explanations** from the setup and options forms' own words (label and help text, in Home Assistant's
  language), ``CONFIG_METADATA``'s description, the current value and the doc link.
* **Coverage registries.** Every repair notice and every setup warning is either covered by ``check_setup`` or listed
  as not for the assistant with a reason; ``tests/test_assistant_helper_1864.py`` fails on anything new that is
  neither. Every setting is explainable.

Text written here is English: it is AI input, which stays English (claude.md "Translations"); the assistant answers
in the user's language.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Final

from .const import CONFIG_METADATA, REDACTED_CONFIG_KEYS
from .temperature import CELSIUS, FAHRENHEIT, display_delta, display_temp

DOMAIN_PREFIX: Final = "component.climate_advisor."
DOCS_URL: Final = "https://github.com/gunkl/ClimateAdvisor/blob/main/docs/configuration-options.md"

# --------------------------------------------------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------------------------------------------------

# A setting whose key contains any of these is never sent; only whether it is set.
SECRET_KEY_PARTS: Final[tuple[str, ...]] = ("token", "key", "secret", "password", "passwd", "latitude", "longitude")
SHOWN_SET: Final = "configured"
SHOWN_NOT_SET: Final = "not set"
REDACTED_TEXT: Final = "[redacted]"
# A secret shorter than this is not searched for inside other text (it would match ordinary words).
_MIN_SCRUB_LEN: Final = 4


def is_secret_setting(key: str) -> bool:
    """True when a setting's value must never reach the AI provider (the one allow/deny decision)."""
    lowered = key.lower()
    if lowered in REDACTED_CONFIG_KEYS or any(part in lowered for part in SECRET_KEY_PARTS):
        return True
    meta = CONFIG_METADATA.get(key)
    return bool(meta and meta.get("sensitive"))


def json_value(value: Any) -> Any:
    """A JSON-safe copy of a stored value (times and dates as ISO text, tuples and sets as lists)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_value(v) for v in value]
    return str(value)


def _is_set(value: Any) -> bool:
    return value not in (None, "", [], {})


def shown_value(key: str, value: Any) -> Any:
    """The value of setting ``key`` as the assistant may see it: secrets only as "configured" / "not set"."""
    if is_secret_setting(key):
        return SHOWN_SET if _is_set(value) else SHOWN_NOT_SET
    return redact(json_value(value))


def redact(value: Any) -> Any:
    """``value`` with every secret setting inside it (at any depth) replaced by "configured" / "not set"."""
    if isinstance(value, Mapping):
        return {str(k): shown_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def secret_strings(config: Mapping[str, Any]) -> set[str]:
    """Every text value of a secret setting in ``config`` (at any depth), long enough to search for."""
    found: set[str] = set()

    def walk(node: Any, secret: bool) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                walk(v, secret or is_secret_setting(str(k)))
        elif isinstance(node, (list, tuple, set, frozenset)):
            for v in node:
                walk(v, secret)
        elif secret and isinstance(node, (str, int, float)) and not isinstance(node, bool):
            text = str(node)
            if len(text) >= _MIN_SCRUB_LEN:
                found.add(text)

    walk(config, False)
    return found


def scrub(payload: Any, secrets: Iterable[str]) -> Any:
    """``payload`` with any secret text removed from every string in it (the last step of every tool answer)."""
    ordered = sorted({s for s in secrets if s}, key=len, reverse=True)
    if not ordered:
        return payload

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            for secret in ordered:
                if secret in node:
                    node = node.replace(secret, REDACTED_TEXT)
            return node
        if isinstance(node, Mapping):
            return {walk(str(k)): walk(v) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(v) for v in node]
        return node

    return walk(payload)


# --------------------------------------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------------------------------------

# The docs/configuration-options.md section (GitHub anchor) for each setup / options step. Tested against the doc.
STEP_DOC_SECTIONS: Final[dict[str, str]] = {
    "config.user": "setup-wizard",
    "config.unit": "setup-wizard",
    "config.setpoints": "setup-wizard",
    "config.temperature_sources": "setup-wizard",
    "config.outdoor_temp_entity": "setup-wizard",
    "config.indoor_temp_entity": "setup-wizard",
    "config.sensors": "setup-wizard",
    "config.occupancy": "setup-wizard",
    "config.schedule": "setup-wizard",
    "config.reconfigure": "setup-wizard",
    "config.reauth_github_token": "github-integration",
    "options.core": "core-settings",
    "options.setpoints": "temperature-setpoints",
    "options.temperature_sources": "temperature-sources",
    "options.rooms": "rooms",
    "options.rooms_add": "rooms",
    "options.rooms_edit": "rooms",
    "options.rooms_settings": "rooms",
    "options.sensors": "sensors--fan",
    "options.occupancy": "occupancy",
    "options.schedule": "schedule",
    "options.scheduler": "tou-scheduler",
    "options.scheduler_edit": "tou-scheduler",
    "options.notifications": "notifications",
    "options.advanced": "learning--behavior",
    "options.classification_thresholds": "day-type-thresholds",
    "options.ai_settings": "ai-settings",
    "options.ai_limits_warning": "ai-settings",
    "options.github_settings": "github-integration",
}
# For a dashboard-only setting (in no form): its CONFIG_METADATA category's section.
CATEGORY_DOC_SECTIONS: Final[dict[str, str]] = {
    "core": "core-settings",
    "setpoints": "temperature-setpoints",
    "sensors": "sensors--fan",
    "fan": "sensors--fan",
    "schedule": "schedule",
    "advanced": "learning--behavior",
    "occupancy": "occupancy",
    "notifications": "notifications",
    "ai_settings": "ai-settings",
}
# The options-menu entry that opens a sub-step.
_MENU_OF_STEP: Final[dict[str, str]] = {
    "rooms_add": "rooms",
    "rooms_edit": "rooms",
    "rooms_settings": "rooms",
    "scheduler_edit": "scheduler",
    "ai_limits_warning": "ai_settings",
}
# Settings the assistant does not explain, each with the reason. Keep empty unless a key is truly not a setting.
SETTING_EXCLUSIONS: Final[dict[str, str]] = {}


@dataclass(frozen=True)
class FieldText:
    """One form field's words: where it is (``options.core``) and its label and help text."""

    where: str
    label: str
    help: str


def form_fields(translations: Mapping[str, str]) -> dict[str, list[FieldText]]:
    """Every field of the setup and options forms, from Home Assistant's flat translation dict.

    ``translations`` maps ``component.climate_advisor.<flow>.step.<step>.data[_description].<key>`` to text (what
    ``translation.async_get_translations`` returns for the ``config`` and ``options`` categories). Options steps
    come first for a key, since that is where a running zone's setting is changed.
    """
    labels: dict[tuple[str, str], str] = {}
    helps: dict[tuple[str, str], str] = {}
    for full, text in translations.items():
        if not full.startswith(DOMAIN_PREFIX):
            continue
        parts = full[len(DOMAIN_PREFIX) :].split(".")
        if len(parts) != 5 or parts[0] not in ("config", "options") or parts[1] != "step":
            continue
        where = f"{parts[0]}.{parts[2]}"
        if parts[3] == "data":
            labels[(where, parts[4])] = text
        elif parts[3] == "data_description":
            helps[(where, parts[4])] = text
    out: dict[str, list[FieldText]] = {}
    for (where, key), label in labels.items():
        out.setdefault(key, []).append(FieldText(where, label, helps.get((where, key), "")))
    for fields in out.values():
        fields.sort(key=lambda f: (not f.where.startswith("options."), f.where))
    return out


def all_setting_keys(translations: Mapping[str, str]) -> list[str]:
    """Every setting the assistant can explain: the forms' fields and ``CONFIG_METADATA``, less the exclusions."""
    keys = set(CONFIG_METADATA) | set(form_fields(translations))
    return sorted(keys - set(SETTING_EXCLUSIONS))


def doc_link(key: str, fields: list[FieldText]) -> str:
    """The docs/configuration-options.md link for a setting: its form's section, else its category's."""
    for field in fields:
        if section := STEP_DOC_SECTIONS.get(field.where):
            return f"{DOCS_URL}#{section}"
    category = CONFIG_METADATA.get(key, {}).get("category")
    section = CATEGORY_DOC_SECTIONS.get(str(category)) if category else None
    return f"{DOCS_URL}#{section}" if section else DOCS_URL


def where_to_change(fields: list[FieldText], translations: Mapping[str, str]) -> str:
    """Where a setting is changed, in the menu words Home Assistant shows."""
    for field in fields:
        flow, _, step = field.where.partition(".")
        if flow != "options":
            continue
        menu_step = _MENU_OF_STEP.get(step, step)
        menu = translations.get(f"{DOMAIN_PREFIX}options.step.init.menu_options.{menu_step}", menu_step)
        return f"Settings > Devices & services > Climate Advisor > the zone's Configure > {menu}"
    if fields:
        return "Set when the zone is added (Settings > Devices & services > Climate Advisor > Reconfigure)"
    return "The Settings tab of the Climate Advisor dashboard"


def _display(key: str, value: Any, unit: str) -> tuple[Any, str | None]:
    """A stored value in the unit the occupant sees, with that unit (None when it has none)."""
    transform = CONFIG_METADATA.get(key, {}).get("display_transform")
    symbol = CELSIUS if unit == CELSIUS else FAHRENHEIT  # the unit's name: AI input, never shown as is
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value, None
    if transform == "temp_abs":
        return display_temp(float(value), unit), symbol
    if transform == "temp_delta" or (key.endswith("_f") and "deadband" in key) or key == "max_setback_depth_f":
        return display_delta(float(value), unit), symbol
    if transform == "seconds_to_minutes":
        return int(value) // 60, "minutes"
    return value, None


def find_setting(query: str, translations: Mapping[str, str]) -> str | None:
    """The setting key for ``query``: a key, or a label as shown (any case, any language Home Assistant uses)."""
    keys = all_setting_keys(translations)
    q = query.strip()
    if q in keys:
        return q
    folded = q.casefold()
    for key in keys:
        if key.casefold() == folded:
            return key
    fields = form_fields(translations)
    for key in keys:
        labels = [f.label for f in fields.get(key, [])] + [str(CONFIG_METADATA.get(key, {}).get("label", ""))]
        if any(label and label.casefold() == folded for label in labels):
            return key
    return None


def list_settings(translations: Mapping[str, str]) -> list[dict[str, str]]:
    """Every explainable setting as ``{"setting": key, "label": label}``."""
    fields = form_fields(translations)
    out = []
    for key in all_setting_keys(translations):
        label = fields[key][0].label if key in fields else str(CONFIG_METADATA.get(key, {}).get("label", key))
        out.append({"setting": key, "label": label})
    return out


# Settings that a zone entity also shows and sets (an automation, a dashboard or a voice assistant can change them;
# the change is saved like Configure saves it and applies at once): the entity's platform. Issues #890, #1546, #1915.
SETTING_ENTITIES: Final[dict[str, str]] = {
    "wake_time": "time",
    "sleep_time": "time",
    "heat_source": "select",
    **{
        key: "number"
        for key in (
            "comfort_heat",
            "comfort_cool",
            "setback_heat",
            "setback_cool",
            "sleep_heat",
            "sleep_cool",
            "vacation_heat",
            "vacation_cool",
        )
    },
}


def explain_setting(
    key: str, translations: Mapping[str, str], config: Mapping[str, Any] | None = None, *, title: str | None = None
) -> dict[str, Any]:
    """Plain explanation of one setting: label, help text, what it does, default, current value and doc link.

    ``config`` is the zone's stored settings (``entry.data``); the current value goes through :func:`shown_value`.
    ``title`` is the zone's name, the value of ``zone_name``.
    """
    fields = form_fields(translations).get(key, [])
    meta = CONFIG_METADATA.get(key, {})
    unit = str((config or {}).get("temp_unit", "fahrenheit"))
    label = fields[0].label if fields else str(meta.get("label", key))
    out: dict[str, Any] = {"setting": key, "label": label}
    help_texts = list(dict.fromkeys(f.help for f in fields if f.help))
    if help_texts:
        out["help"] = " ".join(help_texts)
    if meta.get("description"):
        out["explanation"] = str(meta["description"])
    out["where_to_change"] = where_to_change(fields, translations)
    if key in SETTING_ENTITIES:
        out["also_settable_from"] = (
            f"The zone's {SETTING_ENTITIES[key]} entity for this setting (unique id <zone entry id>_{key}), for example"
            " from an automation; a change is saved like Configure saves it and applies at once."
        )
    if "default" in meta:
        default, default_unit = _display(key, json_value(meta["default"]), unit)
        out["default"] = shown_value(key, default)
        if default_unit:
            out["default_unit"] = default_unit
    if config is not None:
        if key == "zone_name" and title is not None:
            out["current_value"] = title
        elif key in config:
            value, value_unit = _display(key, config.get(key), unit)
            out["current_value"] = shown_value(key, value)
            if value_unit:
                out["current_unit"] = value_unit
        elif "default" in meta:
            out["current_value"] = out["default"]
            out["current_value_note"] = "not set, so the default applies"
        else:
            out["current_value"] = SHOWN_NOT_SET
    out["doc"] = doc_link(key, fields)
    return out


# --------------------------------------------------------------------------------------------------------------------
# Coverage: every repair notice and setup warning is covered by check_setup, or excluded with a reason
# --------------------------------------------------------------------------------------------------------------------

# Repair notices (issue translation keys) check_setup reports, with how. check_setup lists every open Climate Advisor
# repair notice for the zone with its translated title and text, which say what to do.
REPAIR_COVERAGE: Final[dict[str, str]] = {
    "weather_entity_not_found": "open notice listed; the weather service is also reported as missing",
    "weather_no_forecast": "open notice listed; the weather service's forecasts are also checked",
    "reload_needed": "open notice listed (saved settings not applied until Climate Advisor reloads)",
    "zone_resolution_ambiguous": "open notice listed under the whole install",
    "ai_settings_unified": "open notice listed under the whole install",
    "builtin_claude_removed": "open notice listed under the whole install",
    "thermostat_recalibration": "open notice listed",
    "thermostat_recalibration_no_alternate": "open notice listed",
    "thermal_learning_paused": "open notice listed",
}
# Repair notices check_setup deliberately leaves out, with the reason.
REPAIR_EXCLUSIONS: Final[dict[str, str]] = {}

# Setup and options form warnings and errors check_setup finds on a saved zone, with how.
SETUP_WARNING_COVERAGE: Final[dict[str, str]] = {
    "setpoint_band_inverted_warning": "saved setpoints re-checked (setpoint_combinations)",
    "setpoint_band_narrow_warning": "saved setpoints re-checked (setpoint_combinations)",
    "setpoint_outside_thermostat_warning": "saved setpoints re-checked against the thermostat's limits",
    "away_heat_above_home_warning": "saved setpoints re-checked (setpoint_combinations)",
    "away_cool_below_home_warning": "saved setpoints re-checked (setpoint_combinations)",
    "sleep_heat_below_away_warning": "saved setpoints re-checked (setpoint_combinations)",
    "sleep_cool_above_away_warning": "saved setpoints re-checked (setpoint_combinations)",
    "vacation_heat_above_away_warning": "saved setpoints re-checked (setpoint_combinations)",
    "vacation_cool_below_away_warning": "saved setpoints re-checked (setpoint_combinations)",
    "vacation_freeze_warning": "saved setpoints re-checked (setpoint_combinations)",
    "weather_no_forecast_warning": "the weather service's forecasts are checked (forecast_source)",
    "whf_no_sensors_warning": "the whole-house fan safety checks are re-run on the saved settings",
    "whf_command_only_warning": "the whole-house fan safety checks are re-run on the saved settings",
    "whf_entity_shared_zone": "the whole-house fan safety checks are re-run on the saved settings",
    "thermostat_shared_zone": "every zone's thermostat is compared",
    "room_offset_large_warning": "each saved room's target offset is re-checked (room_targets.offset_is_large)",
}
_BLOCKS_SAVE = "a form input check that blocks saving, so a saved zone never holds it"
SETUP_WARNING_EXCLUSIONS: Final[dict[str, str]] = {
    "github_token_invalid": "needs a call to GitHub with the token; the assistant never uses or sees the token",
    "github_unreachable": "needs a call to GitHub; the assistant tools make no outside calls",
    "github_repo_invalid": _BLOCKS_SAVE,
    "invalid_notify_service": _BLOCKS_SAVE,
    "second_source_same_as_main": _BLOCKS_SAVE,
    "zone_name_too_long": _BLOCKS_SAVE,
    "entity_domain_mismatch": _BLOCKS_SAVE,
    "entity_required_for_source": _BLOCKS_SAVE,
    "source_entity_conflict": _BLOCKS_SAVE,
    "fireplace_signal_is_control_entity": _BLOCKS_SAVE,
    "lockout_overlap": _BLOCKS_SAVE,
    "room_fireplace_duplicate": _BLOCKS_SAVE,
    "room_name_duplicate": _BLOCKS_SAVE,
    "room_name_invalid": _BLOCKS_SAVE,
    "room_name_required": _BLOCKS_SAVE,
    "room_occupancy_required": _BLOCKS_SAVE,
    "room_schedule_invalid": _BLOCKS_SAVE,
    "room_sensor_duplicate": _BLOCKS_SAVE,
    "room_sensor_is_companion": _BLOCKS_SAVE,
    "room_sensor_is_main": _BLOCKS_SAVE,
    "room_sensor_is_outdoor": _BLOCKS_SAVE,
    "room_sensor_not_found": _BLOCKS_SAVE,
    "room_sensor_not_temperature": _BLOCKS_SAVE,
    "room_sleep_duplicate": _BLOCKS_SAVE,
    "rooms_max_reached": _BLOCKS_SAVE,
    "schedule_days_required": _BLOCKS_SAVE,
    "schedule_start_end_equal": _BLOCKS_SAVE,
    "shadow_same_as_primary": _BLOCKS_SAVE,
    "thresholds_must_be_ascending": _BLOCKS_SAVE,
    "unknown_engine": _BLOCKS_SAVE,
}

# "Submit again ..." in a form warning is about the form; the assistant reports a saved zone.
_FORM_ONLY_TAILS: Final[tuple[str, ...]] = (
    " Submit again to keep this, or ",
    " Submit again to keep it, or ",
    " Submit again to keep this.",
    " Submit again to keep it.",
)


def warning_advice(text: str) -> str:
    """A form warning's text as advice about a saved zone (the form's "Submit again" part dropped)."""
    for tail in _FORM_ONLY_TAILS:
        if tail in text:
            head, _, rest = text.partition(tail)
            if tail.endswith(", or "):
                return f"{head} To change it, {rest}"
            return head + rest
    return text


def problem(kind: str, summary: str, what_to_do: str, **extra: Any) -> dict[str, Any]:
    """One check_setup finding: its kind, what is wrong and what to do about it, plus any detail."""
    return {"kind": kind, "problem": summary, "what_to_do": what_to_do, **extra}


def entity_problem(config_key: str, entity_id: str, name: str, criticality: str, status: str) -> dict[str, Any]:
    """A configured entity that is missing or unavailable (from the entity health sweep), with what to do."""
    if status == "missing":
        summary = f"The {name} ({entity_id}) does not exist in Home Assistant."
        todo = "Choose an existing entity for this setting, or restore the device or integration that provided it."
    else:
        summary = f"The {name} ({entity_id}) is unavailable."
        todo = "Check the device and its integration in Home Assistant; it may be offline or need its batteries."
    return problem(
        "entity", summary, todo, setting=config_key, entity_id=entity_id, status=status, importance=criticality
    )


# --------------------------------------------------------------------------------------------------------------------
# Blower balancing (Issue #1587 step 5): describe_zone's account and check_setup's fan-mode check
# --------------------------------------------------------------------------------------------------------------------


def blower_fan_modes_problem(thermostat: str) -> dict[str, Any]:
    """The zone learns blower balancing, but its forced-air thermostat cannot turn the blower on by itself and back."""
    return problem(
        "setting",
        f"The forced-air thermostat ({thermostat}) has no fan setting that runs the blower on its own and then back to "
        "auto, so Climate Advisor cannot learn whether the blower evens out the rooms or run it to balance them, and "
        "the Blower would help balance entity stays unavailable.",
        "Check that the thermostat lists fan modes such as on and auto in Home Assistant (its integration may need an "
        "update), or turn Blower Balancing Learning off in Configure > Rooms > Room settings.",
        setting="blower_balance_learning",
        check="blower_fan_modes",
        entity_id=thermostat,
    )


def blower_balancing_summary(view: Mapping[str, Any], signal_entity: str | None) -> dict[str, Any]:
    """describe_zone's ``blower_balancing``: what the blower balancing does now, from the Rooms panel's view
    (``BlowerBalanceLive.view``) and the "blower would help balance" entity id (None when it is not registered)."""
    if not view.get("learning"):
        return {
            "learning": False,
            "summary": "Blower Balancing Learning is off: Climate Advisor does not test the blower or run it to even "
            "out the rooms.",
        }
    runs = view.get("runs") is not False
    testing = view.get("trial") is not None
    balancing = view.get("balancing") is not None
    would_help = view.get("would_help")
    out: dict[str, Any] = {
        "learning": True,
        "runs_enabled": runs,
        "verdict_now": view.get("verdict_now"),
        "testing": testing,
        "running_to_balance": balancing,
        "would_help_now": would_help,
    }
    if signal_entity:
        out["signal_entity"] = signal_entity
    if balancing:
        summary = (
            "Climate Advisor is running the furnace blower on its own to even out the rooms, until they are close to "
            "their targets again, for 30 minutes at most."
        )
    elif testing:
        summary = "Climate Advisor is running a short blower test to learn whether the blower evens out the rooms."
    elif would_help and not runs:
        summary = (
            "Running the blower on its own would even out the rooms now, but Blower Balancing Runs is off, so Climate "
            "Advisor leaves that to the user's own automations (the Blower would help balance entity is on)."
        )
    elif would_help:
        summary = "Running the blower on its own would even out the rooms now; Climate Advisor starts it when it can."
    elif runs:
        summary = (
            "Climate Advisor runs the blower on its own while someone is home when its learning says that evens out "
            "the rooms and the rooms drift apart; it is not needed now."
        )
    else:
        summary = "Blower Balancing Runs is off: Climate Advisor only learns whether the blower evens out the rooms."
    out["summary"] = summary
    return out
