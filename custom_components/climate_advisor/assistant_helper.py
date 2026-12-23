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
* **Feature guides (Issue #1943).** ``FEATURE_GUIDES``: per feature, what it does, what it needs and the setup steps in
  order, each step naming its settings (their label and help text come from the forms, so the words have one source).
  ``explain_setting`` serves them. Every setting, service and entity belongs to a guide or is excluded with a reason
  (``tests/test_assistant_guides_1943.py``).
* **Entity checks the sweep lacks (Issue #1943).** ``ASSISTANT_ENTITY_CHECKS`` / ``ROOM_ENTITY_CHECKS``: entity
  settings the entity health sweep does not watch, checked by ``check_setup`` only (no banner, no notification).

Text written here is English: it is AI input, which stays English (claude.md "Translations"); the assistant answers
in the user's language.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Final

from . import comfort_periods, room_steering, room_targets, rooms
from .const import (
    CONF_EMITTER_OVERSHOOT_CONTROL,
    CONF_HEATING_SYSTEM,
    CONF_PRIMARY_ENGINE,
    CONF_SHADOW_ENGINE,
    CONFIG_METADATA,
    DEFAULT_AI_ENABLED,
    DEFAULT_EMITTER_OVERSHOOT_CONTROL,
    DEFAULT_HEATING_SYSTEM,
    EMITTER_ENGINE_LABEL,
    EMITTER_HEATING_SYSTEMS,
    ENGINE_EMITTER,
    REDACTED_CONFIG_KEYS,
    TOU_LOWER_BY_DEFAULT_F,
    UNAVAILABLE_STATES,
)
from .temperature import CELSIUS, FAHRENHEIT, display_delta, display_temp

DOMAIN_PREFIX: Final = "component.climate_advisor."
REPO_URL: Final = "https://github.com/gunkl/ClimateAdvisor/blob/main/"
CONFIG_DOC: Final = "docs/configuration-options.md"
DOCS_URL: Final = REPO_URL + CONFIG_DOC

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
    "options.comfort_periods": "comfort-periods",
    "options.comfort_periods_edit": "comfort-periods",
    "options.linked_zone": "linked-zones",
    "options.linked_house": "linked-zones",
    "config.linked_zone": "linked-zones",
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
    "linked": "linked-zones",
    "notifications": "notifications",
    "ai_settings": "ai-settings",
}
# The options-menu entry that opens a sub-step.
_MENU_OF_STEP: Final[dict[str, str]] = {
    "rooms_add": "rooms",
    "rooms_edit": "rooms",
    "rooms_settings": "rooms",
    "scheduler_edit": "scheduler",
    "comfort_periods_edit": "comfort_periods",
    "ai_limits_warning": "ai_settings",
}
# Form fields the assistant does not explain, each with the reason: only keys that are truly not a setting.
_FORM_CONTROL = "a form control (pick an item to edit, or delete one), not a setting"
SETTING_EXCLUSIONS: Final[dict[str, str]] = {
    "manage": _FORM_CONTROL,
    "room_manage": _FORM_CONTROL,
    "delete_room": _FORM_CONTROL,
    "delete_schedule": _FORM_CONTROL,
    "period_manage": _FORM_CONTROL,
    "delete_period": _FORM_CONTROL,
}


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
    """The docs/configuration-options.md link for a setting: its feature guide's section (the most specific guide
    whose section is in that page), else its form's section, else its category's."""
    for guide_id in guides_for_setting(key):
        page, _, anchor = FEATURE_GUIDES[guide_id].doc.partition("#")
        if page == CONFIG_DOC and anchor:
            return f"{DOCS_URL}#{anchor}"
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


# Settings stored per room (``entry.data["rooms"]``, Issue #1353/#1587/#1920) under other names: the Rooms form's key
# and how to read the room's value as the form shows it (the same readers the form's defaults use).
RoomReader = Callable[[Mapping[str, Any], str], Any]
ROOM_FIELD_VALUES: Final[dict[str, RoomReader]] = {
    "room_name": lambda room, _unit: room.get("name"),
    "room_sensor": lambda room, _unit: room.get("sensor"),
    "room_target_offset": lambda room, unit: room_targets.offset_display(room_targets.room_target_offset_f(room), unit),
    "room_priority": lambda room, _unit: room_targets.room_priority(room),
    "room_in_use": lambda room, _unit: room_targets.room_in_use_entity(room),
    "room_balance": lambda room, _unit: room_targets.room_balance_setting(room),
    "room_balance_entity": lambda room, _unit: room_targets.room_balance_entity(room),
    "room_drives": lambda room, _unit: room_steering.room_drives(room) or room_steering.DRIVES_NONE,
    "room_when": lambda room, _unit: room_steering.room_when(room) if room_steering.room_drives(room) else None,
    "room_schedule_start": lambda room, _unit: room.get(room_steering.CONF_SCHEDULE_START),
    "room_schedule_end": lambda room, _unit: room.get(room_steering.CONF_SCHEDULE_END),
    "room_fireplace": lambda room, _unit: rooms.room_has_fireplace(room),
}
# Room settings that are a temperature difference in the zone's unit.
_ROOM_DELTA_KEYS: Final = frozenset({"room_target_offset"})
# Settings stored per time-of-use schedule (``entry.data["schedules"]``, Issue #786) under the form's own names.
SCHEDULE_FIELDS: Final[tuple[str, ...]] = (
    "name",
    "days",
    "start",
    "end",
    "applies_to",
    "condition_entity",
    "preheat_max",
    "precool_min",
    "during_period",
    "lower_by_f",
)
# Settings stored per comfort period (``entry.data["comfort_periods"]``, Issue #2004): form field -> stored value.
PERIOD_FIELD_VALUES: Final[dict[str, Callable[[comfort_periods.ComfortPeriod, int], Any]]] = {
    "period_name": lambda p, _place: p.name,
    "period_entity": lambda p, _place: p.entity,
    "period_heat": lambda p, _place: p.heat,
    "period_cool": lambda p, _place: p.cool,
    "period_position": lambda _p, place: place,
}
_PERIOD_TEMP_KEYS: Final = frozenset({"period_heat", "period_cool"})
# Schedule settings that are an absolute temperature (stored in °F, shown in the zone's unit; Issue #1984).
_SCHEDULE_TEMP_KEYS: Final = frozenset({"preheat_max", "precool_min"})
# Schedule settings that are a temperature difference (stored in °F, shown in the zone's unit; Issue #1984 part B).
_SCHEDULE_DELTA_KEYS: Final = frozenset({"lower_by_f"})
# Schedule settings stored only when they differ from their default (Issue #1984 part B; scheduler.Schedule): the value
# in force for a schedule that does not store one.
_SCHEDULE_IMPLIED_DEFAULTS: Final[dict[str, Any]] = {
    "during_period": "normal",
    "lower_by_f": TOU_LOWER_BY_DEFAULT_F,
}


def _unique_label(name: str, taken: Mapping[str, Any]) -> str:
    label, n = name, 2
    while label in taken:
        label, n = f"{name} ({n})", n + 1
    return label


def _period_value(key: str, config: Mapping[str, Any], unit: str) -> dict[str, Any]:
    """The current value of a comfort-period setting: ``{period name: value}`` in priority order (Issue #2004)."""
    periods = comfort_periods.stored_periods(config)
    if not periods:
        return {
            "current_value": SHOWN_NOT_SET,
            "current_value_note": "set per comfort period under Comfort periods; this zone has none",
        }
    values: dict[str, Any] = {}
    for place, period in enumerate(periods, 1):
        value = PERIOD_FIELD_VALUES[key](period, place)
        if key in _PERIOD_TEMP_KEYS:
            value = display_temp(value, unit)
        values[_unique_label(period.name or period.entity, values)] = shown_value(key, value)
    out: dict[str, Any] = {"current_value": values, "current_value_note": "one value per comfort period"}
    if key in _PERIOD_TEMP_KEYS:
        out["current_unit"] = CELSIUS if unit == CELSIUS else FAHRENHEIT
    return out


def _per_item_value(key: str, config: Mapping[str, Any], unit: str) -> dict[str, Any]:
    """The current value of a per-room or per-schedule setting: ``{room or schedule name: value}``."""
    per_room = key in ROOM_FIELD_VALUES
    if per_room:
        items = rooms.stored_rooms(config)
        what, where = "room", "Rooms"
    else:
        items = [dict(s) for s in config.get("schedules") or [] if isinstance(s, Mapping)]
        what, where = "time-of-use schedule", "TOU Scheduler"
    if not items:
        return {
            "current_value": SHOWN_NOT_SET,
            "current_value_note": f"set per {what} under {where}; this zone has none",
        }
    values: dict[str, Any] = {}
    for item in items:
        value = ROOM_FIELD_VALUES[key](item, unit) if per_room else item.get(key, _SCHEDULE_IMPLIED_DEFAULTS.get(key))
        if key in _SCHEDULE_TEMP_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = display_temp(float(value), unit)
        if key in _SCHEDULE_DELTA_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = display_delta(float(value), unit)
        values[_unique_label(str(item.get("name") or item.get("id") or what), values)] = shown_value(key, value)
    out: dict[str, Any] = {"current_value": values, "current_value_note": f"one value per {what}"}
    if key in _ROOM_DELTA_KEYS or key in _SCHEDULE_TEMP_KEYS or key in _SCHEDULE_DELTA_KEYS:
        out["current_unit"] = CELSIUS if unit == CELSIUS else FAHRENHEIT
    return out


def _default_fields(key: str, unit: str) -> dict[str, Any]:
    meta = CONFIG_METADATA.get(key, {})
    if "default" not in meta:
        return {}
    default, default_unit = _display(key, json_value(meta["default"]), unit)
    out: dict[str, Any] = {"default": shown_value(key, default)}
    if default_unit:
        out["default_unit"] = default_unit
    return out


def current_fields(key: str, config: Mapping[str, Any], *, title: str | None = None) -> dict[str, Any]:
    """A setting's current value in one zone (``current_value`` and, when it has them, ``current_unit`` and
    ``current_value_note``), through :func:`shown_value`. Room and schedule settings give one value per room or
    schedule. ``title`` is the zone's name, the value of ``zone_name``."""
    unit = str(config.get("temp_unit", "fahrenheit"))
    if key == "zone_name" and title is not None:
        return {"current_value": title}
    if key in PERIOD_FIELD_VALUES:
        return _period_value(key, config, unit)
    if key in ROOM_FIELD_VALUES or key in SCHEDULE_FIELDS:
        return _per_item_value(key, config, unit)
    if key in config:
        value, value_unit = _display(key, config.get(key), unit)
        out: dict[str, Any] = {"current_value": shown_value(key, value)}
        if value_unit:
            out["current_unit"] = value_unit
        return out
    default = _default_fields(key, unit)
    if default:
        return {"current_value": default["default"], "current_value_note": "not set, so the default applies"}
    return {"current_value": SHOWN_NOT_SET}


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
    if key in ROOM_FIELD_VALUES:
        out["stored_per"] = "room: each room of the zone has its own value (Configure > Rooms, then the room)"
    elif key in SCHEDULE_FIELDS:
        out["stored_per"] = "time-of-use schedule: each schedule has its own value (Configure > TOU Scheduler)"
    elif key in PERIOD_FIELD_VALUES:
        out["stored_per"] = "comfort period: each period has its own value (Configure > Comfort periods)"
    out.update(_default_fields(key, unit))
    if config is not None:
        out.update(current_fields(key, config, title=title))
    if guides := guides_for_setting(key):
        out["part_of_features"] = [{"feature": g, "title": FEATURE_GUIDES[g].title} for g in guides]
    out["doc"] = doc_link(key, fields)
    return out


# --------------------------------------------------------------------------------------------------------------------
# Feature guides (Issue #1943): "how do I set up X", served by explain_setting
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GuideStep:
    """One setup step: the settings to set (their label and help come from the forms) and, when the settings do not
    say it, a short note on what to do."""

    settings: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class FeatureGuide:
    """How to set up one feature. Only ``summary``, ``needs`` and the step notes are written here; every setting's words
    come from the forms. ``doc`` is a path in the repository with its section (``README.md#...`` or
    ``docs/configuration-options.md#...``); ``entities`` are ``<platform>.<key>`` (strings.json ``entity``) and
    ``services`` the service names (``services.yaml``)."""

    title: str
    summary: str
    steps: tuple[GuideStep, ...]
    doc: str
    needs: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    services: tuple[str, ...] = ()

    @property
    def settings(self) -> tuple[str, ...]:
        """Every setting the guide's steps name, in order."""
        return tuple(dict.fromkeys(key for step in self.steps for key in step.settings))


_NOTIFY_SWITCHES: Final = (
    "briefing_notifications_enabled",
    "push_briefing",
    "email_briefing",
    "push_door_window_pause",
    "email_door_window_pause",
    "push_occupancy_home",
    "email_occupancy_home",
    "manual_grace_notify",
    "automation_grace_notify",
    "push_grace_expired",
    "email_grace_expired",
    "push_grace_repause",
    "email_grace_repause",
    "push_entity_health",
    "email_entity_health",
    "push_fireplace",
    "email_fireplace",
    "push_hvac_output_stall",
    "push_override_self_resolved",
    "email_override_self_resolved",
    "push_indoor_blind_fan",
    "email_indoor_blind_fan",
)
_SETPOINTS: Final = ("comfort_heat", "comfort_cool", "setback_heat", "setback_cool", "sleep_heat", "sleep_cool")

FEATURE_GUIDES: Final[dict[str, FeatureGuide]] = {
    "zone_basics": FeatureGuide(
        title="Zone basics: thermostat, weather service and notifications",
        summary="Each zone is one thermostat (or two) that Climate Advisor plans for, using a weather service's "
        "forecast. Add Climate Advisor once per zone; the zone's device holds its sensors and switches.",
        needs=(
            "A thermostat (climate entity) and a weather service with a daily or hourly forecast in Home Assistant.",
        ),
        steps=(
            GuideStep(note="Add a zone: Settings > Devices & services > Add integration > Climate Advisor."),
            GuideStep(
                ("zone_name", "climate_entity", "heating_system", "weather_entity", "temp_unit", "notify_service")
            ),
        ),
        doc="docs/configuration-options.md#core-settings",
        aliases=("setup", "get started", "install", "zone", "thermostat", "weather service", "temperature unit"),
    ),
    "single_room_heater": FeatureGuide(
        title="One heater without ducts (gas wall heater, pellet stove, electric heater)",
        summary="Choose Single room heater as the zone's Heating system. Cooler rooms away from the heater then "
        "count as normal, there is no register or valve advice for heating and no blower features, and Climate Advisor "
        "learns how its warmth builds up and fades. A stove you light by hand cannot be controlled.",
        needs=(
            "A thermostat (climate entity) that turns the heater on and off. For a heater on a smart plug, create one "
            "in Home Assistant with the Generic thermostat helper.",
        ),
        steps=(
            GuideStep(("heating_system",), "Choose Single room heater."),
            GuideStep(
                ("indoor_temp_source", "indoor_temp_entity"),
                "Optional: an average of several rooms, so the far rooms count too.",
            ),
            GuideStep(note="Add your rooms and set each room's Target offset, so a cooler bedroom is on target."),
        ),
        doc="docs/configuration-options.md#one-heater-without-ducts-issue-2009",
        aliases=(
            "single room heater",
            "room heater",
            "gas wall heater",
            "wall heater",
            "pellet stove",
            "space heater",
            "electric heater",
            "smart plug",
        ),
    ),
    "temperatures": FeatureGuide(
        title="Comfort, away, sleep and vacation temperatures",
        summary="Climate Advisor keeps the house inside a range: comfortable while you are home and awake, the away "
        "range when nobody is home, the sleep range at night and the vacation range on vacation. Automations can set "
        "the eight temperatures through their number entities.",
        steps=(
            GuideStep(_SETPOINTS),
            GuideStep(("vacation_heat", "vacation_cool"), "Optional: the range used while on vacation."),
            GuideStep(("safety_heat", "safety_cool"), "Optional: the coldest and warmest the house may ever get."),
            GuideStep(
                ("cool_lockout_outdoor_temp", "heat_lockout_outdoor_temp", "hvac_season"),
                "Optional: when heating or cooling may run at all.",
            ),
        ),
        doc="docs/configuration-options.md#temperature-setpoints",
        aliases=("setpoints", "comfort range", "temperature", "away temperature", "sleep temperature", "target"),
        entities=(
            "number.comfort_heat",
            "number.comfort_cool",
            "number.setback_heat",
            "number.setback_cool",
            "number.sleep_heat",
            "number.sleep_cool",
            "number.vacation_heat",
            "number.vacation_cool",
            "sensor.effective_target_temp",
            "sensor.heat_threshold",
            "sensor.cool_threshold",
        ),
    ),
    "schedule": FeatureGuide(
        title="Wake-up time and bedtime",
        summary="The sleep range applies from bedtime to wake-up time. Automations can set both times through the "
        "zone's time entities.",
        steps=(GuideStep(("wake_time", "sleep_time")),),
        doc="docs/configuration-options.md#wake-up-time-and-bedtime-as-entities-issue-890",
        aliases=("wake up", "bedtime", "sleep schedule", "schedule"),
        entities=("time.wake_time", "time.sleep_time"),
    ),
    "awake_schedule": FeatureGuide(
        title="Different wake-up times and bedtimes per day",
        summary="A Home Assistant schedule gives each day its own wake-up time and bedtime, for example later on "
        "weekends. While one is chosen, the Wake-up time and Bedtime entities show the coming times and cannot be set.",
        needs=(
            "A Schedule helper (Settings > Devices & Services > Helpers) that is on while the household is awake: one "
            "block a day from wake-up to bedtime. For a bedtime after midnight, continue the block on the next day.",
        ),
        steps=(GuideStep(("awake_schedule_entity",)),),
        doc="docs/configuration-options.md#different-times-per-day-with-a-schedule-issue-2008",
        aliases=("awake schedule", "weekend", "weekly schedule", "schedule helper", "shift work", "sleep in"),
        entities=("time.wake_time", "time.sleep_time"),
    ),
    "day_plan": FeatureGuide(
        title="Day types, today's plan and the daily briefing",
        summary="Each morning Climate Advisor classifies the day from the forecast (hot, warm, mild, cool or cold), "
        "plans the day and sends a short briefing: what it will do and what you can do, such as opening windows.",
        steps=(
            GuideStep(("briefing_time",)),
            GuideStep(
                ("threshold_hot", "threshold_warm", "threshold_mild", "threshold_cool"),
                "Optional: the forecast highs that separate the day types.",
            ),
            GuideStep(note="Whether the briefing is pushed or emailed is set with the notifications."),
        ),
        doc="docs/configuration-options.md#day-type-thresholds",
        aliases=("daily briefing", "briefing", "day type", "today's plan", "plan", "forecast", "open windows"),
        entities=(
            "sensor.day_type",
            "sensor.trend_direction",
            "sensor.daily_briefing",
            "sensor.next_human_action",
            "sensor.forecast_high",
            "sensor.forecast_low",
            "binary_sensor.windows_recommended",
        ),
        services=("force_reclassify", "resend_briefing"),
    ),
    "occupancy": FeatureGuide(
        title="Away, vacation and guest modes",
        summary="With home/away, vacation and guest toggles Climate Advisor uses the away range while nobody is home, "
        "the vacation range on vacation, and the comfort range for guests.",
        needs=("On/off entities that follow who is home, such as a person group or a helper toggle.",),
        steps=(
            GuideStep(
                (
                    "home_toggle_entity",
                    "home_toggle_invert",
                    "vacation_toggle_entity",
                    "vacation_toggle_invert",
                    "guest_toggle_entity",
                    "guest_toggle_invert",
                    "welcome_home_debounce_seconds",
                )
            ),
            # Issue #1985: a thermostat set to Off while nobody is home is held at the safe temperatures when no other
            # thermostat can do the job, so the form asks for both safe temperatures first.
            GuideStep(
                ("away_strategy_main", "away_strategy_second"),
                note="Optional. A thermostat set to Off is held at the lowest and highest safe temperatures "
                "(Temperature Setpoints); left blank, the Vacation temperatures are used instead. An open door or "
                "window still turns heating off, even below the lowest safe temperature.",
            ),
        ),
        doc="docs/configuration-options.md#occupancy",
        aliases=("away mode", "home", "vacation", "guest", "occupancy", "presence"),
        entities=("sensor.occupancy_mode",),
    ),
    "doors_windows": FeatureGuide(
        title="Pause when a door or window is open",
        summary="When a door or window stays open past its delay, heating and cooling pause, and resume when it "
        "closes.",
        needs=("Door and window sensors (binary sensors) in Home Assistant.",),
        steps=(GuideStep(("door_window_sensors", "sensor_polarity_inverted", "sensor_debounce_seconds")),),
        doc="docs/configuration-options.md#sensors--fan",
        aliases=("door", "window", "contact sensor", "open window pause"),
        entities=("sensor.contact_status",),
    ),
    "manual_changes": FeatureGuide(
        title="When you change the thermostat yourself",
        summary="A change you make at the thermostat is left alone for a while before Climate Advisor goes back to "
        "its plan, and Climate Advisor waits between its own changes.",
        steps=(GuideStep(("manual_grace_seconds", "override_confirm_seconds", "automation_grace_seconds")),),
        doc="docs/configuration-options.md#sensors--fan",
        aliases=("manual change", "override", "grace period", "cooldown"),
    ),
    "whole_house_fan": FeatureGuide(
        title="Whole-house fan",
        summary="When the outside air can cool the house, Climate Advisor runs a whole-house fan instead of the AC. It "
        "never runs the fan with every door and window closed, or together with the heating or AC.",
        needs=(
            "A whole-house fan Home Assistant can switch (a fan or switch entity, or an on/off helper your own "
            "automation follows).",
            "At least one door or window sensor.",
        ),
        steps=(
            GuideStep(("door_window_sensors",), "Add the door and window sensors first: the fan needs one open."),
            GuideStep(
                (
                    "fan_mode",
                    "fan_entity",
                    "fan_state_entity",
                    "fan_state_feedback",
                    "nat_vent_soft_start_enabled",
                    "fan_min_runtime_per_hour",
                ),
                "Choose the whole-house fan as the fan control mode, then the fan: a fan, a switch or an on/off "
                "helper that your own automation follows to run the fan.",
            ),
            GuideStep(("fan_remote_entity",), "Optional: the fan's RF remote (QuietCool with the matching firmware)."),
            GuideStep(
                note="Optional: the zone's Whole-house fan recommended sensor is on while Climate Advisor would run "
                "the fan now, with the reason when it would not, also with the Automation switch off. Use it in your "
                "own automation to run a fan Climate Advisor cannot switch."
            ),
        ),
        doc="README.md#whole-house-fans",
        aliases=(
            "whole house fan",
            "whf",
            "quietcool",
            "attic fan",
            "natural ventilation",
            "fan",
            "whole-house fan recommended",
        ),
        entities=("sensor.fan_status", "binary_sensor.whole_house_fan_recommended"),
    ),
    "hvac_fan": FeatureGuide(
        title="HVAC fan (the thermostat's blower)",
        summary="Climate Advisor runs the thermostat's own fan to move air when that helps, and for a minimum time "
        "each hour if you ask for it.",
        needs=("A thermostat that lists fan modes such as on and auto.",),
        steps=(
            GuideStep(
                ("fan_mode", "hvac_fan_restrict_mode", "fan_min_runtime_per_hour"),
                "Choose the HVAC fan as the fan control mode.",
            ),
        ),
        doc="docs/configuration-options.md#sensors--fan",
        aliases=("hvac fan", "thermostat fan", "blower", "circulation", "fan minimum runtime"),
        entities=("sensor.fan_status",),
    ),
    "humid_air_guard": FeatureGuide(
        title="Humid-Air Guard",
        summary="Keeps humid outdoor air out: while the outdoor dew point is high, the whole-house fan, the blower and "
        "window cooling do not start for outdoor air.",
        needs=("An outdoor humidity reading: a sensor, or a weather service that gives humidity.",),
        steps=(
            GuideStep(("outdoor_humidity_entity", "indoor_humidity_entity"), "Optional: humidity sensors."),
            GuideStep(("humid_air_guard_enabled", "humid_air_guard_ceiling_f")),
        ),
        doc="docs/configuration-options.md#sensors--fan",
        aliases=("humid air", "humidity", "dew point", "muggy"),
    ),
    "outdoor_air": FeatureGuide(
        title="Outdoor air not suitable (air quality, pollen, smoke)",
        summary="While an on/off entity you choose is on, Climate Advisor does not suggest opening windows and does "
        "not use outdoor air (fan or window cooling).",
        needs=(
            "An on/off entity that is on while the outdoor air is poor, for example a template binary sensor from "
            "an air-quality or pollen sensor.",
        ),
        steps=(GuideStep(("outdoor_air_block_entity",)),),
        doc="docs/configuration-options.md#outdoor-air-not-suitable-issue-1867",
        aliases=("outdoor air", "air quality", "pollen", "smoke", "wildfire"),
    ),
    "ventilator": FeatureGuide(
        title="Ventilator (ERV or HRV)",
        summary="Climate Advisor learns what your ventilator does to the house and turns on an entity when bringing "
        "outdoor air in would save heating or cooling. It never switches the ventilator itself.",
        needs=(
            "An entity that is on while the ventilator runs; optionally its bypass (fresh-air) and level entities.",
        ),
        steps=(GuideStep(("ventilation_entity", "ventilation_outdoor_air_entity", "ventilation_level_entity")),),
        doc="docs/configuration-options.md#mechanical-ventilation-ervhrv-issue-1914",
        aliases=("ventilator", "erv", "hrv", "mechanical ventilation", "heat recovery", "bypass"),
        entities=("binary_sensor.ventilation_recommended",),
    ),
    "fireplace": FeatureGuide(
        title="Fireplace or wood stove",
        summary="While the fire burns and someone is home, cooling and Climate Advisor's fans wait, the furnace blower "
        "can spread the fire's heat, and heating can hold at your away range. When everyone leaves it can turn the "
        "fireplace off.",
        needs=(
            "An entity that is on while the fire burns: the fireplace's smart switch, a helper toggle you switch, or a "
            "template binary sensor you build (for example from a smart plug's power or a temperature sensor near "
            "the fire).",
        ),
        steps=(
            GuideStep(("fireplace_entity",), "Choose the on/off signal of the fire."),
            GuideStep(
                ("fireplace_room_sensor",),
                "Optional: a temperature sensor in the fireplace room, so the blower can spread the fire's heat.",
            ),
            GuideStep(
                ("fireplace_heat_hold", "fireplace_blower_circulation", "fireplace_off_when_away"),
                "Choose what happens while the fire burns.",
            ),
            GuideStep(
                ("room_fireplace",),
                "Optional, for a zone with rooms: mark the room the fireplace is in, so it stops steering while the "
                "fire burns.",
            ),
            GuideStep(("push_fireplace", "email_fireplace"), "Optional: the fireplace notices."),
        ),
        doc="docs/configuration-options.md#fireplace-or-wood-stove-issue-1545",
        aliases=("fireplace", "wood stove", "stove", "fire", "fire room"),
    ),
    "rooms": FeatureGuide(
        title="Rooms: a sensor and a target per room",
        summary="Add a temperature sensor per room (up to 10 per zone). Each room gets its own target and comfort "
        "sensors; empty rooms are left alone unless they drift too far.",
        needs=("A temperature sensor in each room, other than the zone's main and outdoor sensors.",),
        steps=(
            GuideStep(
                ("room_name", "room_sensor", "room_target_offset", "room_priority", "room_in_use"),
                "Add a room (Rooms > Add a room) and set its own target.",
            ),
            GuideStep(("room_idle_margin_f",), "Optional: Room settings, for all of the zone's rooms."),
            GuideStep(note="Saving rooms asks for a reload; the room sensors appear after it."),
        ),
        doc="docs/configuration-options.md#rooms",
        aliases=("rooms", "room sensor", "room target", "empty room", "in use", "multiple rooms"),
        entities=("sensor.room_comfort_demand", "sensor.room_comfort_delta"),
    ),
    "room_steering": FeatureGuide(
        title="Rooms that steer the thermostat",
        summary="A room set to steer makes Climate Advisor nudge the thermostat until that room is comfortable, "
        "always, on a schedule, at night or while it is in use. Steering entities let your own automations move "
        "dampers or vents.",
        needs=("Rooms with their own temperature sensors (see the rooms feature).",),
        steps=(
            GuideStep(
                (
                    "room_drives",
                    "room_when",
                    "room_schedule_start",
                    "room_schedule_end",
                    "room_in_use",
                    "room_priority",
                ),
                "Edit a room and choose what it steers and when.",
            ),
            GuideStep(note="Reload when asked; the steering entities appear for a zone with a steering room."),
        ),
        doc="docs/configuration-options.md#rooms-that-steer-the-thermostat-issue-1353",
        aliases=("room steering", "steer", "steers the thermostat", "damper", "vent"),
        entities=(
            "binary_sensor.steering_heat_demand",
            "binary_sensor.steering_cool_demand",
            "binary_sensor.steering_active",
            "sensor.steering_priority",
            "sensor.steering_comfort_target",
        ),
    ),
    "blower_balancing": FeatureGuide(
        title="Blower balancing: even out the rooms with the furnace blower",
        summary="On forced-air systems Climate Advisor learns, mostly while you are away, whether running the blower "
        "alone brings the rooms together, then runs it when they drift apart.",
        needs=("Rooms, and forced-air heating or cooling whose thermostat lists fan modes such as on and auto.",),
        steps=(
            GuideStep(
                (
                    "blower_balance_learning",
                    "blower_balance_runs",
                    "blower_balance_start_spread_f",
                    "blower_trials_when_home",
                ),
                "Rooms > Room settings.",
            ),
            GuideStep(("room_balance", "room_balance_entity"), "Optional, per room: leave a room out of balancing."),
        ),
        doc="docs/configuration-options.md#room-settings-issue-1587",
        aliases=("blower balancing", "balance rooms", "even out rooms", "blower"),
        entities=("binary_sensor.blower_would_help_balance",),
    ),
    "rooms_card": FeatureGuide(
        title="Rooms card and room report",
        summary="The Rooms card shows each room's last 24 hours against its target, which rooms steered and which "
        "register to open or close first. It is on the Analysis tab and can be added to any dashboard.",
        needs=("Rooms (see the rooms feature).",),
        steps=(
            GuideStep(note="On the Climate Advisor dashboard, open the Analysis tab."),
            GuideStep(
                note="On any dashboard: edit it, choose Add card, pick Climate Advisor rooms and choose the zone (in "
                "YAML: type custom:climate-advisor-rooms-card with the zone's entry_id)."
            ),
            GuideStep(note="Scripts can read the same data with the get_rooms service."),
        ),
        doc="README.md#rooms-card-for-any-dashboard",
        aliases=("rooms card", "dashboard card", "register advice", "registers", "get rooms"),
        services=("get_rooms",),
    ),
    "schedule_card": FeatureGuide(
        title="Schedule calendar and card",
        summary="The next 7 days as a calendar: when each comfort period applies, its temperatures, and each night. It "
        "is on the Status tab, in the Next 24 hours card, and can be added to any dashboard. It is read-only.",
        needs=("A comfort period or awake hours that follow a Home Assistant schedule.",),
        steps=(
            GuideStep(note="On the Climate Advisor dashboard: Status tab, Next 24 hours card, choose Day or Week."),
            GuideStep(
                note="On any dashboard: edit it, choose Add card, pick Climate Advisor schedule and choose the zone "
                "(in YAML: type custom:climate-advisor-schedule-card with the zone's entry_id)."
            ),
            GuideStep(note="Change the times in the schedule itself: Settings > Devices & services > Helpers."),
            GuideStep(note="Scripts can read the same data with the get_schedule_week service."),
        ),
        doc="README.md#schedule-card-for-any-dashboard",
        aliases=("schedule card", "schedule calendar", "calendar", "week view", "next 7 days"),
        services=("get_schedule_week",),
    ),
    "bedroom_sensor": FeatureGuide(
        title="Bedroom sensor at night",
        summary="During the sleep schedule Climate Advisor keeps the bedroom, not the thermostat's spot, in the sleep "
        "range, nudging the thermostat a few degrees at most. The bedroom also shows as a room that steers at night.",
        needs=("A temperature sensor in the bedroom.",),
        steps=(
            GuideStep(("sleep_indoor_temp_entity", "sleep_indoor_humidity_entity")),
            GuideStep(("sleep_time", "wake_time"), "The sleep schedule decides when it applies."),
        ),
        doc="README.md#bedroom-sensor-at-night",
        aliases=("bedroom sensor", "sleep sensor", "bedroom", "night"),
    ),
    "temperature_sources": FeatureGuide(
        title="Indoor and outdoor temperature sources",
        summary="Climate Advisor reads the indoor temperature from the thermostat or a sensor you choose, and the "
        "outdoor temperature from the weather service or a sensor.",
        steps=(
            GuideStep(
                (
                    "indoor_temp_source",
                    "indoor_temp_entity",
                    "outdoor_temp_source",
                    "outdoor_temp_entity",
                    "indoor_humidity_entity",
                    "outdoor_humidity_entity",
                    "thermostat_companion_sensor",
                    "thermostat_recalibration_guard",
                )
            ),
        ),
        doc="docs/configuration-options.md#temperature-sources",
        aliases=("indoor sensor", "outdoor sensor", "temperature source", "indoor temperature", "outdoor temperature"),
        entities=("sensor.indoor_temp", "sensor.outdoor_temp"),
    ),
    "main_sensor_away": FeatureGuide(
        title="Main sensor away from the thermostat",
        summary="When the zone's main indoor sensor is not the thermostat's own, Climate Advisor adjusts the "
        "thermostat through the day until that sensor is in the comfort range.",
        needs=("An indoor temperature sensor (or an averaging helper) that is not the thermostat's own.",),
        steps=(GuideStep(("indoor_temp_source", "indoor_temp_entity", "main_sensor_location")),),
        doc="docs/configuration-options.md#main-sensor-location-issue-1838",
        aliases=("main sensor", "remote sensor", "sensor location", "averaging sensor"),
    ),
    "two_thermostats": FeatureGuide(
        title="Two thermostats in one zone",
        summary="Add a second thermostat, for example a heat pump next to a boiler. The Heat source entity (main, "
        "second or both) chooses which one heats; each job goes to a thermostat that can do it.",
        needs=("A second thermostat in Home Assistant for the same area.",),
        steps=(
            GuideStep(("second_climate_entity", "second_heating_system", "heat_source")),
            GuideStep(("second_main_sensor_location",), "Optional, with a main sensor away from the thermostats."),
            GuideStep(
                (
                    "backup_takeover",
                    "backup_takeover_delay_seconds",
                    "backup_takeover_margin_f",
                    "switch_back_delay_seconds",
                ),
                "Optional: what happens when the thermostat in use stops responding.",
            ),
        ),
        doc="docs/configuration-options.md#two-thermostats-in-one-zone-the-heat-source-selector-issue-1546",
        aliases=("two thermostats", "second thermostat", "extra thermostat", "heat source", "heat pump", "boiler"),
        entities=("select.heat_source",),
    ),
    "linked_zones": FeatureGuide(
        title="Linked zones",
        summary="A room with its own heating or cooling, inside a home another zone also serves, keeps its own zone "
        "and is linked to that main zone. It learns its own device apart from the main zone's warmth, and can use the "
        "main zone's home/away and high-cost hours.",
        needs=(
            "Two Climate Advisor zones: the main one, and one for the room with its own thermostat and temperature.",
        ),
        steps=(
            GuideStep(
                ("linked_main_zone",),
                "On the room's zone (not the main one), open Linked Zones and choose the main zone. Up to 5 rooms per "
                "main zone; a room cannot be a main zone itself.",
            ),
            GuideStep(
                ("linked_follow_occupancy", "linked_follow_high_cost"),
                "Choose whether the room uses the main zone's home/away toggles and high-cost hours. Both start on.",
            ),
            GuideStep(
                ("linked_heating_order", "linked_cooling_order"),
                "Choose who heats and who cools first: Together, This room first or Main zone first. The one that "
                "waits stays a little cooler or warmer than its target, and joins in after an hour if it still needs "
                "to. Also selectors on the room's device.",
            ),
            GuideStep(
                ("linked_house_heating",),
                "On the main zone, House Heating decides for the whole house: Each zone by its own order, Main zone "
                "heats the house, or Rooms heat themselves. With Rooms heat themselves, spaces without their own "
                "heater get cooler, and the main equipment still starts at its lowest safe temperature. Also a "
                "selector on the main zone's device, so an automation can switch it, for example when electricity is "
                "cheap.",
            ),
            GuideStep(
                ("backup_takeover", "backup_takeover_delay_seconds"),
                "On the same page: what happens when the chosen equipment stops responding. One room's device that "
                "is offline is enough for the main zone to heat the whole house.",
            ),
        ),
        entities=("select.linked_house_heating", "select.linked_heating_order", "select.linked_cooling_order"),
        doc="docs/configuration-options.md#linked-zones",
        aliases=(
            "house heating",
            "what heats the house",
            "which zone heats first",
            "which zone cools first",
            "heating order",
            "cooling order",
            "linked zone",
            "link zones",
            "link a room to a zone",
            "main zone",
            "subzone",
            "room with its own heater",
            "room with its own heat pump",
            "room with its own mini split",
        ),
    ),
    "comfort_periods": FeatureGuide(
        title="Comfort periods",
        summary="Other comfort temperatures at set times of the day or week, taken from a schedule helper.",
        needs=("A schedule helper in Home Assistant (Settings > Devices & services > Helpers), or any on/off entity.",),
        steps=(
            GuideStep(
                ("period_name", "period_entity", "period_heat", "period_cool"),
                "Add a period (Comfort periods > Add), up to 5, with the temperatures to use while its schedule is on.",
            ),
            GuideStep(("period_position",), "Optional: when two are on, the first in the list applies."),
        ),
        doc="docs/configuration-options.md#comfort-periods",
        aliases=(
            "comfort period",
            "weekly schedule",
            "temperature schedule",
            "different temperatures during the day",
            "weekday and weekend temperatures",
        ),
    ),
    "time_of_use": FeatureGuide(
        title="Time-of-use electricity rates",
        summary="Add your high-rate periods; Climate Advisor pre-heats or pre-cools before each one, using how fast "
        "your house heats and cools, so less heating or cooling runs during it.",
        needs=("The days and times of your high-rate periods.",),
        steps=(
            GuideStep(
                ("name", "days", "start", "end", "applies_to", "condition_entity", "preheat_max", "precool_min"),
                "Add a schedule (TOU Scheduler > Add) per high-rate period, up to 5. Optional, per schedule: how far "
                "its pre-heat or pre-cool may go.",
            ),
            GuideStep(
                ("during_period", "lower_by_f"),
                "Optional, per schedule: what happens during the period (Normal, Lower by an amount, or Off).",
            ),
            GuideStep(("default_tou_lead_minutes",), "Optional: how long before a period to start."),
        ),
        doc="docs/configuration-options.md#tou-scheduler",
        aliases=("time of use", "tou", "peak hours", "electricity rate", "pre-cool", "pre-heat"),
    ),
    "notifications": FeatureGuide(
        title="Notifications",
        summary="Climate Advisor can push and email the daily briefing and notices (a paused system, a missing "
        "entity, the fireplace, ...); each notice has its own switch.",
        needs=("A notify service, such as your phone's mobile app.",),
        steps=(GuideStep(("notify_service",)), GuideStep(_NOTIFY_SWITCHES)),
        doc="docs/configuration-options.md#every-notice-and-its-switch-issue-1881",
        aliases=("notifications", "notify", "push", "email", "alerts"),
    ),
    "automation_switch": FeatureGuide(
        title="Automation switch (observe-only) and what Climate Advisor is doing",
        summary="Turn the zone's Automation switch off and Climate Advisor keeps planning and reporting without "
        "sending commands; it also stops notifications except fireplace and safety notices.",
        steps=(
            GuideStep(note="Use the zone's Automation switch."),
            GuideStep(note="The status sensors say what it does now, what it does next and the last change."),
        ),
        doc="README.md#entities",
        aliases=("observe only", "automation switch", "turn off", "pause climate advisor", "status", "comfort score"),
        entities=(
            "switch.automation_enabled",
            "sensor.automation_status",
            "sensor.next_automation_action",
            "sensor.next_automation_time",
            "sensor.last_action_time",
            "sensor.last_action_reason",
            "sensor.compliance_score",
        ),
    ),
    "learning": FeatureGuide(
        title="Learning and suggestions",
        summary="Climate Advisor learns how fast your house heats, cools and loses heat, and after about two weeks "
        "offers suggestions on the Analysis tab. The Thermal learning switch pauses the learning.",
        steps=(
            GuideStep(("learning_enabled", "adaptive_setback_enabled", "weather_bias_enabled", "max_setback_depth_f")),
        ),
        doc="docs/configuration-options.md#learning--behavior",
        aliases=("learning", "suggestions", "thermal learning", "thermal model", "reset learning"),
        entities=("switch.thermal_learning",),
        services=("respond_to_suggestion", "reset_learning_data"),
    ),
    "prediction_engines": FeatureGuide(
        title="Prediction engines",
        summary="The engine that plans the zone: the standard model, the radiator / underfloor model or the older v3. "
        "A comparison engine only draws a second line on the chart. Radiant overshoot control (early test, off by "
        "default) lowers the thermostat a little so stored heat does not overshoot your temperature.",
        needs=("For Radiant overshoot control: Heating system set to radiators, underfloor or Single room heater.",),
        steps=(
            GuideStep(("primary_engine", "shadow_engine")),
            # Issue #1956: the radiator / underfloor model's alpha actions (any engine; radiators or underfloor only)
            GuideStep(
                ("heating_system",),
                "Optional, early test of Radiant overshoot control: Heating system must be radiators, underfloor or "
                "Single room heater; "
                "on other heating it does nothing.",
            ),
            GuideStep(
                ("emitter_overshoot_control",),
                "Turn on Radiant overshoot control. It also starts the bedtime setback a little early. While it acts, "
                "Target Temperature, Heat Threshold and the heating group demand show the lowered value with a "
                "coast_adjusted attribute, also with the Automation switch off, so your own automation can follow it. "
                "The Status tab says when it acts.",
            ),
        ),
        doc="README.md#prediction-engines",
        aliases=(
            "prediction engine",
            "engine",
            "model",
            "radiator model",
            "underfloor",
            "radiant overshoot",
            "radiant overshoot control",
            "radiator overshoot",
            "stored heat",
        ),
    ),
    "heating_demand": FeatureGuide(
        title="Heating demand (0-100 %) for heating that turns up and down",
        summary="A sensor that says how much of its full output the heating should give now to hold the temperature in "
        "force. Your own automation can map it to a water temperature, a valve opening or a stage. It is information "
        "only, learns by itself and is empty until it is accurate enough.",
        needs=("Heating Climate Advisor has watched for a few heating days.",),
        steps=(
            # Issue #1987 (alpha): a device that adjusts its power
            GuideStep(
                ("heating_output_entity",),
                "Optional, early test: for a boiler or heat pump that adjusts its power, choose the entity that reads "
                "its output from 0 to 100, so the learning does not count every heating minute as full power. "
                "Without it the sensor may stay empty.",
            ),
            GuideStep(
                note="Wait until the zone's Heating demand sensor shows a number; its reason attribute says what "
                "is still missing."
            ),
            GuideStep(note="Use it in your own automation, and keep your device's own lowest and highest settings."),
        ),
        doc="docs/configuration-options.md#heating-demand-issue-1987",
        aliases=(
            "heating demand",
            "heating output",
            "modulating",
            "heat pump output",
            "flow temperature",
            "water temperature",
            "valve",
        ),
        entities=("sensor.heating_demand",),
    ),
    "comfort_tuning": FeatureGuide(
        title="Fine-tuning heating and cooling",
        summary="Advanced tolerances: how far past a comfort edge the house may go before switching between heating "
        "and cooling, how often it may switch, savings over comfort, and drying the air on muggy days.",
        steps=(
            GuideStep(
                (
                    "comfort_deadband_hot_f",
                    "comfort_deadband_warm_f",
                    "comfort_deadband_mild_f",
                    "comfort_deadband_cool_f",
                    "comfort_deadband_cold_f",
                    "comfort_family_recency_window_min",
                    "comfort_mode_switch_min_interval_s",
                    "aggressive_savings",
                    "humid_overcool_enabled",
                )
            ),
        ),
        doc="docs/configuration-options.md#learning--behavior",
        aliases=("overshoot", "tolerance", "deadband", "savings", "humid overcool", "heat cool switch"),
    ),
    "cost_estimate": FeatureGuide(
        title="Daily energy cost estimate",
        summary="A rough daily cost of heating and cooling from your energy rate and your system's power.",
        steps=(GuideStep(("energy_rate", "heat_power_kw", "cool_power_kw")),),
        doc="docs/configuration-options.md#learning--behavior",
        aliases=("cost", "energy cost", "energy rate", "price"),
    ),
    "ai_investigator": FeatureGuide(
        title="AI Investigator",
        summary="The AI Investigator reads what Climate Advisor did and why and writes a report, through the AI "
        "provider you set up in Home Assistant. AI settings apply to every zone.",
        needs=("An AI provider in Home Assistant with an AI Task entity.",),
        steps=(
            GuideStep(
                (
                    "ai_enabled",
                    "ai_task_entity",
                    "ai_investigator_enabled",
                    "ai_auto_requests_per_day",
                    "ai_manual_requests_per_day",
                    "ai_investigator_requests_per_day",
                )
            ),
        ),
        doc="docs/configuration-options.md#ai-settings",
        aliases=("ai", "investigator", "ai report", "ai task", "artificial intelligence"),
        entities=("sensor.ai_status",),
    ),
    "github": FeatureGuide(
        title="Reporting a problem to GitHub",
        summary="With a GitHub token, a report from the dashboard can be submitted as a GitHub issue when you press "
        "the button.",
        needs=("A GitHub personal access token that may create issues in the repository.",),
        steps=(GuideStep(("github_token", "github_repo")),),
        doc="docs/configuration-options.md#github-integration",
        aliases=("github", "report a problem", "issue", "bug report"),
    ),
    "troubleshooting": FeatureGuide(
        title="Troubleshooting",
        summary="Check the setup, look at the Repairs notices, and write a diagnostic snapshot to the Home Assistant "
        "log for a bug report.",
        steps=(
            GuideStep(note="Ask the assistant to check the setup (climate_advisor__check_setup)."),
            GuideStep(note="Run the dump_diagnostics service to write a snapshot to the Home Assistant log."),
        ),
        doc="README.md#troubleshooting",
        aliases=("troubleshooting", "diagnostics", "not working", "problem", "debug"),
        services=("dump_diagnostics",),
    ),
}
# Settings, services and entities no guide covers, each with the reason. Keep these empty unless truly needed.
GUIDE_EXCLUDED_SETTINGS: Final[dict[str, str]] = {}
GUIDE_EXCLUDED_SERVICES: Final[dict[str, str]] = {}
GUIDE_EXCLUDED_ENTITIES: Final[dict[str, str]] = {}
# The most a guide's summary may say (the long form lives in the doc it links).
GUIDE_SUMMARY_MAX: Final = 300


def guides_for_setting(key: str) -> list[str]:
    """The guides whose steps name ``key``, the most specific (fewest settings) first."""
    found = [(len(g.settings), i, gid) for i, (gid, g) in enumerate(FEATURE_GUIDES.items()) if key in g.settings]
    return [gid for _n, _i, gid in sorted(found)]


def list_guides() -> list[dict[str, str]]:
    """Every feature guide as ``{"feature": id, "title": title}``."""
    return [{"feature": gid, "title": g.title} for gid, g in FEATURE_GUIDES.items()]


# What Climate Advisor does, in a few sentences: explain_setting's answer without a setting carries it, so "What does
# Climate Advisor do?" is answered from Climate Advisor's own words (the README's "What it does", shortened).
ABOUT: Final[tuple[str, ...]] = (
    "Climate Advisor runs your thermostat from the weather forecast, your daily schedule, occupancy and your door "
    "and window sensors.",
    "Each morning it classifies the day (hot, warm, mild, cool or cold), plans it and sends a short briefing: what it "
    "will do and what you can do, such as opening the windows.",
    "It keeps the house in your comfort range, with away, sleep and vacation ranges, and leaves a change you make at "
    "the thermostat alone for a while.",
    "It pauses heating and cooling while a door or window is open, and uses outdoor air (a whole-house fan or the "
    "thermostat's fan) instead of the AC when that helps.",
    "It learns how your house heats and cools, times pre-heating, pre-cooling and setbacks from that, and offers "
    "suggestions.",
    "Optional features: rooms with their own targets that can steer the thermostat, a fireplace, a ventilator, two "
    "thermostats, time-of-use rates and more; the features list names them all.",
)


def _any_set(*keys: str) -> Callable[[Mapping[str, Any]], bool]:
    """A feature is in use when any of these settings holds a value."""
    return lambda config: any(config.get(key) not in (None, "", [], {}) for key in keys)


# check_setup's "what have I not configured" answer: each optional feature (a FEATURE_GUIDES id) and when a zone uses
# it, read from its saved settings. A feature every zone has (the thermostat, temperatures, learning) is not listed.
OPTIONAL_FEATURES: Final[dict[str, Callable[[Mapping[str, Any]], bool]]] = {
    "occupancy": _any_set("home_toggle_entity", "vacation_toggle_entity", "guest_toggle_entity"),
    "doors_windows": _any_set("door_window_sensors"),
    "whole_house_fan": lambda config: config.get("fan_mode") in ("whole_house_fan", "both"),
    "outdoor_air": _any_set("outdoor_air_block_entity"),
    "ventilator": _any_set("ventilation_entity", "ventilation_outdoor_air_entity"),
    "fireplace": _any_set("fireplace_entity"),
    "rooms": lambda config: bool(rooms.stored_rooms(config)),
    "room_steering": lambda config: room_steering.uses_room_steering(rooms.stored_rooms(config)),
    "bedroom_sensor": _any_set("sleep_indoor_temp_entity"),
    "two_thermostats": _any_set("second_climate_entity"),
    "comfort_periods": _any_set("comfort_periods"),
    "time_of_use": _any_set("schedules"),
    "cost_estimate": lambda config: config.get("energy_rate") not in (None, "", 0),
}


def features_not_set_up(config: Mapping[str, Any]) -> list[dict[str, str]]:
    """The optional features a zone does not use, each with its guide's title and what it would add (its summary)."""
    return [
        {"feature": gid, "title": FEATURE_GUIDES[gid].title, "what_it_adds": FEATURE_GUIDES[gid].summary}
        for gid, in_use in OPTIONAL_FEATURES.items()
        if not in_use(config)
    ]


# Words a question carries that say nothing about which setting or feature it is about.
# fmt: off
_STOP_WORDS: Final = frozenset({
    "a", "an", "and", "or", "the", "of", "in", "on", "at", "for", "to", "from", "with", "by", "do", "does", "did",
    "i", "my", "me", "we", "our", "you", "your", "how", "what", "which", "when", "where", "why", "is", "are", "be",
    "can", "could", "should", "would", "will", "set", "sets", "setting", "settings", "setup", "up", "configure",
    "configuring", "configured", "config", "climate", "advisor", "feature", "features", "option", "options", "it",
    "its", "this", "that", "there", "please", "help", "guide", "explain", "tell", "about", "get", "make", "work",
    "works", "working", "add", "adding", "turn",
})
# fmt: on


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


_STOP_STEMS: Final = frozenset(_stem(w) for w in _STOP_WORDS)


def _words(text: str) -> list[str]:
    """``text`` as lower-case words (any language), plurals folded, one-letter words dropped."""
    return [_stem(w) for w in re.findall(r"[^\W_]+", text.casefold()) if len(w) > 1]


def _query_words(query: str) -> list[str]:
    """The words of a question that name what it is about (all of them when every word is a stop word)."""
    words = _words(query)
    kept = [w for w in words if w not in _STOP_STEMS]
    return kept or words


def _word_matches(query_word: str, word: str) -> bool:
    """``query_word`` is ``word``, the start of it (3 letters or more), or a near miss of a longer word (a typo)."""
    if query_word == word or (len(query_word) >= 3 and word.startswith(query_word)):
        return True
    return len(query_word) >= 5 and len(word) >= 5 and difflib.SequenceMatcher(None, query_word, word).ratio() >= 0.8


def _covers(query: Sequence[str], vocabulary: Iterable[str]) -> bool:
    vocab = list(vocabulary)
    return all(any(_word_matches(q, v) for v in vocab) for q in query)


def find_guides(query: str) -> list[str]:
    """The feature guides ``query`` is about, best first: every word of the question must be in the guide's id, title
    or aliases; a guide one of whose names the question says in full ranks higher (said exactly, highest)."""
    words = _query_words(query)
    if not words:
        return []
    scored: list[tuple[int, int, str]] = []
    for i, (gid, guide) in enumerate(FEATURE_GUIDES.items()):
        names = [_query_words(n) for n in (gid.replace("_", " "), guide.title, *guide.aliases)]
        if not _covers(words, (w for n in names for w in n)):
            continue
        score = 0
        for name in names:
            if name and all(any(_word_matches(q, w) for q in words) for w in name):
                score = max(score, 100 if name == words else len(name))
        scored.append((-score, i, gid))
    return [gid for _s, _i, gid in sorted(scored)]


def search_settings(query: str, translations: Mapping[str, str]) -> list[str]:
    """The settings whose key or label (any language Home Assistant uses) holds every word of ``query``, the ones that
    hold the words exactly first."""
    words = _query_words(query)
    if not words:
        return []
    fields = form_fields(translations)
    scored: list[tuple[int, int, str]] = []
    for i, key in enumerate(all_setting_keys(translations)):
        labels = [f.label for f in fields.get(key, [])] + [str(CONFIG_METADATA.get(key, {}).get("label", ""))]
        vocab = set(_words(key.replace("_", " "))) | {w for label in labels for w in _words(label)}
        if _covers(words, vocab):
            scored.append((-sum(w in vocab for w in words), i, key))
    return [key for _s, _i, key in sorted(scored)]


@dataclass(frozen=True)
class Resolved:
    """What an explain_setting question is about: one ``setting``, a ``feature`` guide, several ``matches`` or
    ``none``. ``items`` holds the setting key, the guide ids (best first) or the matching keys."""

    kind: str
    items: tuple[str, ...] = ()


def resolve_query(query: str, translations: Mapping[str, str]) -> Resolved:
    """A setting named exactly (key or label) first, then a feature guide, then settings by part of their name."""
    if key := find_setting(query, translations):
        return Resolved("setting", (key,))
    if guides := find_guides(query):
        return Resolved("feature", tuple(guides))
    matches = search_settings(query, translations)
    if len(matches) == 1:
        return Resolved("setting", (matches[0],))
    if matches:
        return Resolved("matches", tuple(matches))
    return Resolved("none")


def setting_brief(key: str, translations: Mapping[str, str]) -> dict[str, str]:
    """A setting in a list: key, label, help text (or its description) and where it is changed."""
    full = explain_setting(key, translations)
    out = {"setting": key, "label": full["label"]}
    if text := full.get("help") or full.get("explanation"):
        out["help"] = str(text)
    out["where_to_change"] = full["where_to_change"]
    return out


def _entity_name(entity: str, translations: Mapping[str, str]) -> str:
    platform, _, key = entity.partition(".")
    name = translations.get(f"{DOMAIN_PREFIX}entity.{platform}.{key}.name", key)
    return name.replace("{room}", "<room>")


def guide_answer(
    guide_id: str,
    translations: Mapping[str, str],
    zones: Sequence[tuple[str, Mapping[str, Any]]] = (),
    entity_ids: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """explain_setting's answer for a feature: what it does, what it needs, the steps in order (each with its
    settings' label, help text and where to change them), its entities and services, each zone's current values and
    the doc link. ``zones`` is ``(zone name, stored settings)``; ``entity_ids`` maps a zone name to ``{<platform>.<key>:
    entity id}`` for the entities found in Home Assistant."""
    guide = FEATURE_GUIDES[guide_id]
    out: dict[str, Any] = {"feature": guide_id, "title": guide.title, "what_it_does": guide.summary}
    if guide.needs:
        out["you_need"] = list(guide.needs)
    steps: list[dict[str, Any]] = []
    for n, step in enumerate(guide.steps, 1):
        item: dict[str, Any] = {"step": n}
        if step.note:
            item["do"] = step.note
        if step.settings:
            briefs = [setting_brief(key, translations) for key in step.settings]
            item["where_to_change"] = briefs[0]["where_to_change"]
            item["settings"] = [{k: v for k, v in b.items() if k != "where_to_change"} for b in briefs]
        steps.append(item)
    out["steps"] = steps
    if guide.entities:
        entities = []
        for entity in guide.entities:
            row: dict[str, Any] = {"name": _entity_name(entity, translations), "kind": entity.partition(".")[0]}
            found = {zone: ids[entity] for zone, ids in (entity_ids or {}).items() if ids.get(entity)}
            if found:
                row["entity_id"] = found
            entities.append(row)
        out["entities"] = entities
    if guide.services:
        out["services"] = [
            {
                "service": f"climate_advisor.{name}",
                "name": translations.get(f"{DOMAIN_PREFIX}services.{name}.name", name),
                "description": translations.get(f"{DOMAIN_PREFIX}services.{name}.description", ""),
            }
            for name in guide.services
        ]
    if guide.settings and zones:
        zone_values = []
        for title, config in zones:
            values: dict[str, Any] = {}
            for key in guide.settings:
                current = current_fields(key, config, title=title)
                unit = current.get("current_unit")
                values[key] = {"value": current["current_value"], "unit": unit} if unit else current["current_value"]
            zone_values.append({"zone": title, "current_values": values})
        out["zones"] = zone_values
    out["doc"] = REPO_URL + guide.doc
    out["more"] = (
        "For one setting's full explanation, default and current value, call climate_advisor__explain_setting with its "
        "key."
    )
    return out


# --------------------------------------------------------------------------------------------------------------------
# Coverage: every repair notice and setup warning is covered by check_setup, or excluded with a reason
# --------------------------------------------------------------------------------------------------------------------

# Repair notices (issue translation keys) check_setup reports, with how. check_setup lists every open Climate Advisor
# repair notice for the zone with its translated title and text, which say what to do.
REPAIR_COVERAGE: Final[dict[str, str]] = {
    "weather_entity_not_found": "open notice listed; the weather service is also reported as missing",
    "weather_no_forecast": "open notice listed; the weather service's forecasts are also checked",
    "linked_main_removed": "open notice listed",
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
    "safety_heat_above_heat_warning": "saved setpoints re-checked (setpoint_combinations)",
    "safety_cool_below_cool_warning": "saved setpoints re-checked (setpoint_combinations)",
    "safety_heat_freeze_warning": "saved setpoints re-checked (setpoint_combinations)",
    # Issue #1985: a thermostat set to Off while nobody is home with a safe temperature blank
    "away_off_safety_heat_blank_warning": "saved setpoints and When away choices re-checked (setpoint_combinations)",
    "away_off_safety_cool_blank_warning": "saved setpoints and When away choices re-checked (setpoint_combinations)",
    "weather_no_forecast_warning": "the weather service's forecasts are checked (forecast_source)",
    "whf_no_sensors_warning": "the whole-house fan safety checks are re-run on the saved settings",
    "whf_command_only_warning": "the whole-house fan safety checks are re-run on the saved settings",
    "whf_entity_shared_zone": "the whole-house fan safety checks are re-run on the saved settings",
    "thermostat_shared_zone": "every zone's thermostat is compared",
    "room_offset_large_warning": "each saved room's target offset is re-checked (room_targets.offset_is_large)",
    "tou_preheat_limit_low": "each saved schedule's limits are re-checked (scheduler.schedule_limit_warnings)",
    "tou_precool_limit_high": "each saved schedule's limits are re-checked (scheduler.schedule_limit_warnings)",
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
    # Issue #1983: a number entity can still move a temperature past a saved limit; the band clamp then never inverts
    # a band (setpoint_combinations.clamp_to_safety), and the safety warnings above are re-checked.
    "safety_heat_not_below_cool": _BLOCKS_SAVE,
    "safety_cool_not_above_heat": _BLOCKS_SAVE,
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
    "period_heat_not_below_cool": _BLOCKS_SAVE,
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


# --------------------------------------------------------------------------------------------------------------------
# Radiator / underfloor only settings (Issue #1968): check_setup finds a setting that does nothing on this heating
# --------------------------------------------------------------------------------------------------------------------

_RADIANT_FIX = (
    "set Heating system to radiators, underfloor or Single room heater in Configure > Core Settings, if that is what "
    "heats this zone"
)


def radiant_only_setting_problems(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Settings that only act when the zone's Heating system is radiators or underfloor, turned on or chosen for a
    forced-air (or unset / unknown) zone, where they silently do nothing: Radiant overshoot control
    (``AutomationEngine.emitter_alpha_enabled``) and the radiator / underfloor model as the prediction or comparison
    engine (``prediction_engines.primary_id`` and its shadow reads fall back to the defaults)."""
    if config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) in EMITTER_HEATING_SYSTEMS:
        return []
    out: list[dict[str, Any]] = []
    if config.get(CONF_EMITTER_OVERSHOOT_CONTROL, DEFAULT_EMITTER_OVERSHOOT_CONTROL):
        out.append(
            problem(
                "setting",
                "Radiant overshoot control is on, but this zone's Heating system is not radiators, underfloor or a "
                "single room heater, so the setting does nothing here.",
                f"Either {_RADIANT_FIX}, or turn Radiant overshoot control off in Configure > Learning & Behavior.",
                setting=CONF_EMITTER_OVERSHOOT_CONTROL,
                check="emitter_overshoot_needs_radiant_heating",
            )
        )
    for key, name, instead in (
        (CONF_PRIMARY_ENGINE, "Prediction engine", "the Standard model (v4) is used instead"),
        (CONF_SHADOW_ENGINE, "Comparison engine", "no comparison runs"),
    ):
        if config.get(key) == ENGINE_EMITTER:
            out.append(
                problem(
                    "setting",
                    f"{name} is set to the {EMITTER_ENGINE_LABEL}, but this zone's Heating system is not radiators, "
                    f"underfloor or a single room heater, so {instead}.",
                    f"Either {_RADIANT_FIX}, or choose another {name} in Configure > Learning & Behavior.",
                    setting=key,
                    check="emitter_engine_needs_radiant_heating",
                )
            )
    return out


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


# --------------------------------------------------------------------------------------------------------------------
# Entity settings the entity health sweep does not watch (Issue #1943 step 5): check_setup only
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EntityCheck:
    """How check_setup checks one entity setting: how much a missing entity matters (the sweep's words: critical,
    degraded, optional) and, when it matters only sometimes, when."""

    importance: str
    relevant: Callable[[Mapping[str, Any]], bool] | None = None


def _ai_enabled(config: Mapping[str, Any]) -> bool:
    return bool(config.get("ai_enabled", DEFAULT_AI_ENABLED))


# Zone settings holding an entity that ``entity_health.ENTITY_HEALTH_REGISTRY`` does not sweep. Kept out of that
# registry on purpose: it raises dashboard banners and notifications, a user-visible change; these are reported to the
# assistant only. A blank setting is never reported (every one of them is optional).
ASSISTANT_ENTITY_CHECKS: Final[dict[str, EntityCheck]] = {
    "fireplace_entity": EntityCheck("degraded"),
    "fireplace_room_sensor": EntityCheck("degraded"),
    "second_climate_entity": EntityCheck("degraded"),
    "sleep_indoor_temp_entity": EntityCheck("degraded"),
    "sleep_indoor_humidity_entity": EntityCheck("optional"),
    "indoor_humidity_entity": EntityCheck("optional"),
    "outdoor_humidity_entity": EntityCheck("optional"),
    "ai_task_entity": EntityCheck("optional", _ai_enabled),
}
# Each room's entities (read with the Rooms form's own readers, ``ROOM_FIELD_VALUES``).
ROOM_ENTITY_CHECKS: Final[dict[str, EntityCheck]] = {
    "room_sensor": EntityCheck("degraded"),
    "room_in_use": EntityCheck("optional"),
    "room_balance_entity": EntityCheck("optional"),
}
# Form fields whose key reads like an entity but that are not one, or entity fields no check needs, with the reason.
ENTITY_CHECK_EXCLUSIONS: Final[dict[str, str]] = {
    "thermostat_companion_sensor": "a choice from a list (which of the thermostat's own sensors to read), not an "
    "entity",
}


def entity_setting_keys(translations: Mapping[str, str]) -> set[str]:
    """Form fields that hold an entity, by their name (``*_entity``, ``*_entities``, ``*_sensor``, ``*_sensors``) plus
    the room fields named otherwise."""
    pattern = re.compile(r"_(entity|entities|sensor|sensors)$")
    return {key for key in form_fields(translations) if pattern.search(key)} | {"room_in_use"}


def assistant_entity_problems(
    config: Mapping[str, Any], state_of: Callable[[str], str | None], translations: Mapping[str, str]
) -> list[dict[str, Any]]:
    """check_setup's findings for ``ASSISTANT_ENTITY_CHECKS`` and each room's ``ROOM_ENTITY_CHECKS``: an entity that
    does not exist or is unavailable, worded like the sweep's (:func:`entity_problem`), with where to change it.
    ``state_of`` gives an entity's state, None when it does not exist. Each entity is reported once."""
    fields = form_fields(translations)
    unit = str(config.get("temp_unit", "fahrenheit"))
    seen: set[str] = set()
    out: list[dict[str, Any]] = []

    def label(key: str) -> str:
        return fields[key][0].label if key in fields else key

    def check(key: str, entity_id: Any, name: str, importance: str, **extra: Any) -> None:
        if not isinstance(entity_id, str) or not entity_id or entity_id in seen:
            return
        seen.add(entity_id)
        state = state_of(entity_id)
        if state is None:
            status = "missing"
        elif state in UNAVAILABLE_STATES:
            status = "unavailable"
        else:
            return
        found = entity_problem(key, entity_id, name, importance, status)
        found.update(extra, where_to_change=where_to_change(fields.get(key, []), translations))
        out.append(found)

    for key, rule in ASSISTANT_ENTITY_CHECKS.items():
        if rule.relevant is None or rule.relevant(config):
            check(key, config.get(key), label(key), rule.importance)
    for room in rooms.stored_rooms(config):
        room_name = str(room.get("name") or room.get("id"))
        for key, rule in ROOM_ENTITY_CHECKS.items():
            value = ROOM_FIELD_VALUES[key](room, unit)
            check(key, value, f"{label(key)} of the room {room_name}", rule.importance, room=room_name)
    return out
