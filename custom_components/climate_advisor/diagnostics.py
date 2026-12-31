"""Home Assistant native diagnostics hook for Climate Advisor.

Implements HA's diagnostics integration point
(https://developers.home-assistant.io/docs/core/integration-quality-scale/rules/diagnostics/)
so a per-zone bug report can be produced with HA's native "Download Diagnostics"
button (Settings -> Devices & Services -> entry -> kebab menu) instead of manually
calling the `dump_diagnostics` service and digging the payload out of the log
viewer. See docs/multi-zone-spec.md "Diagnostics and Field Feedback" (PR1).

`async_get_diagnostics_payload()` is the single source of truth for the payload
shape — both this module's native hook and `__init__.py`'s `dump_diagnostics`
service build their output through it, per the spec's "keep it, redirect it,
don't deprecate it" decision for the legacy service.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import zone_registry
from .assistant_helper import scrub
from .awake_schedule_live import AwakeScheduleLive
from .comfort_periods import CONF_COMFORT_PERIODS, saved_config
from .const import CONF_AWAKE_SCHEDULE_ENTITY, CONFIG_METADATA, DOMAIN, REDACTED_CONFIG_KEYS, VERSION
from .diagnostic_snapshot import async_build_diagnostic_snapshot, recent_hvac_events
from .room_steering import CONF_OCCUPANCY_ENTITY
from .room_targets import CONF_BALANCE_ENTITY, CONF_IN_USE_ENTITY
from .rooms import CONF_ROOMS

_LOGGER = logging.getLogger(__name__)

# Redact REDACTED_CONFIG_KEYS ("notify_service" may reveal personal info; "github_token" is a
# credential, Issue #1062) plus every CONFIG_METADATA key flagged ``"sensitive": True``
# (none today; the Claude API key was the only one, removed in #1650) — reusing the same flag api.py
# already uses for the config API's sanitization.
#
# Thermostat attributes (serial/MAC/IP/location/owner name) are NOT handled by this
# exact-key set: their key names are third-party-defined, so `diagnostic_snapshot.py`
# redacts them inside `build_diagnostic_snapshot()` (Issue #1049) for every consumer at
# once. `async_redact_data(payload, TO_REDACT)` below remains the second layer for
# config secrets.
TO_REDACT = set(REDACTED_CONFIG_KEYS) | {key for key, meta in CONFIG_METADATA.items() if meta.get("sensitive")}


def _config_for_diagnostics(config: Any) -> dict[str, Any]:
    """The zone config with each room's free-text name replaced by ``room_N`` (Issue #1353).

    A room name is personal ("Emma's room") and diagnostics files get attached to public issues. The
    room ``id`` and ``sensor`` stay so the file is still useful: the chart log and the room tracker
    key on the id and never carry the name. ``name`` is not added to ``TO_REDACT`` because
    ``async_redact_data`` matches keys at every depth.
    """
    out = saved_config(config)
    # Issue #2004: a comfort period's name and entity can be personal too ("Emma home").
    periods = out.get(CONF_COMFORT_PERIODS)
    if isinstance(periods, list):
        out[CONF_COMFORT_PERIODS] = [
            {**p, "name": f"period_{i}", "entity": f"{str(p.get('entity')).split('.')[0]}.period_{i}"}
            for i, p in enumerate(periods, 1)
            if isinstance(p, dict)
        ]
    if out.get(CONF_AWAKE_SCHEDULE_ENTITY):
        out[CONF_AWAKE_SCHEDULE_ENTITY] = "schedule.awake"
    rooms = out.get(CONF_ROOMS)
    if isinstance(rooms, list):
        out[CONF_ROOMS] = [_room_for_diagnostics(room, index) for index, room in enumerate(rooms, 1)]
    return out


def _room_for_diagnostics(room: Any, index: int) -> Any:
    """One room with its name replaced by ``room_N`` and its occupancy entity (Issue #1353 step 4: an entity id
    named after a person, ``binary_sensor.emma_bedroom_occupancy``) by ``occupancy_N``, its in-use and balance entities
    (Issue #1587) by ``in_use_N`` and ``balance_N``. The steering fields
    (``drives``, ``when``, the schedule times) are kept: they hold nothing personal."""
    if not isinstance(room, dict):
        return room
    out = {**room, "name": f"room_{index}"}
    if out.get(CONF_OCCUPANCY_ENTITY):
        out[CONF_OCCUPANCY_ENTITY] = f"occupancy_{index}"
    # Issue #1587: the in-use and balance entities can be named after a person too.
    if out.get(CONF_IN_USE_ENTITY):
        out[CONF_IN_USE_ENTITY] = f"in_use_{index}"
    if out.get(CONF_BALANCE_ENTITY):
        out[CONF_BALANCE_ENTITY] = f"balance_{index}"
    return out


def _awake_schedule_check(coordinator: Any) -> dict[str, Any] | None:
    """What looks wrong in the zone's awake schedule, as codes, weekdays and minutes: no name (they can be personal)."""
    awake = getattr(coordinator, "awake", None)
    if not isinstance(awake, AwakeScheduleLive) or not coordinator.config.get(CONF_AWAKE_SCHEDULE_ENTITY):
        return None
    return {"normal_times_stand_in": awake.standing_in, "findings": [f._asdict() for f in awake.findings()]}


def _chart_data_summary(coordinator: Any) -> dict[str, Any]:
    """Counts plus the outdoor buffer's range/age (Issue #1015) — values only, None-safe when empty."""
    outdoor = list(coordinator._outdoor_temp_history)
    values = [t for _, t in outdoor]
    return {
        "outdoor_points": len(outdoor),
        "indoor_points": len(coordinator._indoor_temp_history),
        "outdoor_min": min(values) if values else None,
        "outdoor_max": max(values) if values else None,
        "outdoor_oldest_ts": outdoor[0][0] if outdoor else None,
        "outdoor_newest_ts": outdoor[-1][0] if outdoor else None,
    }


async def async_get_diagnostics_payload(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Build the shared, redacted diagnostics payload for one config entry."""
    zones = zone_registry.loaded_zones(hass)  # Issue #1639: runtime_data of every loaded zone
    coordinator = zones.get(entry.entry_id)

    all_entries = hass.config_entries.async_entries(DOMAIN)
    entry_setup_order = next(
        (index for index, candidate in enumerate(all_entries) if candidate.entry_id == entry.entry_id),
        None,
    )

    payload: dict[str, Any] = {
        "version": VERSION,
        "timestamp": dt_util.now().isoformat(),
        "zone_count": len(zones),
        "this_entry_id": entry.entry_id,
        "entry_title": entry.title,
        "entry_setup_order": entry_setup_order,
        # Issue #796 PR4 (Gap 5) made this question moot rather than
        # answering it: the five domain-scoped services (respond_to_suggestion,
        # force_reclassify, resend_briefing, dump_diagnostics,
        # reset_learning_data) no longer close over any one zone's
        # `coordinator` at registration time, so there is no static
        # per-entry "binding" left to introspect or report. Each call now
        # resolves its target zone dynamically, at call time, from the
        # call's own required `entry_id` field via `_resolve_zone_coordinator()`
        # in `__init__.py` — which raises `ServiceValidationError` for an
        # unknown/unloaded entry_id rather than silently acting on the wrong
        # zone. Correctness is enforced per-call, not reportable as a
        # point-in-time snapshot. See docs/multi-zone-spec.md Gap 5's
        # "(as built, PR4)" note.
        "active_service_bindings": (
            "not applicable — since PR4, zone-scoped services are registered "
            "once, domain-wide, and resolve their target zone per-call from "
            "the required 'entry_id' field rather than being bound to a "
            "single zone at registration time (see docs/multi-zone-spec.md Gap 5)"
        ),
    }

    if coordinator is not None:
        # Issue #1049: what the thermostat supports (hvac_modes, features, min/max/step,
        # current attributes), what Climate Advisor last asked it to do, and what happened,
        # so a reporter does not have to be asked to paste thermostat details and logs.
        # Attribute redaction happens inside the builder; a failure here must not lose the
        # rest of the diagnostics file.
        try:
            # Issue #1331: the control-quality report is built in the executor, not on the event loop.
            thermostat_snapshot: Any = await async_build_diagnostic_snapshot(hass, coordinator)
            hvac_events: Any = recent_hvac_events(coordinator)
        except Exception:
            _LOGGER.warning("diagnostics: thermostat snapshot failed -- omitting from payload", exc_info=True)
            thermostat_snapshot = None
            hvac_events = None
        payload.update(
            {
                "debug_state": coordinator.debug.state(),
                "thermostat_snapshot": thermostat_snapshot,
                "recent_hvac_events": hvac_events,
                # Issue #1699: what the zone can do right now (equipment narrowed by the outdoor lockouts and the
                # season setting); thermostat_snapshot keeps showing the equipment's own capabilities.
                "zone_capability": _zone_capability(coordinator),
                # Issue #1956: watched radiator / underfloor heating runs and the learned overshoot (None: forced air)
                "emitter_observation": _call_dict(getattr(coordinator, "emitter", None), "observation_diagnostics"),
                "awake_schedule_check": _awake_schedule_check(coordinator),  # Issue #2055
                "chart_data_summary": _chart_data_summary(coordinator),
                "learning_summary": coordinator.learning.get_compliance_summary(),
                "config": _config_for_diagnostics(coordinator.config),
                "briefing_state": {
                    "sent_today": coordinator.briefing.sent_today,
                    "briefing_length": len(coordinator.briefing.full),
                },
            }
        )

    redacted: dict[str, Any] = async_redact_data(payload, TO_REDACT)
    if coordinator is None:
        return redacted
    # The settings already carry the stand-ins; the other parts quote the names (the plan, the event log, Status).
    names = _personal_names(coordinator.config, [e.title for e in all_entries if e.title != entry.title])
    out: dict[str, Any] = scrub(redacted, names, whole_words=True)
    return out


def _personal_names(config: Any, other_zones: list[str]) -> dict[str, str]:
    """Each personal text of the zone's settings and its stand-in, as ``_config_for_diagnostics`` writes it, for the
    texts that quote them. The names of the other zones (a linked room is often named after a person) too."""
    out: dict[str, str] = {}

    def add(text: Any, stand_in: Any) -> None:
        if isinstance(text, str) and text.strip():
            out.setdefault(text.strip(), str(stand_in))

    saved = saved_config(config)
    shown = _config_for_diagnostics(config)
    add(saved.get(CONF_AWAKE_SCHEDULE_ENTITY), shown.get(CONF_AWAKE_SCHEDULE_ENTITY))
    for key, fields in (
        (CONF_COMFORT_PERIODS, ("entity", "name")),
        (CONF_ROOMS, (CONF_OCCUPANCY_ENTITY, CONF_IN_USE_ENTITY, CONF_BALANCE_ENTITY, "name")),
    ):
        items = saved.get(key)
        if not isinstance(items, list):
            continue
        for item, label in zip(
            [i for i in items if isinstance(i, dict)], [i for i in shown[key] if isinstance(i, dict)], strict=True
        ):
            for field in fields:
                add(item.get(field), label.get(field))
    for index, title in enumerate(other_zones, 1):
        add(title, f"other_zone_{index}")
    return out


def _zone_capability(coordinator: Any) -> dict[str, Any] | None:
    """The coordinator's zone capability snapshot (None when it cannot say), never raising."""
    return _call_dict(getattr(coordinator, "equipment", None), "capability_snapshot")


def _call_dict(coordinator: Any, name: str) -> dict[str, Any] | None:
    """``coordinator.<name>()`` when it returns a dict, else None; never raising."""
    fn = getattr(coordinator, name, None)
    if not callable(fn):
        return None
    try:
        value = fn()
    except Exception:  # noqa: BLE001 - diagnostics must never raise
        return None
    return value if isinstance(value, dict) else None


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """HA's native config-entry diagnostics hook.

    Implementing this function is the entire deliverable for this feature — HA
    shows its own standard "Download Diagnostics" menu item automatically once
    this hook exists; no frontend code is added or maintained by this
    integration for it (confirmed via UI mocking, see docs/multi-zone-spec.md).
    """
    return await async_get_diagnostics_payload(hass, entry)
