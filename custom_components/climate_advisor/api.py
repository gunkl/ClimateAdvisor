"""REST API views for the Climate Advisor dashboard panel."""

from __future__ import annotations

import functools
import json
import logging
import math
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers import translation
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import (
    ai_limits,
    cooldown,
    emitter_limiter,
    i18n,
    linked_group_live,
    log_capture,
    prediction_accuracy,
    room_balance,
    room_steering_live,
    status_text,
    zone_registry,
)
from .ai_skills_context import OUTDOOR_SENSOR_REASON_LABELS, build_event_timeline_table, build_event_timeline_wire
from .ai_skills_investigator import report_cut_short
from .awake_schedule_live import AwakeScheduleLive
from .briefing import briefing_display, briefing_msg_wire
from .const import (
    AI_CUT_SHORT,
    API_AI_INVESTIGATE,
    API_AI_LIMITS,
    API_AI_STATUS,
    API_AUTOMATION_STATE,
    API_BRIEFING,
    API_CANCEL_FAN_OVERRIDE,
    API_CANCEL_OVERRIDE,
    API_CHART_DATA,
    API_CONFIG,
    API_DELETE_REPORT,
    API_DIAGNOSTICS,
    API_ENGINES,
    API_EVENT_LOG,
    API_FORCE_RECLASSIFY,
    API_INVESTIGATION_REPORTS,
    API_LEARNING,
    API_NIGHT_STRATEGY,
    API_PREDICTION_ACCURACY,
    API_RESPOND_SUGGESTION,
    API_RESUME_FROM_PAUSE,
    API_ROOMS,
    API_SEND_BRIEFING,
    API_STATUS,
    API_SUBMIT_GITHUB_ISSUE,
    API_TIMELINE,
    API_TOGGLE_AUTOMATION,
    API_ZONES,
    ATTR_AUTOMATION_STATUS,
    ATTR_COMPLIANCE_SCORE,
    ATTR_CONTACT_STATUS,
    ATTR_CURRENT_SETPOINT,
    ATTR_DAY_TYPE,
    ATTR_FAN_STATUS,
    ATTR_HVAC_ACTION,
    ATTR_HVAC_FAN_STATUS,
    ATTR_HVAC_RUNTIME_TODAY,
    ATTR_INDOOR_TEMP,
    ATTR_NEXT_ACTION,
    ATTR_NEXT_AUTOMATION_ACTION,
    ATTR_NEXT_AUTOMATION_TIME,
    ATTR_TREND,
    ATTR_TREND_MAGNITUDE,
    ATTR_WHF_STATUS,
    CONF_AI_ENABLED,
    CONF_AI_INVESTIGATOR_ENABLED,
    CONF_AI_TASK_ENTITY,
    CONF_ENERGY_RATE,
    CONF_FAN_MODE,
    CONF_GITHUB_REPO,
    CONF_GITHUB_TOKEN,
    CONF_HEATING_SYSTEM,
    CONF_LINKED_HOUSE_HEATING,
    CONF_LINKED_MAIN_ZONE,
    CONFIG_METADATA,
    DEFAULT_AI_ENABLED,
    DEFAULT_AI_INVESTIGATOR_ENABLED,
    DEFAULT_HEATING_SYSTEM,
    DOMAIN,
    EVENT_LOG_CAP,
    FAN_MODE_BOTH,
    FAN_MODE_WHOLE_HOUSE,
    GITHUB_API_BASE,
    HEATING_SYSTEM_ROOM_HEATER,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    TEMP_SOURCE_WEATHER_SERVICE,
    V4_ARCHIVE_LEADS,
    VERSION,
    github_repo_api_path,
    github_repo_valid,
)
from .engine_inputs import decide, decide_sync
from .humidity_facts import humid_overcool_enabled
from .indoor_temp import settings_row_applies
from .learning import SUGGESTION_KEYS
from .linked_group import TURN_MAX_HOME_PER_DAY
from .linked_zones import main_zone_id
from .remote_offset import RemoteOffsetState, remote_offset_view_for
from .rooms import bedroom_room_id, stored_rooms
from .schedule_times import (
    CONF_WAKE_TIME,
    DEFAULT_SCHEDULE_TIMES,
    SCHEDULE_TIME_KEYS,
    normalize_schedule_time,
    saved_schedule_time,
    schedule_time,
    sleep_window_times,
)
from .status_text import code_of
from .temperature import FAHRENHEIT, UNIT_SYMBOL, display_delta, display_temp

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

# Friendly labels for the "temp_source_label" display_transform (CONFIG_METADATA
# entries for indoor_temp_source/outdoor_temp_source) — without this, the Debug/
# Settings tab showed the raw stored enum string (e.g. "climate_fallback")
# verbatim instead of an explanation of what it means. Issue #1341: the stored value is a code; the label is the
# catalog message ``settings.temp_source.<code>`` (English: the words below, pinned by a test).
_TEMP_SOURCE_LABELS = {
    TEMP_SOURCE_SENSOR: "Dedicated sensor",
    TEMP_SOURCE_INPUT_NUMBER: "input_number helper",
    TEMP_SOURCE_CLIMATE_FALLBACK: "Thermostat's built-in sensor",
    TEMP_SOURCE_WEATHER_SERVICE: "Weather service",
}


_TEMP_SOURCE_ENTITY_KEYS = {
    "outdoor_temp_source": "outdoor_temp_entity",
    "indoor_temp_source": "indoor_temp_entity",
}


def _temp_source_display(coordinator: Any, key: str, raw_source: str, label: str, config: dict) -> str:
    """Settings-tab text (English) for a temperature source; ``_temp_source_msg`` is the same text as a message."""
    msg = _temp_source_msg(coordinator, key, raw_source, config)
    return i18n.render_en(msg) if msg is not None else label


def _temp_source_msg(coordinator: Any, key: str, raw_source: str, config: dict) -> i18n.Msg | None:
    """Settings-tab message for a temperature source: the label plus WHICH sensor, and its health (Issue #1032).

    Entity id only (never a friendly name, which may contain a personal name); the frontend escapes
    the value. A sensor source that is currently falling back says so, so the Settings tab cannot
    claim a dedicated sensor is in use while the weather service actually is. A saved entity next to
    a default source (a pre-#1032 mismatch) is called out as not in use. ``None`` for a source this
    table does not know (the raw value is then shown as it is).
    """
    if raw_source not in _TEMP_SOURCE_LABELS:
        return None
    label = i18n.Code(f"settings.temp_source.{raw_source}")
    entity_key = _TEMP_SOURCE_ENTITY_KEYS.get(key)
    if entity_key is None:
        return i18n.Msg(f"settings.temp_source.{raw_source}")
    entity = config.get(entity_key)
    entity = entity if isinstance(entity, str) and entity else None
    needs_entity = raw_source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
    is_outdoor = key == "outdoor_temp_source"
    # Issue #1033: indoor mirrors outdoor; the consequence differs (indoor decisions pause, not fall back).
    consequence = i18n.Code(
        "settings.temp_source.consequence_weather" if is_outdoor else "settings.temp_source.consequence_paused"
    )
    health = getattr(coordinator, "sensor_health", None)
    reason = getattr(health, "outdoor_reason" if is_outdoor else "indoor_reason", None)
    reason = reason if isinstance(reason, str) else None

    def _reason(text: str) -> i18n.Code | str:
        # a known failure reason is a catalog word (the same ``activity.sensor_reason_*`` the timeline uses)
        return (
            i18n.Code(f"activity.sensor_reason_{text}")
            if text in OUTDOOR_SENSOR_REASON_LABELS
            else text.replace("_", " ")
        )

    if needs_entity and entity is None:
        return i18n.Msg("settings.temp_source.none_selected", label=label, consequence=consequence)
    if raw_source == TEMP_SOURCE_CLIMATE_FALLBACK and not is_outdoor and reason is not None:
        return i18n.Msg("settings.temp_source.reason", label=label, reason=_reason(reason), consequence=consequence)
    # Issue #1230 R1b: the thermostat's finer companion sensor is the indoor reading right now.
    companion_in_use = getattr(health, "companion_in_use", None)
    if raw_source == TEMP_SOURCE_CLIMATE_FALLBACK and not is_outdoor and isinstance(companion_in_use, str):
        return i18n.Msg("settings.temp_source.finer", entity=companion_in_use)
    if entity is None:
        return i18n.Msg(f"settings.temp_source.{raw_source}")
    if not needs_entity:
        return i18n.Msg("settings.temp_source.unused", label=label, entity=entity)
    if reason is not None:
        return i18n.Msg(
            "settings.temp_source.entity_reason",
            label=label,
            entity=entity,
            reason=_reason(reason),
            consequence=consequence,
        )
    return i18n.Msg("settings.temp_source.entity", label=label, entity=entity)


def _zone_param(request: web.Request) -> tuple[str | None, bool]:
    """The zone a request names, from ``?zone=`` or ``?entry_id=`` (both mean the config entry id).

    Issue #1418: the views added in 0.9.4 (prediction_accuracy, timeline, night_strategy) documented ``zone`` while
    the other 18 read only ``entry_id``, so ``chart_data?zone=<id>`` silently answered for the first zone. Every view
    now reads both through here. Returns ``(zone_id, conflict)``; ``conflict`` is True when both are given and name
    different zones — the caller must refuse rather than pick one.
    """
    query = request.query
    zone = str(query.get("zone") or "").strip() or None
    entry_id = str(query.get("entry_id") or "").strip() or None
    if zone and entry_id and zone != entry_id:
        return None, True
    return zone or entry_id, False


def _require_admin(view: HomeAssistantView, request: web.Request) -> web.Response | None:
    """Return a 403 response if the authenticated Home Assistant user is not an administrator."""
    user = request.get("hass_user")
    if user is None or not getattr(user, "is_admin", False):
        return view.json(_error_body(request.app["hass"], "admin_required"), status_code=403)
    return None


def _get_coordinator(hass: HomeAssistant, request: web.Request) -> tuple[ClimateAdvisorCoordinator | None, bool]:
    """Resolve the zone coordinator this request targets.

    Issue #796 Gap 4: previously always returned ``next(iter(entries.values()))``
    — an arbitrary "first" entry — regardless of how many zones were
    configured, meaning the entire REST/dashboard surface was blind to any
    zone beyond the first. Now reads an optional ``zone`` (or ``entry_id``) query parameter
    and resolves it via ``zone_registry.resolve_zone()``, which centralizes
    ambiguous-zone handling (Issue #885) for every one of this module's 21
    call sites: an explicit ``entry_id`` always resolves that zone; when
    absent and only one zone is loaded, single-zone behavior is unchanged;
    when absent and 2+ zones are loaded, a GET degrades to a deterministic,
    logged, Repairs-flagged guess (see "Transitional Safety Window" in
    docs/multi-zone-spec.md) but a POST refuses to guess entirely — silently
    actuating the wrong zone's HVAC control is a safety issue a display
    guess is not.

    Returns ``(coordinator, ambiguous_refused)``. Every call site must check
    ``ambiguous_refused`` and return ``_ambiguous_zone_payload(hass)`` before
    treating a ``None`` coordinator as "not loaded" — the two ``None`` causes
    require different responses.
    """
    return _resolve_request_zone(hass, request, allow_guess=(request.method != "POST"))


def _resolve_request_zone(
    hass: HomeAssistant, request: web.Request, *, allow_guess: bool
) -> tuple[ClimateAdvisorCoordinator | None, bool]:
    """``zone_registry.resolve_zone()`` for this request's ``zone``/``entry_id`` (see ``_zone_param()``).

    Conflicting ``zone`` and ``entry_id`` values are refused (``(None, True)``) like an ambiguous request: answering
    for either one could be the wrong zone.
    """
    zone_id, conflict = _zone_param(request)
    context = f"{request.method} {request.path}"  # no client address: warnings reach the AI context and issue bodies
    if conflict:
        _LOGGER.warning(
            "Climate Advisor: %s named two different zones (zone=%s, entry_id=%s) — refused. Send only one.",
            context,
            request.query.get("zone"),
            request.query.get("entry_id"),
        )
        return None, True
    return zone_registry.resolve_zone(hass, zone_id, context=context, allow_guess=allow_guess)


# The latest ``before_ts`` the chart accepts, in seconds (year 3000): beyond it ``datetime.fromtimestamp`` raises.
_MAX_CHART_TS = 32503680000.0

# Issue #1341: error code -> catalog key (one literal per key; the English lives in frontend/i18n/errors/en.json).
_ERROR_KEYS: dict[str, str] = {
    "admin_required": "errors.admin_required",
    "not_loaded": "errors.not_loaded",
    "zone_selection_required": "errors.zone_selection_required",
    "invalid_verbosity": "errors.invalid_verbosity",
    "invalid_json_body": "errors.invalid_json_body",
    "feedback_value": "errors.feedback_value",
    "suggestion_key_required": "errors.suggestion_key_required",
    "suggestion_key_unknown": "errors.suggestion_key_unknown",
    "action_or_feedback_required": "errors.action_or_feedback_required",
    "action_value": "errors.action_value",
    "engine_status_unavailable": "errors.engine_status_unavailable",
    "ai_not_enabled": "errors.ai_not_enabled",
    "investigator_not_enabled": "errors.investigator_not_enabled",
    "ai_client_unavailable": "errors.ai_client_unavailable",
    "timeline_not_ready": "errors.timeline_not_ready",
    "night_strategy_not_ready": "errors.night_strategy_not_ready",
    "invalid_json": "errors.invalid_json",
    "invalid_before_ts": "errors.invalid_before_ts",
    "too_frequent": "errors.too_frequent",
    "missing_timestamp": "errors.missing_timestamp",
    "invalid_type": "errors.invalid_type",
    "not_configured": "errors.not_configured",
    "missing_title": "errors.missing_title",
    "invalid_issue": "errors.invalid_issue",
    "network_error": "errors.network_error",
    "github_api": "errors.github_api",
    "investigation_failed": "errors.investigation_failed",
}


def _msg_fields(hass: HomeAssistant, msg: i18n.Msg, field: str = "message") -> dict[str, Any]:
    """``{field: <text in the backend language>, "<field>_msg": <wire Msg>}`` (Issue #1341, D3 "API shape").

    The prose stays in every body as before (rendered in ``hass.config.language``); the sibling is the same message as
    ``{key, params}`` so the dashboard can render it in the viewer's own language.
    """
    return {field: i18n.render(msg, i18n.hass_language(hass)), f"{field}_msg": msg.to_wire()}


def _error_body(hass: HomeAssistant, code: str, **params: Any) -> dict[str, Any]:
    """An ``{"error", "error_code", "error_msg"}`` body for a prose error (catalog ``errors``)."""
    body = _msg_fields(hass, i18n.Msg(_ERROR_KEYS[code], **params), "error")
    body["error_code"] = code
    return body


async def _json_object(request: web.Request) -> dict[str, Any] | None:
    """The request's JSON body when it is a JSON object, else ``None`` (no body, bad JSON, or a list/number/string).

    The one body parser of every view: a body that is valid JSON but not an object used to reach ``body.get(...)``
    and end as a 500. Optional-body views use ``await _json_object(request) or {}``; the others answer 400.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - any parse failure is "no usable body"
        return None
    return body if isinstance(body, dict) else None


def _too_frequent(view: HomeAssistantView, hass: HomeAssistant, wait_seconds: int) -> web.Response:
    """The 429 answer of a refused cooldown claim (``cooldown.claim``)."""
    return view.json(_error_body(hass, "too_frequent", seconds=wait_seconds), status_code=429)


def _coded_extra(hass: HomeAssistant, code: str, **params: Any) -> dict[str, Any]:
    """The siblings to add beside an ``error`` that already IS a stable code (an existing contract, kept as is).

    ``error_code`` repeats the code, ``error_msg`` is the wire message and ``error_text`` the same sentence in the
    backend language (the code itself is not a sentence).
    """
    msg = i18n.Msg(_ERROR_KEYS[code], **params)
    return {
        "error_code": code,
        "error_msg": msg.to_wire(),
        "error_text": i18n.render(msg, i18n.hass_language(hass)),
    }


def _text_fields(field: str, value: Any, lang: str | None, *, code: bool = False) -> dict[str, Any]:
    """``{field, field_msg[, field_code]}`` for a status value (Issue #1341).

    ``value`` is a ``CodedText`` (its English text, a stable code and a message) or plain text. ``lang`` is the
    language the prose is rendered in; None keeps the English text (the documented enum-like fan values).
    ``<field>_msg`` is None for plain text no catalog message describes yet.
    """
    out: dict[str, Any] = {
        field: status_text.render_text(value, lang) if (lang and value is not None) else value,
        f"{field}_msg": status_text.wire_of(value),
    }
    if code:
        out[f"{field}_code"] = code_of(value)
    return out


def _thermostat_never_reports(coordinator: Any) -> bool:
    """The coordinator's "this thermostat never reports heating/cooling" notice is up (Issue #1694: humid overcool
    then cannot act and its Status line says so). Stub-safe."""
    if not humid_overcool_enabled(getattr(coordinator, "config", None)):
        return False  # only the overcool line reads it
    getter = getattr(getattr(coordinator, "thermostat", None), "no_report_notice", None)
    if not callable(getter):
        return False
    try:
        return isinstance(getter(), dict)
    except Exception:  # noqa: BLE001 - a status read must never break the endpoint
        return False


def humid_air_view(engine: Any, unit: str, lang: str | None = None) -> dict[str, Any] | None:
    """The one humid-air Status line (Issues #1691, #1692; #1507 H1) while the guard blocks, else None.

    Read live from the engine (``fan_limits.humid_air_verdict()``, the same predicate every fan start and every
    window-advice surface asks), never re-decided here. The dashboard reads ``humid_air_guard``.
    While it blocks the window advice is always withheld (#1692: gate, card, plan step, night strategy, briefing);
    with a fan for ventilation (``fan_limits.humid_air_status_verdict()``) the line also says the fan was not started.
    ``{code, fan, outdoor_dew_point, indoor_dew_point, ceiling, text, text_msg}``; dew points in the display unit.
    """
    getter = getattr(getattr(engine, "fan_limits", None), "humid_air_verdict", None)
    if not callable(getter):
        return None
    try:
        verdict = getter()
        fan_getter = getattr(getattr(engine, "fan_limits", None), "humid_air_status_verdict", None)
        fan = bool(callable(fan_getter) and fan_getter() is not None)
    except Exception:  # noqa: BLE001 - a status read must never break the endpoint
        return None
    if verdict is None or not getattr(verdict, "blocks", False) or verdict.outdoor_dp_f is None:
        return None
    outdoor = i18n.Temp(float(verdict.outdoor_dp_f), unit, 1)
    fan_word = "yes" if fan else "no"
    if verdict.reason == "ceiling" and verdict.ceiling_f is not None:
        msg = i18n.Msg(
            "status.humid_air.blocking_ceiling",
            fan=fan_word,
            outdoor=outdoor,
            ceiling=i18n.Temp(float(verdict.ceiling_f), unit, 1),
        )
    elif verdict.indoor_dp_f is not None:
        msg = i18n.Msg(
            "status.humid_air.blocking_wetter",
            fan=fan_word,
            outdoor=outdoor,
            indoor=i18n.Temp(float(verdict.indoor_dp_f), unit, 1),
        )
    else:
        return None
    return {
        "code": verdict.reason,
        "fan": fan,
        "outdoor_dew_point": display_temp(verdict.outdoor_dp_f, unit),
        "indoor_dew_point": display_temp(verdict.indoor_dp_f, unit) if verdict.indoor_dp_f is not None else None,
        "ceiling": display_temp(verdict.ceiling_f, unit) if verdict.ceiling_f is not None else None,
        "text": i18n.render(msg, lang) if lang else i18n.render_en(msg),
        "text_msg": msg.to_wire(),
    }


def outdoor_air_view(engine: Any, lang: str | None = None) -> dict[str, Any] | None:
    """The "Outdoor air not suitable" Status line (Issue #1867) while the zone's entity is on, else None.

    Read live from the engine (``fan_limits.outdoor_air_status()``, the same read every fan start and every
    window-advice surface asks). ``fan``: a fan exists for ventilation, so the line also says no fan was started.
    The dashboard reads ``outdoor_air_block``. ``{fan, text, text_msg}``.
    """
    getter = getattr(getattr(engine, "fan_limits", None), "outdoor_air_status", None)
    if not callable(getter):
        return None
    try:
        status = getter()
    except Exception:  # noqa: BLE001 - a status read must never break the endpoint
        return None
    if not isinstance(status, dict):
        return None
    fan = bool(status.get("fan"))
    msg = i18n.Msg("status.outdoor_air.blocking", fan="yes" if fan else "no")
    return {
        "fan": fan,
        "text": i18n.render(msg, lang) if lang else i18n.render_en(msg),
        "text_msg": msg.to_wire(),
    }


def live_readings_view(coordinator: Any, unit: str) -> dict[str, Any]:
    """The Status cards' readings now, in the display unit (Issue #1870).

    The chart's last point can be 30 minutes old (rows are written every 30 minutes and on HVAC / setpoint / day-type
    changes), an hourly mean on the week and month ranges, or the end of a past window, so the cards read these instead:

    - ``indoor_sensors_now``: ``{entity_id: temp | None}``, every indoor sensor a chart row records, read under the
      chart rows' own parse / plausibility / stale rules (``ChartLive.indoor_sensors``);
    - ``indoor_sensors_meta``: those sensors named like the chart names them (``V4Live.sensors_meta``: name, role,
      role_code, role_msg, primary), so the cards are the same before and after the chart data arrives;
    - ``indoor_sensors_now_at``: when they were read (now, ISO);
    - ``weather_service_now``: the weather service's forecast for this hour (what a chart row's ``pred_outdoor`` holds).

    Pure read; never raises (a failed read leaves its part empty).
    """
    out: dict[str, Any] = {
        "indoor_sensors_now": {},
        "indoor_sensors_meta": [],
        "indoor_sensors_now_at": dt_util.utcnow().isoformat(),
        "weather_service_now": None,
    }
    try:
        readings = coordinator.chart.indoor_sensors()
        if isinstance(readings, dict):
            out["indoor_sensors_now"] = {sid: display_temp(v, unit) for sid, v in readings.items()}
            out["indoor_sensors_meta"] = list(coordinator.v4.sensors_meta(list(readings)))
    except Exception:  # noqa: BLE001 - a status read must never break the endpoint
        _LOGGER.debug("status: live indoor sensor read failed", exc_info=True)
    try:
        from .forecast_source import current_hour_temp  # noqa: PLC0415

        out["weather_service_now"] = display_temp(current_hour_temp(coordinator.weather.hourly, dt_util.now()), unit)
    except Exception:  # noqa: BLE001 - a status read must never break the endpoint
        _LOGGER.debug("status: weather service figure for this hour failed", exc_info=True)
    return out


def _ambiguous_zone_payload(hass: HomeAssistant) -> dict[str, Any]:
    """Response body for a POST request refused for ambiguous zone selection.

    Issue #885. Reuses the ``zone_selection_required``/``zones``/``zone_count``
    shape the frontend's ``ND.loadStatus()`` (nd_core.js) already parses for its own bootstrap
    zone-discovery flow (see ``ClimateAdvisorStatusView.get()`` below), plus a
    ``message`` key — the request helpers in ``frontend/nd_core.js``
    already surface ``body.message`` as the thrown error's text for any
    non-2xx response, so this renders correctly in the existing UI error paths
    (e.g. an Actions-menu call) with no frontend changes required.
    """
    zones = zone_registry.list_zones(hass)
    return {
        **_msg_fields(hass, i18n.Msg(_ERROR_KEYS["zone_selection_required"], hint="?zone=<entry_id>")),
        "zone_selection_required": True,
        "zones": zones,
        "zone_count": len(zones),
    }


def _current_hold_payload(coordinator: Any) -> dict | None:
    """``target_band.current_hold_payload()`` (Issue #1404), or None when the coordinator has none (a dict only)."""
    fn = getattr(getattr(coordinator, "target_band", None), "current_hold_payload", None)
    try:
        out = fn() if callable(fn) else None
    except Exception:  # noqa: BLE001 - a display field never breaks the status body
        _LOGGER.debug("current_hold payload unavailable", exc_info=True)
        return None
    return out if isinstance(out, dict) else None


def _away_off_warnings_payload(coordinator: Any) -> list[dict]:
    """``coordinator.away_off.warnings()`` as message wires (Issue #1985), empty when there is nothing to warn about."""
    fn = getattr(getattr(coordinator, "away_off", None), "warnings", None)
    try:
        out = fn() if callable(fn) else None
    except Exception:  # noqa: BLE001 - a display field never breaks the status body
        _LOGGER.debug("away_off_warnings payload unavailable", exc_info=True)
        return []
    return [m.to_wire() for m in out] if isinstance(out, list) else []


def _live_status_payload(owner: Any, method: str) -> dict | None:
    """``owner.<method>()`` (the coordinator or one of its parts) read live, or None when unavailable (a dict only)."""
    fn = getattr(owner, method, None)
    try:
        out = fn() if callable(fn) else None
    except Exception:  # noqa: BLE001 - a display field never breaks the status body
        _LOGGER.debug("%s payload unavailable", method, exc_info=True)
        return None
    return out if isinstance(out, dict) else None


def _steering_card_inputs(coordinator: Any) -> room_steering_live.SteeringCardInputs | None:
    """The Rooms card's steering snapshot (Issue #1903), or None (no steering room, or unavailable)."""
    try:
        return room_steering_live.steering_card_inputs(coordinator)
    except Exception:  # noqa: BLE001 - a display section never breaks the Rooms body
        _LOGGER.debug("steering card inputs unavailable", exc_info=True)
        return None


def _status_steering_payload(coordinator: Any, unit: str) -> dict | None:
    """The status payload's ``steering`` (Issue #1939): who steers the thermostat now, for the Status tab's Room
    steering card, or None when the zone has no room that can steer (the card is hidden).

    Built from the same live reads as the Rooms payload's ``steering_now`` (the steering snapshot, the engine's
    steering loop and who it says steers, the occupancy), all on the loop and cheap: no chart log is read."""
    steering = _steering_card_inputs(coordinator)
    if steering is None:
        return None
    try:
        cfg = coordinator.config if isinstance(coordinator.config, Mapping) else {}
        wake_time = normalize_schedule_time(schedule_time(cfg, CONF_WAKE_TIME, DEFAULT_SCHEDULE_TIMES[CONF_WAKE_TIME]))
        now = room_balance.steering_now(_steering_now_inputs(coordinator, steering, wake_time), unit)
        names = {str(r["id"]): str(r.get("name") or r["id"]) for r in stored_rooms(cfg)}
        return room_balance.status_steering(now, names, wake_time)
    except Exception:  # noqa: BLE001 - a display field never breaks the status body
        _LOGGER.debug("status steering unavailable", exc_info=True)
        return None


def _coast_adjusted_payload(coordinator: Any, unit: str) -> dict | None:
    """Issue #1956: ``{reason: "overshoot" | "bedtime", lowered_by (display delta), until}`` while Radiant overshoot
    control lets the stored heat coast (the overshoot limiter or the bedtime early stop), else None (the alpha off,
    nothing acting). The same reader as the Target Temperature and Heat Threshold attribute ``coast_adjusted``."""
    adj = emitter_limiter.coast_adjusted_attr(emitter_limiter.coast_view_of(coordinator))
    if adj is None:
        return None
    lowered = adj.get("lowered_by_f")
    return {
        "reason": adj.get("reason"),
        "lowered_by": display_delta(lowered, unit) if isinstance(lowered, int | float) else None,
        "until": adj.get("until"),
    }


def _thermal_learning_payload(coordinator: Any) -> dict | None:
    """``coordinator.learning_pause.status()`` (Issue #1545), read live, or None when unavailable (a dict only)."""
    return _live_status_payload(getattr(coordinator, "learning_pause", None), "status")


def _fireplace_payload(coordinator: Any) -> dict | None:
    """``coordinator.fireplace.status()`` (Issue #1545), read live, or None (no fireplace, or unavailable)."""
    return _live_status_payload(getattr(coordinator, "fireplace", None), "status")


class ClimateAdvisorStatusView(HomeAssistantView):
    """Return current system status."""

    url = API_STATUS
    name = "api:climate_advisor:status"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]

        # Issue #813: the dashboard's very first bootstrap call on a fresh
        # browser/device (no stored zone yet — see nd_core.js's
        # start-up zone discovery) has no entry_id to send, because it's the one
        # call that exists to DISCOVER what zones there are. Before this,
        # that call went straight into _get_coordinator() -> (no entry_id) ->
        # zone_registry.get_default_coordinator(), which — on a 2+-zone
        # install — silently picked an arbitrary "first" zone and logged the
        # "ambiguous zone selection" WARNING/Repairs signal. That is a real
        # guess, not just a loudly-logged one, and it happened on every
        # single genuine first visit (new browser, new device, cleared site
        # data) regardless of Issue #812's persistence fix, since persistence
        # can only help *after* a selection has been made once.
        #
        # Fix: resolve "how many zones exist" via zone_registry.list_zones()
        # — a pure, coordinator-free lookup — BEFORE ever calling
        # _get_coordinator(). When there's no entry_id AND more than one
        # zone, return a minimal zone-list-only payload instead of guessing;
        # the frontend picks a zone from it, persists the choice, and
        # immediately re-requests this same endpoint with an explicit
        # entry_id (see nd_core.js's loadStatus()). zone_registry.
        # get_default_coordinator()'s own arbitrary-pick fallback is
        # untouched and still exists for defensive/edge-case callers — this
        # just ensures the dashboard's own bootstrap path never reaches it.
        if _zone_param(request) == (None, False):
            _bootstrap_zones = zone_registry.list_zones(hass)
            if len(_bootstrap_zones) > 1:
                # Issue #1418: no zone's data is guessed here, but the request still named no zone, and the owner's
                # rule is that every such request is flagged (dashboards on a device's first visit included).
                zone_registry.flag_unscoped_request(
                    hass,
                    request=f"{request.method} {request.path}",
                    outcome="answered with the list of zones only",
                )
                return self.json(
                    {
                        "zone_selection_required": True,
                        "zones": _bootstrap_zones,
                        "zone_count": len(_bootstrap_zones),
                        "version": VERSION,
                        # Issue #1341: the dashboard's language fallback applies before a zone is chosen too.
                        "language": i18n.hass_language(hass),
                    }
                )

        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            data = coordinator.data or {}
            ae = coordinator.automation_engine
            # Issue #466: deliberately NOT read from coordinator.data (which is only refreshed
            # once per ~30-min update cycle) — this powers the ca_target_heat/cool divergence
            # check (#402/#462), whose entire purpose is comparing CA's computed target against
            # the REAL thermostat right now. Reading a stale cached setpoint here would mask
            # exactly the kind of stuck/frozen-target bug that check exists to catch.
            _climate_id = coordinator.config.get("climate_entity", "")
            _lead = getattr(ae, "climate_entity", None)  # Issue #1546: the source in use (the main one by default)
            if isinstance(_lead, str) and _lead:
                _climate_id = _lead
            climate_state = hass.states.get(_climate_id)
            hvac_mode = climate_state.state if climate_state else "unknown"

            # Set point(s): only include when HVAC is actively running. Single-setpoint modes
            # (cool/heat) expose `temperature`; the heat_cool band (Issue #249/#266) exposes
            # `target_temp_low`/`target_temp_high` instead. Attributes are already in the thermostat's
            # display unit, so they are sent as-is (matching `current_setpoint`).
            setpoint = None
            target_temp_low = None
            target_temp_high = None
            if climate_state and hvac_mode != "off":
                setpoint = climate_state.attributes.get("temperature")
                target_temp_low = climate_state.attributes.get("target_temp_low")
                target_temp_high = climate_state.attributes.get("target_temp_high")

            indoor_temp = coordinator.readings.indoor_temp()
            outdoor_temp = coordinator._last_outdoor_temp
            unit = coordinator.config.get("temp_unit", "fahrenheit")
            indoor_temp_display = display_temp(indoor_temp, unit)
            outdoor_temp_display = display_temp(outdoor_temp, unit)
            # Deliberately NOT read from coordinator.data (only refreshed once per ~30-min
            # update cycle) — same staleness class as the ca_target_heat/cool fields below,
            # and the same fix: read the live classification instead of the cached snapshot.
            # Before this, a report could show e.g. "warming 3.5°F" from a stale cycle while
            # the classifier's own current output was "stable" — see docs investigation for
            # the exact reproduction. Falls back to the coordinator.data snapshot only when no
            # classification has run yet (e.g. right after restart), matching the fallback
            # pattern already used for _ca_target_heat/_ca_target_cool just below.
            trend_direction_display = data.get(ATTR_TREND, "unknown")
            trend_magnitude_display = display_delta(data.get(ATTR_TREND_MAGNITUDE, 0), unit)

            # Issue #402: ca_target_heat/cool must reflect the sleep band during the sleep
            # window, not always the flat daytime comfort_heat/comfort_cool — otherwise the
            # single-setpoint divergence check below (and any heat_cool-mode consumer of these
            # fields) compares the real thermostat setpoint against the wrong intended value
            # all night, masking exactly the kind of stuck/frozen-target bug this issue covers.
            #
            # Issue #462: route through select_comfort_band() — the canonical resolver every
            # real setpoint-writing code path (apply_classification, handle_bedtime,
            # handle_pre_cool, handle_morning_wakeup, occupancy handlers) already uses — instead
            # of a third independent inline implementation of this branch. Deliberately NOT
            # a formula of its own: this field exists to detect
            # divergence from what the thermostat is ACTUALLY being driven to, which is
            # select_comfort_band()'s job. Routing through it also fixes a real gap the old
            # inline branch had: it ignored occupancy mode entirely, so away/vacation setback
            # was never reflected here even though the thermostat was really being held at the
            # setback band — exactly the kind of divergence this field exists to catch.
            #
            # Issue #1345: the assembly lives in current_hold.active_thresholds_for(), which the Heat /
            # Cool Threshold sensors also read, so these fields and the sensors cannot drift
            # (#402/#1080 sibling-formulation class). Before the first classification it returns
            # the shared fallback_edges_without_classification() placeholder.
            from .current_hold import active_thresholds_for  # noqa: PLC0415

            classification = coordinator.current_classification
            _thresholds = active_thresholds_for(coordinator)
            _ca_target_heat = _thresholds["heat"]
            _ca_target_cool = _thresholds["cool"]

            if classification is not None:
                trend_direction_display = classification.trend_direction
                trend_magnitude_display = display_delta(classification.trend_magnitude, unit)

            # Issue #402 follow-up: surface the WHF fan's actual on/off cycling band so the
            # Natural Vent status card can show it instead of a single static midpoint number
            # with no visible range — this was part of why "target 71°F but indoor is 69°F,
            # why is the fan still on" read as contradictory (69°F is within the 70-72°F
            # cycling band, the fan just hasn't ticked past 70°F yet).
            #
            # nat_vent_active/nat_vent_ac_assist were never included in this endpoint at all
            # (only in the Debug tab's automation_state endpoint) — the frontend's "Natural
            # Vent" status-item has been unreachable dead code since it was written, since
            # data.nat_vent_active was always undefined here.
            _nat_vent_band = coordinator.target_band.nat_vent_cycling_band()
            # Issue #903: nat_vent_cycling_band() returns internal-Fahrenheit values
            # (same as _ca_target_heat/_ca_target_cool above) — convert to display units here,
            # matching the indoor_temp_display/outdoor_temp_display pattern, since the frontend
            # renders these directly with the configured unit symbol appended.
            _nat_vent_target_display = display_temp(_nat_vent_band["nat_vent_target"], unit)
            _nat_vent_on_threshold_display = display_temp(_nat_vent_band["nat_vent_on_threshold"], unit)
            _nat_vent_off_threshold_display = display_temp(_nat_vent_band["nat_vent_off_threshold"], unit)
            _nat_vent_active = bool(ae.natural_vent.active)
            # Issue #1142 D7: AC assist no longer exists (blower ventilation holds the thermostat Off); key kept, False.
            _nat_vent_ac_assist = False

            # Issue #527: pause_suppressed_classification had the identical "documented but
            # never wired in" gap as nat_vent_active above (see KNOWN_FIXES[367] in const.py) —
            # the frontend's Status-card line reading data.pause_suppressed_classification was
            # unreachable dead code because this endpoint never included the key. Computed live
            # (not from coordinator.data) for the same freshness reason as ca_target_heat/cool.
            # The text itself now lives here (backend) instead of hardcoded in the page, so
            # the Status card's text has one source, like every other line on that card.
            _pause_suppressed_classification = (
                bool(ae.is_paused_by_door) and ae._last_classification_applied is not None
            )
            _pause_suppressed_msg = (
                i18n.Msg("status.pause_suppressed_classification") if _pause_suppressed_classification else None
            )
            _lang = i18n.hass_language(hass)
            _pause_suppressed_classification_text = (
                i18n.render(_pause_suppressed_msg, _lang) if _pause_suppressed_msg is not None else None
            )

            # Issue #480: gate on coordinator.last_update_success instead of silently
            # serving coordinator.data forever once updates start failing. HA's own
            # DataUpdateCoordinator retains the last successful snapshot indefinitely
            # after a failure — that's the correct behavior for entity state (avoids
            # flapping to unknown), but this status endpoint was reading that frozen
            # snapshot with zero indication anything was wrong. Same failure shape as
            # the ca_target_heat/cool staleness Issue #466 fixed above, applied to the
            # coordinator's overall health rather than those two fields specifically.
            _coordinator_healthy = bool(coordinator.last_update_success)
            # Issue #1194 (d): the remote-sensor outer loop, described once (comfort target vs the commanded setpoint,
            # the signed offset, the loop state, the sentence). Read live from the engine, never re-decided here.
            _remote_offset = remote_offset_view_for(
                ae, unit, _lang, no_hvac_action=_thermostat_never_reports(coordinator)
            )
            _zones = zone_registry.list_zones(hass)
            _status_payload = {
                "version": VERSION,
                # Issue #1341: the backend language (hass.config.language resolved to a shipped one); the
                # dashboard's third fallback after ?lang= and the parent frame's hass.language.
                "language": i18n.hass_language(hass),
                "day_type": data.get(ATTR_DAY_TYPE, "unknown"),
                "trend_direction": trend_direction_display,
                "trend_magnitude": trend_magnitude_display,
                "hvac_mode": hvac_mode,
                ATTR_HVAC_ACTION: data.get(ATTR_HVAC_ACTION, ""),
                ATTR_HVAC_RUNTIME_TODAY: data.get(ATTR_HVAC_RUNTIME_TODAY, 0),
                ATTR_CURRENT_SETPOINT: setpoint,
                "target_temp_low": target_temp_low,
                "target_temp_high": target_temp_high,
                ATTR_INDOOR_TEMP: indoor_temp_display,
                "sleep_indoor_sensor_active": data.get("sleep_indoor_sensor_active", False),
                # Issue #1676: {since, entity, name} while the thermostat recalibrates after a heating stop, else None.
                "thermostat_recalibration": data.get("thermostat_recalibration"),
                # Issue #1545: {switch_on, excluded, reasons, paused_since, tail_until}: the Status tab's learning
                # lines. Read live from the coordinator (the resolver), not from a stale data snapshot.
                "thermal_learning": _thermal_learning_payload(coordinator),
                # Issue #1545: {entity, on, since, hold, circulating, ...} when the zone has a fireplace, else None.
                "fireplace": _fireplace_payload(coordinator),
                # Issue #1587 step 4: {until} while a blower balancing test runs the blower, else None.
                "blower_test": _live_status_payload(coordinator, "blower_balance_status"),
                # Issue #1587 step 5: {since, until} while Climate Advisor runs the blower to even out the rooms, else
                # None.
                "blower_balancing": _live_status_payload(coordinator, "blower_balancing_status"),
                # Issue #1956: {reason, lowered_by, until} while Radiant overshoot control (alpha) lets the stored heat
                # coast, else None: one short line on the thermostat card.
                "coast_adjusted": _coast_adjusted_payload(coordinator, unit),
                "outdoor_temp": outdoor_temp_display,
                "unit": unit,
                # Issue #1341: the prose in the backend language, ``automation_status_msg`` ({key, params}) for the
                # viewer's language, and ``status_code`` (stable) for anything that branches on the state.
                **_text_fields("automation_status", data.get(ATTR_AUTOMATION_STATUS, "unknown"), _lang),
                "status_code": code_of(data.get(ATTR_AUTOMATION_STATUS)),
                # Issue #1985: the messages of the warning triangle beside the Status line while a thermostat is really
                # off with nobody home (what nothing protects); empty otherwise.
                "away_off_warnings": _away_off_warnings_payload(coordinator),
                # Issue #1404: the time-of-use bank holding the house right now (target, mode, end, the band it
                # goes back to, and the one sentence every surface quotes), live; null when no bank owns the
                # thermostat. ca_target_heat/ca_target_cool already quote the bank band while it does.
                "current_hold": _current_hold_payload(coordinator),
                # Issue #749: hard-invariant watchdog violations (e.g. AC and WHF both
                # physically on at once) — empty list when nothing is wrong. Surfaced on the
                # Status card only, per this project's Status Card Ontology: it answers "what's
                # happening right now, and why."
                "invariant_violations": data.get("invariant_violations", []),
                # Issue #1128 I8: household-promise counters (counts + last hit only), null when none missed;
                # shown on the Debug tab only, never on the Status cards.
                "promise_summary": data.get("promise_summary"),
                # Issue #1049: thermostat not following commands (open mode-alignment / command-failure
                # episode) — empty list when fine. Same Status Card Ontology as invariant_violations.
                "hvac_control_issues": data.get("hvac_control_issues", []),
                # Issue #805: entities (thermostat, weather source, sensors, fan, toggles,
                # notify service) currently missing or unavailable — empty list when
                # everything is fine. Same Status Card Ontology as invariant_violations above.
                "entity_health_issues": data.get("entity_health_issues", []),
                "compliance_score": data.get(ATTR_COMPLIANCE_SCORE, 1.0),
                **_text_fields("next_action", data.get(ATTR_NEXT_ACTION, ""), _lang, code=True),
                **_text_fields("next_automation_action", data.get(ATTR_NEXT_AUTOMATION_ACTION, ""), _lang, code=True),
                **_text_fields("next_automation_time", data.get(ATTR_NEXT_AUTOMATION_TIME, ""), _lang),
                "automation_enabled": coordinator.automation_enabled,
                "occupancy_mode": coordinator._occupancy_mode,
                # The three fan cards keep their documented English values (the "Fan Status Values" enum, plus the
                # rate-limit / blind notes): dashboards and automations compare them. ``*_code`` is the stable
                # token code and ``*_msg`` renders token and notes in the viewer's language.
                **_text_fields("fan_status", data.get(ATTR_FAN_STATUS, "disabled"), None, code=True),
                **_text_fields("whf_status", data.get(ATTR_WHF_STATUS), None, code=True),
                **_text_fields("hvac_fan_status", data.get(ATTR_HVAC_FAN_STATUS), None, code=True),
                **_text_fields("contact_status", data.get(ATTR_CONTACT_STATUS, "no sensors"), _lang, code=True),
                "contact_sensors": coordinator.status.contact_details(),
                "manual_override_active": ae._manual_change_protected(),
                "fan_override_active": ae.fan_owner.override_active,
                # Issue #1095: lets the dashboard offer "End Grace Period" for a grace that has no
                # override flag behind it (e.g. fan_off), which "Cancel Override" never enabled for.
                "grace_active": bool(ae._grace_active),
                # Issue #1205: the occupant's fan-off pause keeps its own deadline and can outlive every grace,
                # so the dashboard must be able to offer "End Fan-Off Pause" with no grace or override running.
                "fan_off_hold_active": ae.fan_owner.off_hold_active() is True,
                # Issue #486: QuietCool RF remote timer selection, null unless a timer set the
                # active fan override's grace duration.
                "fan_remote_timer_hours": data.get("fan_remote_timer_hours"),
                "fan_remote_timer_ends": data.get("fan_remote_timer_ends"),
                # Issue #519: current QuietCool remote-reported speed, null when unknown (no
                # ambient sensor discoverable, or no press observed yet this session).
                "fan_remote_speed": data.get("fan_remote_speed"),
                "paused_by_door": ae.is_paused_by_door,
                "pause_suppressed_classification": _pause_suppressed_classification,
                "pause_suppressed_classification_text": _pause_suppressed_classification_text,
                "pause_suppressed_classification_text_msg": (
                    _pause_suppressed_msg.to_wire() if _pause_suppressed_msg is not None else None
                ),
                "ca_target_heat": display_temp(_ca_target_heat, unit),
                "ca_target_cool": display_temp(_ca_target_cool, unit),
                "remote_offset": _remote_offset,
                # Issue #1939: who steers the thermostat now (rooms, the bedroom sensor, the main sensor, or paused
                # and why), for the Status tab's Room steering card; None when the zone has no room that can steer.
                "steering": _status_steering_payload(coordinator, unit),
                # Issue #1691: the humid-air guard's line while it blocks fan starts (None otherwise)
                "humid_air_guard": humid_air_view(ae, unit, _lang),
                # Issue #1867: the "Outdoor air not suitable" line while the zone's entity is on (None otherwise)
                "outdoor_air_block": outdoor_air_view(ae, _lang),
                # Issue #1981: the arrival window's line on the Occupancy card (None without one)
                "arrival_window": coordinator.arrival.view(_lang) if coordinator.arrival is not None else None,
                # Issue #1870: the reading cards' live values (indoor sensors, the weather service's figure for now)
                **live_readings_view(coordinator, unit),
                "nat_vent_active": _nat_vent_active,
                "nat_vent_ac_assist": _nat_vent_ac_assist,
                "nat_vent_target": _nat_vent_target_display,
                "nat_vent_on_threshold": _nat_vent_on_threshold_display,
                "nat_vent_off_threshold": _nat_vent_off_threshold_display,
                # Issue #1876 A-F4: why a window-cooling session's fan is off although the room is at its switch-on
                # point (None = the cycling rule itself keeps it off: "fan starts at X" is true)
                "nat_vent_fan_held": coordinator.fan.nat_vent_held_by(),
                **_text_fields("pre_cool_status", data.get("pre_cool_status"), _lang),
                # Issue #1699: "Cooling off: outdoor 3 °C (below 16 °C)" while a lockout / the season takes a side away.
                **_text_fields("zone_lockout_status", data.get("zone_lockout_status"), _lang),
                "coordinator_healthy": _coordinator_healthy,
                # Issue #796 PR9: dashboard zone selector. loadStatus() polls every
                # cycle regardless of which tab is active, so this is the one
                # endpoint guaranteed to have data by the time the page needs to
                # decide whether to render the selector row at all. zone_count is
                # the same "is this a multi-zone install" question the
                # Transitional Safety Window Repairs check answers — reusing
                # zone_registry.list_zones() here keeps that a single computation
                # instead of a second parallel counting implementation.
                "zones": _zones,
                "zone_count": len(_zones),
            }
            if not _coordinator_healthy:
                _status_payload["last_error"] = coordinator.last_update_error
                _status_payload["stale_since"] = coordinator.last_update_error_time

            return self.json(_status_payload)


class ClimateAdvisorBriefingView(HomeAssistantView):
    """Return the current daily briefing text.

    Optional query parameter:
        verbosity: "tldr_only" | "normal" (default) | "verbose"
            - "tldr_only": the short briefing (the TLDR table the push notification carries)
            - "normal": the full briefing
            - "verbose": accepted for compatibility; the same as "normal" (no longer briefing exists)
        Both texts are the ones the coordinator built for today's briefing; nothing is regenerated (Issue #1577).
    """

    url = API_BRIEFING
    name = "api:climate_advisor:briefing"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            verbosity = request.rel_url.query.get("verbosity", "normal")
            if verbosity not in ("tldr_only", "normal", "verbose"):
                return self.json(
                    _error_body(hass, "invalid_verbosity"),
                    status_code=400,
                )

            # Issue #1577: the briefing part builds both texts with every briefing (build_text), so the short
            # one is served as is. There was never a regenerate method: the old hasattr() branch could not run, and
            # "tldr_only" silently returned the full briefing.
            briefing = coordinator.briefing.full
            if verbosity == "tldr_only" and coordinator.briefing.short:
                briefing = coordinator.briefing.short

            return self.json(
                {
                    "briefing": briefing_display(hass, briefing),
                    # Issue #1341: the message the text renders from (None for a plain/legacy text).
                    "briefing_msg": briefing_msg_wire(briefing),
                    "briefing_sent_today": coordinator.briefing.sent_today,
                    "verbosity": verbosity,
                }
            )


class ClimateAdvisorChartDataView(HomeAssistantView):
    """Return chart data for the temperature overlay chart."""

    url = API_CHART_DATA
    name = "api:climate_advisor:chart_data"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            range_str = request.rel_url.query.get("range", "24h")
            valid_ranges = {"6h", "12h", "24h", "3d", "7d", "30d", "1y"}
            if range_str not in valid_ranges:
                range_str = "24h"

            before_ts_str = request.rel_url.query.get("before_ts")
            before_ts: float | None = None
            if before_ts_str:
                try:
                    # Frontend sends milliseconds; coordinator expects seconds
                    before_ts = float(before_ts_str) / 1000.0
                except ValueError, TypeError:
                    before_ts = None
                # nan/inf (and a value no date can hold) would raise inside the executor job: refuse it as a 400.
                if before_ts is not None and not (math.isfinite(before_ts) and 0 <= before_ts <= _MAX_CHART_TS):
                    return self.json(_error_body(hass, "invalid_before_ts"), status_code=400)

            # get_chart_data runs ODE prediction inline — offload to executor to avoid blocking event loop.
            chart_data = await hass.async_add_executor_job(
                functools.partial(coordinator.chart.get_chart_data, range_str=range_str, before_ts=before_ts)
            )
            return self.json(chart_data)


class ClimateAdvisorAutomationStateView(HomeAssistantView):
    """Return automation engine debug state."""

    url = API_AUTOMATION_STATE
    name = "api:climate_advisor:automation_state"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            state = coordinator.debug.state()
            try:
                features = await _features_now(hass, coordinator)
            except Exception:  # noqa: BLE001 - Debug is the page for a zone with a problem: it must still open
                _LOGGER.warning("Debug: what the features do now is unavailable", exc_info=True)
                features = []
            return self.json({**state, "features": features})


async def _features_now(hass: HomeAssistant, coordinator: Any) -> list[dict[str, Any]]:
    """Each feature the zone uses and whether it is acting (Issue #2179)."""
    from . import feature_states  # noqa: PLC0415 - it reads the Rooms payload's own inputs from this module

    entry = hass.config_entries.async_get_entry(coordinator._entry_id)
    if entry is None:
        return []
    texts = await translation.async_get_translations(hass, "en", "entity", {DOMAIN})
    texts |= await translation.async_get_translations(hass, "en", "selector", {DOMAIN})
    return feature_states.features_now(hass, entry, coordinator, texts)


class ClimateAdvisorDiagnosticsView(HomeAssistantView):
    """The Debug page's download: the same file as Home Assistant's own diagnostics, with the same private details
    removed (Issue #2179). Admin only, like Home Assistant's: it carries the settings."""

    url = API_DIAGNOSTICS
    name = "api:climate_advisor:diagnostics"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        from .diagnostics import async_get_diagnostics_payload  # noqa: PLC0415 - only for a download

        if (denied := _require_admin(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        entry = hass.config_entries.async_get_entry(coordinator._entry_id) if coordinator else None
        if coordinator is None or entry is None:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)
        with log_capture.zone_scope(coordinator.zone_label):
            return self.json(await async_get_diagnostics_payload(hass, entry))


def _linked_turns_hint(coordinator: Any) -> int | None:
    """How many tests a day "Test Each Heater While Home" allows, for a linked room that is not learned yet and may
    gain from it (Issue #1986); None when there is nothing to say."""
    try:
        runner = linked_group_live.runner_for(coordinator)
        is_room = main_zone_id(coordinator.config) is not None
        return TURN_MAX_HOME_PER_DAY if is_room and runner is not None and runner.learning_hint(coordinator) else None
    except Exception:  # noqa: BLE001 - a hint must never break the learning payload
        _LOGGER.debug("linked turns hint unavailable", exc_info=True)
        return None


class ClimateAdvisorLearningView(HomeAssistantView):
    """Return learning engine state and today's record."""

    url = API_LEARNING
    name = "api:climate_advisor:learning"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            today_record = None
            if coordinator.day_record.record:
                today_record = asdict(coordinator.day_record.record)

            # Issue #1341: ``text`` renders in the backend language; ``text_msg`` is the wire form the
            # dashboard re-renders in the viewer's language.
            suggestion_texts = coordinator.learning.generate_suggestions(lang=i18n.hass_language(hass))
            suggestion_keys = coordinator.learning.get_last_suggestion_keys()
            suggestion_msgs = coordinator.learning.get_last_suggestion_msgs()
            suggestions = [
                {"key": k, "text": t, "text_msg": m.to_wire()}
                for k, t, m in zip(suggestion_keys, suggestion_texts, suggestion_msgs, strict=False)
            ]

            unit = coordinator.config.get("temp_unit", "fahrenheit")

            # Issue #1049: timeline.tomorrow_plan() is internal °F; convert a COPY at this
            # display boundary (the frontend appends the unit symbol and does no conversion).
            tomorrow_plan = coordinator.timeline.tomorrow_plan()
            if tomorrow_plan is not None:
                tomorrow_plan = {
                    **tomorrow_plan,
                    "expected_high": display_temp(tomorrow_plan.get("expected_high"), unit),
                    "expected_low": display_temp(tomorrow_plan.get("expected_low"), unit),
                }

            return self.json(
                {
                    "today_record": today_record,
                    "yesterday_record": coordinator.day_record.yesterday(),
                    "tomorrow_plan": tomorrow_plan,
                    "suggestions": suggestions,
                    "compliance": coordinator.learning.get_compliance_summary(),
                    "comfort_range_low": display_temp(coordinator.config.get("comfort_heat", 70), unit),
                    "comfort_range_high": display_temp(coordinator.config.get("comfort_cool", 75), unit),
                    "unit": unit,
                    # Analysis "Today" column: what holds now (the record latches and fills at end of day)
                    "today_live": coordinator.day_record.so_far(),
                    # Issue #1986: a linked room's device is not learned yet and is tested only while nobody is home
                    "linked_turns_hint": _linked_turns_hint(coordinator),
                    # Estimated cost needs a positive energy rate (Settings > Advanced); None = not set
                    "cost_configured": bool((coordinator.config.get(CONF_ENERGY_RATE) or 0) > 0),
                    # Issue #2179: what the features did in seven days, the second thermostat's own learning, and
                    # whether the records' fan minutes are a whole-house fan's
                    "features_week": coordinator.feature_watch.week(),
                    "second_thermostat": coordinator.source_learning.second_view(),
                    "whole_house_fan": coordinator.config.get(CONF_FAN_MODE) in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH),
                }
            )


class ClimateAdvisorForceReclassifyView(HomeAssistantView):
    """Force a coordinator data refresh (reclassification)."""

    url = API_FORCE_RECLASSIFY
    name = "api:climate_advisor:force_reclassify"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            await coordinator.async_request_refresh()
            return self.json({"status": "ok", **_msg_fields(hass, i18n.Msg("errors.reclassify_triggered"))})


class ClimateAdvisorSendBriefingView(HomeAssistantView):
    """Force-send the daily briefing."""

    url = API_SEND_BRIEFING
    name = "api:climate_advisor:send_briefing"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            # Issue #817 Part 4: optional {"notify": bool} body, default True — backward
            # compatible with the debug tab's "Send Briefing" button, which sends no body and
            # must keep always sending a real push/email. The dashboard's "Regenerate" button
            # sends {"notify": false} — the user is already looking at the screen, so a real
            # notification is unnecessary. Either way this is a manual invocation, so it never
            # sets respect_notification_mute — see BriefingLive.send()'s docstring.
            body = await _json_object(request) or {}
            notify = bool(body.get("notify", True))

            # A real push/email is throttled (any household member may press the button); a regenerate is not.
            if notify and (
                wait := cooldown.claim(coordinator, cooldown.ACTION_BRIEFING, cooldown.BRIEFING_COOLDOWN_SECONDS)
            ):
                return _too_frequent(self, hass, wait)

            from homeassistant.util import dt as dt_util

            # A failed send keeps its claim: the push may already have gone out before a later step (email, saving
            # state) failed, so releasing it would let repeated presses send unlimited pushes.
            await coordinator.briefing.resend(dt_util.now(), send_notifications=notify)
            return self.json(
                {
                    "status": "ok",
                    **_msg_fields(hass, i18n.Msg("errors.briefing_sent" if notify else "errors.briefing_regenerated")),
                }
            )


class ClimateAdvisorRespondSuggestionView(HomeAssistantView):
    """Accept or dismiss a learning suggestion."""

    url = API_RESPOND_SUGGESTION
    name = "api:climate_advisor:respond_suggestion"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            if (body := await _json_object(request)) is None:
                return self.json(_error_body(hass, "invalid_json_body"), status_code=400)

            action = body.get("action")
            suggestion_key = body.get("suggestion_key")
            feedback = body.get("feedback")

            # Validate feedback if present
            if feedback is not None and feedback not in ("correct", "incorrect"):
                return self.json(
                    _error_body(hass, "feedback_value"),
                    status_code=400,
                )

            # suggestion_key is required; action is required only when feedback is absent
            if not suggestion_key:
                return self.json(
                    _error_body(hass, "suggestion_key_required"),
                    status_code=400,
                )
            if action is None and feedback is None:
                return self.json(
                    _error_body(hass, "action_or_feedback_required"),
                    status_code=400,
                )
            if action is not None and action not in ("accept", "dismiss"):
                return self.json(
                    _error_body(hass, "action_value"),
                    status_code=400,
                )
            # Issue #1652: a key that doesn't exist used to come back "ok" and change nothing.
            if suggestion_key not in SUGGESTION_KEYS:
                return self.json(
                    _error_body(hass, "suggestion_key_unknown", suggestion_key=str(suggestion_key)),
                    status_code=400,
                )

            # Handle feedback recording (independent of action)
            if feedback is not None:
                coordinator.learning.record_feedback(suggestion_key, feedback)
                await hass.async_add_executor_job(coordinator.learning.save_state)

            # Handle accept/dismiss action
            if action == "accept":
                # Issue #1652: an acknowledgement (every suggestion is advice; no setting changes), through the one
                # accept path shared with the respond_to_suggestion service.
                from .services import async_accept_suggestion

                await async_accept_suggestion(hass, coordinator, suggestion_key)
                return self.json({"status": "ok", "acknowledged": suggestion_key, "changes": {}})
            elif action == "dismiss":
                coordinator.learning.dismiss_suggestion(suggestion_key)
                await hass.async_add_executor_job(coordinator.learning.save_state)
                return self.json({"status": "ok", "dismissed": suggestion_key})
            else:
                # feedback-only request
                return self.json({"status": "ok"})


class ClimateAdvisorConfigView(HomeAssistantView):
    """Return current configuration settings with metadata."""

    url = API_CONFIG
    name = "api:climate_advisor:config"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            config = coordinator.config
            settings = []
            effective_engines = coordinator.predictions.effective_engines()

            held_times = getattr(coordinator, "_pending_schedule_times", None)  # Issue #890: show the saved setting
            awake = getattr(coordinator, "awake", None)
            if isinstance(awake, AwakeScheduleLive) and awake.managing:  # Issue #2008: the normal times behind it
                held_times = awake.saved_normal_times()
            for key, meta in CONFIG_METADATA.items():
                value = (
                    saved_schedule_time(config, held_times if isinstance(held_times, dict) else None, key)
                    if key in SCHEDULE_TIME_KEYS
                    else config.get(key)
                )
                # Fall back to the metadata default so the UI shows the effective value,
                # not "not set", when a key was added after the config entry was created.
                if value is None:
                    value = meta.get("default")
                # Sanitize: replace notify service names (may reveal personal info)
                value_msg: i18n.Msg | None = None
                if key == "notify_service" or meta.get("sensitive"):
                    value = "configured" if value else "not set"
                    value_msg = i18n.Msg(
                        "settings.value_configured" if value == "configured" else "settings.value_not_set"
                    )
                # Convert time objects to strings
                if hasattr(value, "strftime"):
                    value = str(value)
                # Convert lists to counts for display
                if isinstance(value, list):
                    value_msg = i18n.Msg("settings.value_n_configured", n=len(value))
                    value = f"{len(value)} configured"
                # Apply display transforms (e.g., seconds → minutes for UI)
                if key == CONF_LINKED_MAIN_ZONE:  # Issue #1986: the main zone's name, not its id
                    value = zone_registry.resolve_zone_display_name(hass, value)
                transform = meta.get("display_transform")
                if transform == "seconds_to_minutes" and isinstance(value, (int, float)):
                    value = value // 60
                elif transform == "temp_source_label" and isinstance(value, str):
                    value_msg = _temp_source_msg(coordinator, key, value, config)
                    value = _temp_source_display(coordinator, key, value, _TEMP_SOURCE_LABELS.get(value, value), config)

                # Issue #1048: temperature settings are stored in internal degF and shown in the user's
                # unit: absolute ones via display_temp, the "degrees of tolerance" deltas (scale-only,
                # no offset) via display_delta -- the same conversion the options form uses (Issues
                # #1061/#1063). `unit` lives in the response (not CONFIG_METADATA) because it depends
                # on the installation's configured unit.
                setting_unit: str | None = None
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and transform in ("temp_abs", "temp_delta")
                ):
                    user_unit = config.get("temp_unit", FAHRENHEIT)
                    convert = display_temp if transform == "temp_abs" else display_delta
                    value = convert(value, user_unit)
                    setting_unit = UNIT_SYMBOL.get(user_unit, UNIT_SYMBOL[FAHRENHEIT])

                entry = {
                    "key": key,
                    "value": value,
                    "label": meta["label"],
                    "description": meta["description"],
                    "label_msg": i18n.Msg(f"settings.{key}.label").to_wire(),
                    "description_msg": i18n.Msg(f"settings.{key}.description").to_wire(),
                    "category": meta["category"],
                }
                if value_msg is not None:
                    entry["value_msg"] = value_msg.to_wire()
                if not settings_row_applies(key, config) or (
                    key == CONF_LINKED_HOUSE_HEATING and not coordinator.linked_group.room_ids()
                ):
                    entry["applies"] = False  # the Settings tab hides it (one rule, in Python)
                # Issue #1775: the engine actually in force (the stored choice may be unavailable for this heating
                # system, or equal to the primary); the settings view shows this, never its own copy of the rule.
                if key in effective_engines:
                    entry["effective"] = effective_engines[key]
                # Explicit units (Issue #1341): `unit` stays temperature-only (the symbol, as documented); the
                # static time unit ("min"/"s") rides in its own `time_unit` field. Labels carry no unit (Issue #1663:
                # they are the options-flow labels), so both dashboards show `time_unit` after the value.
                if setting_unit is not None:
                    entry["unit"] = setting_unit
                elif meta.get("time_unit"):
                    entry["time_unit"] = meta["time_unit"]
                settings.append(entry)

            return self.json({"settings": settings})


def _schedule_reclassify_after_cancel(hass: HomeAssistant, coordinator: Any, ae: Any) -> None:
    """Re-run the full decision path shortly after a user cancels an override (Issue #508).

    HVAC-mode-level counterpart to ``AutomationEngine.cancel_override()``'s fan-check/refresh
    calls — mirrors what a natural grace expiry converges on, via ``apply_classification()``.
    Shared by both cancel views so this scheduling logic can't drift between them a second time
    (it previously existed only in ``ClimateAdvisorCancelOverrideView``, never in the fan-cancel
    sibling).
    """
    from homeassistant.core import callback

    @callback
    def _apply_after_delay(_now: datetime) -> None:
        # Issue #911: fires ~10s after the request that scheduled it, well outside that
        # request handler's own zone_scope() block — needs its own explicit wrap so any
        # logging from apply_classification() attributes to the right zone.
        with log_capture.zone_scope(coordinator.zone_label):
            if coordinator._current_classification:
                # Issue #1231: carry the plan's close through, or the reset reopens the planned window period.
                hass.async_create_task(
                    decide(
                        coordinator,
                        ae.apply_classification,
                        coordinator._current_classification,
                        nat_vent_cutoff=ae._nat_vent_cutoff,
                        nat_vent_cutoff_already_reached=ae._nat_vent_cutoff_already_reached,
                    )
                )

    # Issue #1102 (F8): keep the handle on the coordinator so unloading it cancels this
    # follow-up. Exception to the release rule: one entry per cancel-override click,
    # never removed, a no-op after firing — growth is bounded by user clicks.
    coordinator._unsub_listeners.append(async_call_later(hass, 10, _apply_after_delay))


class ClimateAdvisorCancelOverrideView(HomeAssistantView):
    """Cancel manual override and resume automated HVAC control."""

    url = API_CANCEL_OVERRIDE
    name = "api:climate_advisor:cancel_override"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            ae = coordinator.automation_engine
            # Issue #1095: snapshot before cancel_override() clears the flags — a grace with no
            # override behind it (e.g. fan_off) is ended by this same call, but "Override
            # cancelled" would misdescribe it.
            had_override = ae._occupant_override_active()
            had_hold = ae.fan_owner.off_hold_active()  # Issue #1205: a hold can run with no grace behind it
            cancelled = decide_sync(coordinator, ae.cancel_override, reason="user_cancel_override")
            if not cancelled:
                return self.json({"status": "ok", **_msg_fields(hass, i18n.Msg("errors.cancel_nothing"))})

            _schedule_reclassify_after_cancel(hass, coordinator, ae)

            what = "override" if had_override else ("hold" if had_hold else "grace")
            return self.json(
                {
                    "status": "ok",
                    **_msg_fields(hass, i18n.Msg("errors.cancel_done", what=what)),
                }
            )


class ClimateAdvisorResumeFromPauseView(HomeAssistantView):
    """Resume HVAC from a contact sensor pause (user override)."""

    url = API_RESUME_FROM_PAUSE
    name = "api:climate_advisor:resume_from_pause"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            ae = coordinator.automation_engine
            if not ae.is_paused_by_door:
                return self.json({"status": "ok", **_msg_fields(hass, i18n.Msg("errors.resume_not_paused"))})

            restored_mode = await decide(coordinator, ae.resume_from_pause)
            if ae.dry_run:
                # Issue #1306: observe-only -- the pause is cleared, but no restore was sent (and no grace started).
                return self.json(
                    {
                        "status": "ok",
                        **_msg_fields(hass, i18n.Msg("errors.resume_observe_only")),
                        "restored_mode": None,
                    }
                )
            if ae.resume_restore_pending:
                # Issue #1312: the restore did not land; it is being re-sent and the grace starts once it lands.
                return self.json(
                    {
                        "status": "ok",
                        **_msg_fields(hass, i18n.Msg("errors.resume_pending", mode=restored_mode or "none")),
                        "restored_mode": restored_mode,
                        "restore_pending": True,
                    }
                )
            return self.json(
                {
                    "status": "ok",
                    **_msg_fields(hass, i18n.Msg("errors.resume_done", mode=restored_mode or "none")),
                    "restored_mode": restored_mode,
                }
            )


class ClimateAdvisorCancelFanOverrideView(HomeAssistantView):
    """Clear the fan manual override and return fan to automation control."""

    url = API_CANCEL_FAN_OVERRIDE
    name = "api:climate_advisor:cancel_fan_override"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            ae = coordinator.automation_engine
            had_fan_override = ae.fan_owner.override_active
            had_hold = ae.fan_owner.off_hold_active()  # Issue #1205: the fan-off pause is a fan-side request too
            cancelled = decide_sync(coordinator, ae.cancel_override, reason="user_cancel_fan_override")
            if not cancelled:
                return self.json({"status": "ok", **_msg_fields(hass, i18n.Msg("errors.fan_cancel_nothing"))})

            _schedule_reclassify_after_cancel(hass, coordinator, ae)

            if had_hold and not had_fan_override:
                return self.json({"status": "ok", **_msg_fields(hass, i18n.Msg("errors.fan_pause_ended"))})
            return self.json({"status": "ok", **_msg_fields(hass, i18n.Msg("errors.fan_override_cleared"))})


class ClimateAdvisorToggleAutomationView(HomeAssistantView):
    """Toggle automation enabled/disabled state."""

    url = API_TOGGLE_AUTOMATION
    name = "api:climate_advisor:toggle_automation"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            new_state = not coordinator.automation_enabled
            from .coordinator import switch_automation  # noqa: PLC0415 - coordinator is heavy

            await switch_automation(coordinator, new_state)

            return self.json(
                {
                    "status": "ok",
                    "automation_enabled": new_state,
                    **_msg_fields(
                        hass, i18n.Msg("errors.automation_toggled", state="enabled" if new_state else "disabled")
                    ),
                }
            )


class ClimateAdvisorAIStatusView(HomeAssistantView):
    """API endpoint for AI status and recent request history."""

    url = API_AI_STATUS
    name = "api:climate_advisor:ai_status"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            if coordinator.ai_client:
                status = coordinator.ai_client.get_status()
                history = coordinator.ai_client.get_request_history()
                return self.json(
                    {
                        "status": status,
                        "recent_requests": history[-10:],
                    }
                )
            return self.json(
                {
                    "status": {
                        "status": "disabled",
                        "ai_task_entity": str(coordinator.config.get(CONF_AI_TASK_ENTITY) or ""),
                    },
                    "recent_requests": [],
                }
            )


class ClimateAdvisorAILimitsView(HomeAssistantView):
    """GET /api/climate_advisor/ai_limits — the AI provider's limits against the requirements (Issue #1336).

    The dashboard asks before starting an investigation: a known-too-small limit gets a warning with
    *Run anyway* / *Cancel*; an unreadable one gets a one-line note. Never blocks anything.
    """

    url = API_AI_LIMITS
    name = "api:climate_advisor:ai_limits"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            return self.json(await ai_limits.async_read_limits(hass, coordinator.config))


def _cut_short_fields(data: Any) -> dict[str, Any]:
    """``{"cut_short", "cut_short_code"}`` for an investigation result (Issue #1336)."""
    cut_short = report_cut_short(data)
    return {"cut_short": cut_short, "cut_short_code": AI_CUT_SHORT if cut_short else None}


def _oldest_event_time(event_log: list[dict]) -> str | None:
    """Return the earliest "time" value in event_log, or None if empty/unset.

    Uses min() rather than event_log[0] — the log is chronological in normal
    production operation, but restore/merge paths don't guarantee that, and this
    is a correctness-facing truncation signal, not a performance-critical path.
    """
    times: list[str] = [t for e in event_log if isinstance(e, dict) and (t := e.get("time"))]
    return min(times) if times else None


class ClimateAdvisorActivityRecordView(HomeAssistantView):
    """Deterministic activity record endpoint — no AI required."""

    url = "/api/climate_advisor/activity_record"
    name = "api:climate_advisor:activity_record"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            try:
                hours = float(request.query.get("hours", 12))
            except TypeError, ValueError:
                hours = 12.0
            hours = max(1.0, min(hours, 168.0))

            from homeassistant.util import dt as dt_util

            event_log = list(getattr(coordinator, "_event_log", []) or [])
            # Issue #920: this is a display-only endpoint with no LLM in its path, so
            # it doesn't need the LLM-facing 200-row token-budget cap — use the real
            # storage ceiling instead of an artificial display limit.
            table = build_event_timeline_table(
                event_log,
                coordinator.config or {},
                hours,
                dt_util.now(),
                newest_first=True,
                limit=EVENT_LOG_CAP,
            )

            # Issue #1341: the same rows as structured data (each carries ``event_msg``/``settings_msg`` beside its
            # English text) so the dashboard renders them in the viewer's language. Additive: ``table`` is unchanged.
            timeline = build_event_timeline_wire(
                event_log,
                coordinator.config or {},
                hours,
                dt_util.now(),
                newest_first=True,
                limit=EVENT_LOG_CAP,
            )

            # Issue #973: append the compact diagnostic footer so this view carries the
            # same "what does the thermostat actually report + CA version" context the
            # AI Investigator and raw log download already got in #968 — flows through
            # automatically to on-screen display, Copy, Download .md, and the GitHub
            # issue body, since all four reuse this same table string on the frontend.
            try:
                from .diagnostic_snapshot import (  # noqa: PLC0415
                    build_diagnostic_snapshot,
                    render_diagnostic_snapshot_compact,
                )

                footer = render_diagnostic_snapshot_compact(
                    build_diagnostic_snapshot(hass, coordinator, include_control_quality=False)
                )
                table = table + "\n\n" + footer
            except Exception:
                _LOGGER.warning("activity_record: diagnostic footer failed — skipping", exc_info=True)

            cutoff_iso = (dt_util.now() - timedelta(hours=hours)).isoformat()
            oldest_stored = _oldest_event_time(event_log)
            is_truncated = bool(oldest_stored and oldest_stored > cutoff_iso)

            return self.json(
                {
                    "table": table,
                    "rows": timeline["rows"],
                    "limited_msg": timeline["limited_msg"],
                    "no_events_msg": timeline["no_events_msg"],
                    "whf_warning_msg": timeline["whf_warning_msg"],
                    "hours": hours,
                    "generated_at": dt_util.now().isoformat(),
                    "is_truncated": is_truncated,
                    "oldest_available": oldest_stored,
                }
            )


class ClimateAdvisorInvestigateView(HomeAssistantView):
    """POST /api/climate_advisor/ai_investigate — run an investigation."""

    url = API_AI_INVESTIGATE
    name = "api:climate_advisor:ai_investigate"
    requires_auth = True

    async def post(self, request: web.Request) -> web.StreamResponse:  # the SSE branch returns the stream itself
        if (denied := _require_admin(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            # Parse optional JSON body — body may be absent
            body = await _json_object(request) or {}

            focus: str = str(body.get("focus", ""))
            # Issue #920: clamp to 168h (7 days) — the event log's own retention
            # ceiling (EVENT_LOG_MAX_AGE_HOURS), not the old 720h/30-day value that
            # silently did nothing beyond 7 days since the data was never retained.
            try:
                hours: int = max(1, min(int(body.get("hours", 24)), 168))
            except ValueError, TypeError, OverflowError:  # OverflowError: {"hours": 1e999} parses to inf
                hours = 24
            deep: bool = bool(body.get("deep", False))

            if not coordinator.config.get(CONF_AI_ENABLED, DEFAULT_AI_ENABLED):
                return self.json(_msg_fields(hass, i18n.Msg(_ERROR_KEYS["ai_not_enabled"])), status_code=403)

            if not coordinator.config.get(CONF_AI_INVESTIGATOR_ENABLED, DEFAULT_AI_INVESTIGATOR_ENABLED):
                return self.json(_msg_fields(hass, i18n.Msg(_ERROR_KEYS["investigator_not_enabled"])), status_code=403)

            if coordinator.ai_client is None:
                return self.json(_msg_fields(hass, i18n.Msg(_ERROR_KEYS["ai_client_unavailable"])), status_code=503)

            allowed, reason = coordinator.ai_client.check_investigator_rate_limit()
            if not allowed:
                return self.json_message(reason, status_code=429)

            _LOGGER.info(
                "Investigation requested: focus_len=%d hours=%d",
                len(focus),
                hours,
            )

            accept = request.headers.get("Accept", "")
            ai_skills = coordinator.ai_skills
            assert ai_skills is not None  # set together with ai_client when AI is configured
            if "text/event-stream" in accept:
                stream_resp = web.StreamResponse(
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                    }
                )
                stream_resp.content_type = "text/event-stream"
                await stream_resp.prepare(request)

                final_result: dict | None = None
                chunk_count = 0
                async for event in ai_skills.async_execute_streaming(
                    "investigator",
                    hass,
                    coordinator,
                    coordinator.ai_client,
                    focus=focus,
                    hours=hours,
                    deep=deep,
                ):
                    if event.get("type") == "done":
                        # Issue #1336: a reply missing required sections is flagged so the occupant is told
                        event.update(_cut_short_fields(event.get("data")))
                    await stream_resp.write(("data: " + json.dumps(event) + "\n\n").encode())
                    await stream_resp.drain()
                    if event.get("type") == "chunk":
                        chunk_count += 1
                        if chunk_count == 1:
                            _LOGGER.debug("SSE first chunk flushed to client")
                    elif event.get("type") == "done":
                        _LOGGER.info("SSE stream complete: chunks=%d", chunk_count)
                        final_result = {
                            "success": event.get("success", True),
                            "source": event.get("source", "ai"),
                            "data": event.get("data", {}),
                            "error": None,
                            "input_context": event.get("input_context", ""),
                            "raw_response": event.get("raw_response", ""),
                            "error_code": event.get("error_code"),
                            "cut_short": event.get("cut_short", False),
                            "cut_short_code": event.get("cut_short_code"),
                        }
                        # Issue #925: activity_summary now arrives already populated in
                        # event["data"] — it's an ordinary parsed LLM section (see
                        # ai_skills_investigator.py's ACTIVITY SUMMARY prompt section)
                        # or, on the fallback path, set directly by investigation_fallback().
                        # No separate post-parse injection needed any more; this also
                        # structurally fixes the old bug where the live SSE stream never
                        # saw the enrichment that only the persisted copy received.
                        if final_result["cut_short"]:
                            _LOGGER.warning("Investigation report cut short: required sections missing")

                if final_result and final_result.get("success"):
                    coordinator.ai_client.increment_investigator_counter()
                    await coordinator.async_store_investigation_report(final_result)
                    _LOGGER.info("Investigation (streaming) stored")

                await stream_resp.write_eof()
                return stream_resp

            result = await ai_skills.async_execute(
                "investigator",
                hass,
                coordinator,
                coordinator.ai_client,
                focus=focus,
                hours=hours,
                deep=deep,
            )

            result.setdefault("error_code", None)
            result.update(_cut_short_fields(result.get("data")))
            if result.get("success") or result.get("source") == "fallback":
                # Issue #925: activity_summary already arrives populated in result["data"]
                # — see streaming path above.
                coordinator.ai_client.increment_investigator_counter()
                await coordinator.async_store_investigation_report(result)
                _LOGGER.info("Investigation complete: source=%s", result.get("source", "unknown"))
                return self.json(result)

            _failure = result.get("error")
            if _failure:  # the investigator's own text (produced outside this module): shown as it is
                return self.json_message(_failure, status_code=500)
            return self.json(_msg_fields(hass, i18n.Msg(_ERROR_KEYS["investigation_failed"])), status_code=500)


class ClimateAdvisorInvestigationReportsView(HomeAssistantView):
    """GET /api/climate_advisor/investigation_reports — list investigation history."""

    url = API_INVESTIGATION_REPORTS
    name = "api:climate_advisor:investigation_reports"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            return self.json(coordinator.get_investigation_report_history())


class ClimateAdvisorEventLogView(HomeAssistantView):
    """Return the in-memory automation event log for the requested time window (Issue #76)."""

    url = API_EVENT_LOG
    name = "api:climate_advisor:event_log"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        from homeassistant.util import dt as dt_util

        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            try:
                hours = float(request.rel_url.query.get("hours", "24"))
                hours = max(0.5, min(hours, 168))  # clamp: 30 min – 7 days
            except ValueError, TypeError:
                hours = 24.0

            cutoff = (dt_util.now() - timedelta(hours=hours)).isoformat()
            events = [e for e in coordinator._event_log if e.get("time", "") >= cutoff]

            oldest_stored = _oldest_event_time(coordinator._event_log)
            is_truncated = bool(oldest_stored and oldest_stored > cutoff)

            # Issue #968: always include the diagnostic snapshot (entity attributes + CA
            # version) so a downloaded log bundle is self-contained for triage without a
            # separate manual round-trip to ask what the thermostat reports.
            try:
                from .diagnostic_snapshot import async_build_diagnostic_snapshot  # noqa: PLC0415

                # Issue #1331: the control-quality report is built in the executor, not on the event loop.
                diagnostics = await async_build_diagnostic_snapshot(hass, coordinator)
            except Exception:
                diagnostics = None

            return self.json(
                {
                    "events": events,
                    "total": len(events),
                    "hours": hours,
                    "is_truncated": is_truncated,
                    "oldest_available": oldest_stored,
                    "diagnostics": diagnostics,
                }
            )


class ClimateAdvisorEnginesView(HomeAssistantView):
    """Return prediction engine status from the learning engine."""

    url = API_ENGINES
    name = "api:climate_advisor:engines"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            if not hasattr(coordinator, "learning") or not hasattr(coordinator.learning, "get_engine_status"):
                return self.json(_error_body(hass, "engine_status_unavailable"), status_code=503)

            status = coordinator.learning.get_engine_status()
            status["unit"] = coordinator.config.get("temp_unit", "fahrenheit")
            # Issue #1230 R1: the v4 shadow model beside the v3 engines (Debug visibility only).
            if hasattr(coordinator, "v4"):
                status["v4"] = coordinator.v4.model_summary()
            # Issue #1775: the radiator / underfloor model in shadow, only for a radiators / underfloor zone
            if hasattr(coordinator, "emitter"):
                emitter = coordinator.emitter.model_summary()
                if emitter is not None:
                    status["emitter"] = emitter
            # The rates the decisions read now and where each comes from (the rows above are v3's learned values)
            if hasattr(coordinator, "debug"):
                status["decisions"] = coordinator.debug.decision_rates()
            if hasattr(coordinator, "sun"):  # Issue #2134
                status["sun"] = coordinator.sun.view()
            return self.json(status)


class ClimateAdvisorPredictionAccuracyView(HomeAssistantView):
    """GET /api/climate_advisor/prediction_accuracy - v4 vs v3 vs "no change" (Issue #1230 R1, read-only).

    Query: ``zone`` (entry id; ``entry_id`` also accepted like the other views), ``sensor`` (entity id or ``_ca``,
    default ``_ca``), ``lead`` (1h|4h|12h|24h, default 4h), ``range`` (6h|12h|24h|3d|7d|30d|1y, default 24h) and
    ``before`` (ISO time, optional: the window ends there instead of now, for scrolling back). A bad ``lead`` or
    ``range`` resets to its default and a bad ``before`` is ignored (clamped, never a 400, like chart_data).
    """

    url = API_PREDICTION_ACCURACY
    name = "api:climate_advisor:prediction_accuracy"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        query = request.rel_url.query
        # No guess with several zones and no ``zone`` (unlike the other GET views): a scorecard silently showing
        # another zone's numbers would mislead the owner's per-zone v4 decision. The preview page always sends
        # ``zone`` once ``/status`` has listed the zones; a single-zone install still resolves its only zone.
        coordinator, ambiguous_refused = _resolve_request_zone(hass, request, allow_guess=False)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            range_str = query.get("range", prediction_accuracy.DEFAULT_RANGE)
            if range_str not in prediction_accuracy.RANGES:
                range_str = prediction_accuracy.DEFAULT_RANGE
            lead = query.get("lead", prediction_accuracy.DEFAULT_LEAD)
            if lead not in V4_ARCHIVE_LEADS:
                lead = prediction_accuracy.DEFAULT_LEAD
            sensor = query.get("sensor") or prediction_accuracy.CA_SENSOR
            before: datetime | None = None
            if query.get("before"):
                before = dt_util.parse_datetime(query["before"])
                if before is not None and before.tzinfo is None:
                    before = before.replace(tzinfo=dt_util.now().tzinfo)

            inputs = coordinator.v4.accuracy_inputs()
            config_dir = inputs.pop("config_dir")
            entry_id = inputs["zone"]
            # Issue #1431: the bedtime / wake-up swap rule's settings, read on the loop (ca_swaps in the payload).
            cfg = getattr(coordinator, "config", None)
            if isinstance(cfg, dict):
                inputs.setdefault("sleep_sensor", cfg.get("sleep_indoor_temp_entity"))
                sleep_time, wake_time = sleep_window_times(cfg)
                inputs.setdefault("sleep_time", sleep_time)
                inputs.setdefault("wake_time", wake_time)

            def _build() -> dict[str, Any]:
                # Blocking: reads the backtest file and walks the chart log.
                return prediction_accuracy.build_prediction_accuracy(
                    sensor=sensor,
                    lead=lead,
                    range_str=range_str,
                    before=before,
                    now=dt_util.now(),
                    backtest=prediction_accuracy.load_backtest(config_dir, entry_id),
                    **inputs,
                )

            return self.json(await hass.async_add_executor_job(log_capture.bind_zone_for_executor(_build)))


class ClimateAdvisorTimelineView(HomeAssistantView):
    """GET /api/climate_advisor/timeline - the operation timeline every occupant-facing surface reads (Issue #1230 R3b).

    Query: ``zone`` (entry id; ``entry_id`` also accepted). With several zones and no ``zone`` the answer is 400 (the
    same refusal as ``prediction_accuracy``): a plan silently shown for another zone would mislead. The body is the
    frozen contract dict (``operation_timeline.to_dict``) with temperatures in the display unit, ``unit`` added, and
    the builder's working data under ``detail``. 503 when the zone has no timeline yet (before its first
    classification).
    """

    url = API_TIMELINE
    name = "api:climate_advisor:timeline"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _resolve_request_zone(hass, request, allow_guess=False)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)
        with log_capture.zone_scope(coordinator.zone_label):
            payload = coordinator.timeline.payload()
            if payload is None:
                return self.json(
                    {"error": "timeline_not_ready", **_coded_extra(hass, "timeline_not_ready")}, status_code=503
                )
            return self.json(payload)


class ClimateAdvisorNightStrategyView(HomeAssistantView):
    """GET /api/climate_advisor/night_strategy - tonight's bedroom strategy for the "Tonight in the bedroom" card
    (Issue #1230 R6). Read-only advice: the page shows it, nothing starts a fan or opens a window.

    Query: ``zone`` (entry id; ``entry_id`` also accepted); with several zones and no ``zone`` the answer is 400, the
    same refusal as ``timeline``. The body is
     ``NightStrategy.to_dict()`` with temperatures in the display unit, ``unit``,
    ``headline``, ``tradeoffs``, ``source_model`` ("v4") and ``source_note`` added. ``show_numbers`` is false (and every
    predicted figure ``null``) only while the bedroom model is below medium confidence; there is no accuracy gate.
    503 ``{"error": "night_strategy_not_ready", "reason": ...}`` before a
    night is in view and planned (daytime, no model yet, no forecast).
    """

    url = API_NIGHT_STRATEGY
    name = "api:climate_advisor:night_strategy"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _resolve_request_zone(hass, request, allow_guess=False)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)
        with log_capture.zone_scope(coordinator.zone_label):
            payload, reason = coordinator.timeline.night_payload()
            if payload is None:
                return self.json(
                    {
                        "error": "night_strategy_not_ready",
                        "reason": reason,
                        **_coded_extra(hass, "night_strategy_not_ready"),
                    },
                    status_code=503,
                )
            return self.json(payload)


def _number_f(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _steering_who(engine: Any) -> tuple[str, tuple[str, ...], float] | None:
    """``SetpointSteering.steering_who_now()`` (Issue #1930) read tolerantly: a well-formed answer, else None."""
    getter = getattr(getattr(engine, "steering", None), "steering_who_now", None)
    try:
        value = getter() if callable(getter) else None
    except Exception:  # noqa: BLE001 - a display field never breaks the Rooms body
        _LOGGER.debug("steering who-now unavailable", exc_info=True)
        return None
    if not isinstance(value, tuple) or len(value) != 3:
        return None
    who, ids, push = value
    push_f = _number_f(push)
    if not isinstance(who, str) or not isinstance(ids, tuple) or push_f is None:
        return None
    if not all(isinstance(i, str) for i in ids):
        return None
    return who, ids, push_f


def _steering_now_inputs(
    coordinator: Any, steering: room_steering_live.SteeringCardInputs | None, wake_time: str | None
) -> room_balance.SteeringNowInputs:
    """What the Rooms payload's ``steering_now`` needs (Issue #1930), read on the loop from the same sources as the
    status payload: the engine's steering loop (``remote_offset_state``, the ``remote_offset`` status section) and the
    zone's steering snapshot (the steering entities), plus the occupancy mode."""
    engine = getattr(coordinator, "automation_engine", None)
    getter = getattr(getattr(engine, "steering", None), "remote_offset_state", None)
    try:
        loop = getter() if callable(getter) else None
    except Exception:  # noqa: BLE001 - a display field never breaks the Rooms body
        _LOGGER.debug("remote offset state unavailable", exc_info=True)
        loop = None
    st = loop if isinstance(loop, RemoteOffsetState) else None
    occupancy = getattr(coordinator, "_occupancy_mode", None)
    rooms_reading = rooms_target = rooms_comfort = None
    rooms_reason: str | None = None
    if steering is not None:
        snap = steering.snapshot
        rooms_reading, rooms_target = room_steering_live.group_reading_now(snap)
        rooms_comfort = snap.comfort_target_f
        rooms_reason = room_steering_live.steering_reason(snap)
    return room_balance.SteeringNowInputs(
        who=_steering_who(engine),
        occupancy=occupancy if isinstance(occupancy, str) else None,
        loop_context=st.context if st is not None else None,
        loop_comfort_target_f=st.comfort_target_f if st is not None else None,
        loop_commanded_f=st.commanded_f if st is not None else None,
        loop_offset_f=st.offset_f if st is not None else None,
        loop_reading_f=st.remote_value_f if st is not None else None,
        rooms_reading_f=rooms_reading,
        rooms_target_f=rooms_target,
        rooms_comfort_target_f=rooms_comfort,
        rooms_reason=rooms_reason,
        wake_time=wake_time,
    )


async def async_rooms_payload(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
    """The Rooms body for one zone: ``GET /api/climate_advisor/rooms`` and the ``climate_advisor.get_rooms`` service
    (Issue #1930) both answer with exactly this. Live readings are taken on the loop; the chart log is walked in the
    executor. The caller holds the zone's log scope."""
    # the live readings are taken on the loop; the executor gets those values and the chart log's two readers
    inputs = room_steering_live.room_balance_inputs(coordinator)
    window_fn = inputs.pop("window_fn")
    raw_fn = inputs.pop("raw_fn")
    # The zone's own setting decides the advice words (valve for radiators / underfloor, register for forced
    # air); never auto-detected. An entry from before the option is forced air.
    heating_system = str(coordinator.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM))
    # Issue #1587 step 4: the blower balancing verdicts, read on the loop (None when it does not apply)
    blower_balance = _live_status_payload(coordinator, "blower_balance_view")
    # Issue #1903: the steering snapshot, read on the loop (None without a steering room)
    steering = _steering_card_inputs(coordinator)
    # The Analysis tab's steering sentence: which room holds the bedroom (sleep) sensor, if any, and the
    # wake-up time at which room steering comes back after the night.
    _cfg = coordinator.config if isinstance(coordinator.config, Mapping) else {}
    bedroom_id = bedroom_room_id(_cfg)
    # the wake-up time in force (a change held for the next bedtime does not count yet)
    wake_time = normalize_schedule_time(schedule_time(_cfg, CONF_WAKE_TIME, DEFAULT_SCHEDULE_TIMES[CONF_WAKE_TIME]))
    # Issue #1930: who steers now, from the same sources as the status payload, so a dashboard card needs no other call
    now_inputs = _steering_now_inputs(coordinator, steering, wake_time)

    def _build() -> dict[str, Any]:
        # Walks the chart log's last week (a few hundred rows); a short pure-Python pass.
        rows = room_balance.window_rows(window_fn, raw_fn, inputs["now"])
        return {
            **room_balance.build_room_balance(
                rows=rows, one_heater=heating_system == HEATING_SYSTEM_ROOM_HEATER, **inputs
            ),
            "heating_system": heating_system,
            "bedroom_room_id": bedroom_id,
            "wake_time": wake_time,
            "blower_balance": blower_balance,
            "steering": (
                room_steering_live.steering_card(steering, rows, inputs["now"], inputs["unit"])
                if steering is not None
                else None
            ),
            "steering_now": room_balance.steering_now(now_inputs, inputs["unit"]),
        }

    out: dict[str, Any] = await hass.async_add_executor_job(log_capture.bind_zone_for_executor(_build))
    return out


class ClimateAdvisorRoomsView(HomeAssistantView):
    """GET /api/climate_advisor/rooms - the Rooms panel: each room's numbers and register advice (Issue #1353, PR 5).

    Query: ``zone`` (entry id; ``entry_id`` also accepted); with several zones and no ``zone`` the answer is 400, the
    same refusal as ``timeline``. The body is ``async_rooms_payload`` (shared with the ``climate_advisor.get_rooms``
    service, Issue #1930): ``room_balance.build_room_balance``: temperatures and offsets in the
    display unit (``unit``), per room its live demand ``state``, ``temperature``, and per season (``heating`` and
    ``cooling``, each ``null`` until the room has been observed in it) the observed ``hours``, the mean ``offset`` from
    the main sensor, the ``advice`` code (``learning``, ``open_more``, ``close_a_bit``, ``balanced``; heating with one
    heater without ducts (Issue #2009) says ``cooler_is_normal`` / ``warmer_is_normal`` instead; since Issue #1930
    from the 7-day between-runs gap) and ``caution``, plus a small
    ``trend`` series, the room's ``settings`` (Issue #1587, read-only), its own ``target``, ``in_use`` and
    ``minutes_outside_target`` (Issue #1587, step 2), its ``strip``, ``avg_24h``, ``between_runs`` and ``steered``
    (Issue #1930), ``blower_balance`` (Issue #1587 step 4: whether running the
    furnace blower on its own evens out the rooms, per situation; None without a forced-air thermostat), and
    ``heating_system`` (the zone's setting: the panel words the heating advice for a valve in
    radiators / underfloor zones, a register otherwise), and ``steering`` (Issue #1903: room steering now and the
    thermostat's push over the last 24 hours, ``room_steering_live.steering_card``; None without a steering room),
    ``bedroom_room_id`` (the room whose sensor is the zone's bedroom sensor, or None) and ``wake_time`` (the wake-up
    time in force, ``"HH:MM:00"``): the Analysis tab's steering sentence says when room steering comes back.
    Issue #1930 adds ``day``, ``heating_runs``, ``steer_known_since`` and ``steering_now`` (who steers now).
    A zone with no rooms answers ``rooms: []``. Read-only advice:
    the page shows it and Climate Advisor never moves a register, valve or damper. The chart log is walked in the
    executor.
    """

    url = API_ROOMS
    name = "api:climate_advisor:rooms"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _resolve_request_zone(hass, request, allow_guess=False)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)
        with log_capture.zone_scope(coordinator.zone_label):
            return self.json(await async_rooms_payload(hass, coordinator))


class ClimateAdvisorZonesView(HomeAssistantView):
    """GET /api/climate_advisor/zones - the loaded zones: ``{zones: [{entry_id, title}], zone_count, version}``.

    Issue #1454: the dashboards ask this, not ``status``, for the zone list on a first load (no stored zone) and after
    a failed scoped call (a startup 503), so they never send an unscoped request. Before, they sent ``GET /status``
    with no zone, which raised the "Ambiguous zone selection" Repairs card after a restart. This view names no zone by
    design and reads nothing of any zone (``zone_registry.list_zones()`` only), so it never raises the card; every
    other view still flags an unscoped request (owner's rule, Issue #1418). An empty list means Climate Advisor is
    still starting. Read-only. Kept out of ``API_VIEWS`` (in ``ZONELESS_VIEWS``) because it is the one view with no
    zone.
    """

    url = API_ZONES
    name = "api:climate_advisor:zones"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        zones = zone_registry.list_zones(request.app["hass"])
        return self.json({"zones": zones, "zone_count": len(zones), "version": VERSION})


class ClimateAdvisorDeleteReportView(HomeAssistantView):
    """POST /api/climate_advisor/delete_report — delete a report by type + timestamp."""

    url = API_DELETE_REPORT
    name = "api:climate_advisor:delete_report"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        if (denied := _require_admin(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            if (body := await _json_object(request)) is None:
                return self.json({"error": "invalid_json", **_coded_extra(hass, "invalid_json")}, status_code=400)

            report_type = body.get("report_type", "")
            timestamp = body.get("timestamp", "")
            if not timestamp:
                return self.json(
                    {"error": "missing_timestamp", **_coded_extra(hass, "missing_timestamp")}, status_code=400
                )

            if report_type == "investigation":
                found = coordinator.delete_investigation_report(timestamp)
                if found:
                    await hass.async_add_executor_job(coordinator._save_investigation_reports)
            else:
                return self.json({"error": "invalid_type", **_coded_extra(hass, "invalid_type")}, status_code=400)

            return self.json({"success": True, "found": found})


_GITHUB_ISSUE_URL_PREFIX = "https://github.com/"
# Limits on what the issue form may send (GitHub's own title limit is 256 characters, body 65536).
_GITHUB_ISSUE_TITLE_MAX = 256
_GITHUB_ISSUE_BODY_MAX = 65000
_GITHUB_ISSUE_LABELS_MAX = 5
_GITHUB_ISSUE_LABEL_MAX = 50


class ClimateAdvisorSubmitGithubIssueView(HomeAssistantView):
    """POST /api/climate_advisor/submit_github_issue — create a GitHub issue from a report."""

    url = API_SUBMIT_GITHUB_ISSUE
    name = "api:climate_advisor:submit_github_issue"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        if (denied := _require_admin(self, request)) is not None:
            return denied
        import aiohttp

        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)

        with log_capture.zone_scope(coordinator.zone_label):
            token = coordinator.config.get(CONF_GITHUB_TOKEN, "")
            repo = coordinator.config.get(CONF_GITHUB_REPO, "")
            # A stored repository that fails the format rule (set before it was enforced) is treated as not configured:
            # it is never put in the request path.
            if not token or not github_repo_valid(repo):
                return self.json({"success": False, "error": "not_configured", **_coded_extra(hass, "not_configured")})

            if (body := await _json_object(request)) is None:
                return self.json({"error": "invalid_json", **_coded_extra(hass, "invalid_json")}, status_code=400)

            title = str(body.get("title", "")).strip()
            issue_body = str(body.get("body", "")).strip()
            labels = body.get("labels", ["bug"])

            if not title:
                return self.json({"error": "missing_title", **_coded_extra(hass, "missing_title")}, status_code=400)
            if not isinstance(labels, list):
                labels = ["bug"]
            if (
                len(title) > _GITHUB_ISSUE_TITLE_MAX
                or len(issue_body) > _GITHUB_ISSUE_BODY_MAX
                or len(labels) > _GITHUB_ISSUE_LABELS_MAX
                or not all(isinstance(lbl, str) and 0 < len(lbl) <= _GITHUB_ISSUE_LABEL_MAX for lbl in labels)
            ):
                return self.json({"error": "invalid_issue", **_coded_extra(hass, "invalid_issue")}, status_code=400)

            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(hass)
            try:
                # ``async with`` releases the connection on every path (the reply was never closed before).
                async with session.post(
                    f"{GITHUB_API_BASE}/{github_repo_api_path(repo)}/issues",
                    json={"title": title, "body": issue_body, "labels": labels},
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    status = resp.status
                    issue = None
                    if status == 201:
                        # The issue exists now. A reply that is not JSON must not look like a failure (the person
                        # would retry and file it twice): it is reported as created, without a link.
                        try:
                            issue = await resp.json()
                        except Exception:  # noqa: BLE001
                            _LOGGER.warning("GitHub issue submission: created, but the reply was not JSON")
            except Exception:
                _LOGGER.exception("GitHub issue submission: network error")
                return self.json({"success": False, "error": "network_error", **_coded_extra(hass, "network_error")})

            if status == 201:
                issue = issue if isinstance(issue, dict) else {}
                # Issue #1762: the page puts this URL in a link, so only an https://github.com/ address is passed on
                # (anything else, e.g. a javascript: URL from a proxied or mocked reply, becomes "": the issue was
                # still created and its number is returned).
                issue_url = issue.get("html_url", "")
                if not (isinstance(issue_url, str) and issue_url.startswith(_GITHUB_ISSUE_URL_PREFIX)):
                    _LOGGER.warning("GitHub issue submission: ignoring a html_url that is not on github.com")
                    issue_url = ""
                return self.json(
                    {
                        "success": True,
                        "issue_url": issue_url,
                        "issue_number": issue.get("number"),
                    }
                )

            # Never log the token — log only the HTTP status
            _LOGGER.warning("GitHub issue submission: API returned status %d", status)
            if status == 401:
                # Issue #1643: the token was revoked or expired; ask the owner for a new one.
                from .reauth import async_request_reauth  # noqa: PLC0415

                async_request_reauth(hass, hass.config_entries.async_get_entry(getattr(coordinator, "_entry_id", "")))
            return self.json(
                {
                    "success": False,
                    "error": f"github_api_{status}",
                    **_coded_extra(hass, "github_api", status=status),
                }
            )


# All views to register
API_VIEWS = [
    ClimateAdvisorStatusView,
    ClimateAdvisorBriefingView,
    ClimateAdvisorChartDataView,
    ClimateAdvisorAutomationStateView,
    ClimateAdvisorDiagnosticsView,
    ClimateAdvisorLearningView,
    ClimateAdvisorForceReclassifyView,
    ClimateAdvisorSendBriefingView,
    ClimateAdvisorRespondSuggestionView,
    ClimateAdvisorConfigView,
    ClimateAdvisorCancelOverrideView,
    ClimateAdvisorCancelFanOverrideView,
    ClimateAdvisorResumeFromPauseView,
    ClimateAdvisorToggleAutomationView,
    ClimateAdvisorAIStatusView,
    ClimateAdvisorAILimitsView,
    ClimateAdvisorActivityRecordView,
    ClimateAdvisorInvestigateView,
    ClimateAdvisorInvestigationReportsView,
    ClimateAdvisorDeleteReportView,
    ClimateAdvisorSubmitGithubIssueView,
    ClimateAdvisorEventLogView,
    ClimateAdvisorEnginesView,
    ClimateAdvisorPredictionAccuracyView,
    ClimateAdvisorTimelineView,
    ClimateAdvisorNightStrategyView,
    ClimateAdvisorRoomsView,
]

# Issue #1454: views that name no zone by design (registered next to API_VIEWS; they never flag an unscoped request).
ZONELESS_VIEWS = [ClimateAdvisorZonesView]
