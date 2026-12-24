"""Read-only REST views for the new dashboard (Issue #1230 R5).

``GET /api/climate_advisor/settings_extra`` carries what the new dashboard shows that no other endpoint
does: which settings differ from their defaults, the time-of-use cost schedules, each room's own settings (Issue
#1911), whether the GitHub issue integration is set up, and whether saved settings are waiting for a reload (the
shell's banner).

Registration is deliberately NOT done here (R5 does not touch ``api.py`` / ``__init__.py``); at merge
time add ``DASHBOARD_VIEWS`` next to ``API_VIEWS`` where the views are registered
(``for view_cls in (*API_VIEWS, *DASHBOARD_VIEWS):`` in ``__init__.py``).

Nothing here writes anything, and no secret leaves the server: the GitHub token is reduced to
``token_set`` and the repository name is the one the options flow already shows.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from . import log_capture
from .api import _ambiguous_zone_payload, _error_body, _get_coordinator
from .awake_schedule_live import AwakeScheduleLive
from .comfort_periods import stored_periods
from .const import CONF_GITHUB_REPO, CONF_GITHUB_TOKEN, CONFIG_METADATA, DOMAIN
from .room_steering import CONF_SCHEDULE_END, CONF_SCHEDULE_START, WHEN_SCHEDULE, parse_clock, room_drives, room_when
from .room_targets import room_settings_view
from .rooms import room_has_fireplace, stored_rooms
from .schedule_week import zone_schedule_week
from .scheduler import DURING_LOWER, SCHEDULE_TEMP_FIELDS, schedule_from_dict, schedule_to_dict
from .temperature import FAHRENHEIT, UNIT_SYMBOL, display_delta, display_temp

if TYPE_CHECKING:
    from .early_start_live import EarlyStartLive

API_SETTINGS_EXTRA = "/api/climate_advisor/settings_extra"


def default_for(key: str, meta: dict[str, Any]) -> Any:
    """The shipped default for ``key`` (internal units), or None when it has none.

    The only source is ``CONFIG_METADATA[key]["default"]`` (#1230 R5c: one registry; keys with no
    meaningful default carry ``no_default``). ``tests/test_config_metadata.py`` guards completeness.
    """
    return meta.get("default")


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) < 1e-9
    return str(a) == str(b)


def _display(value: Any, meta: dict[str, Any], unit: str) -> tuple[Any, str | None]:
    """Mirror ClimateAdvisorConfigView's display transforms for a default value."""
    transform = meta.get("display_transform")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if transform == "seconds_to_minutes":
            return value // 60, None
        if transform in ("temp_abs", "temp_delta"):
            convert = display_temp if transform == "temp_abs" else display_delta
            return convert(value, unit), UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT])
    return value, None


def _clock(value: object) -> str | None:
    """A stored ``HH:MM[:SS]`` as ``HH:MM``; None when it is missing or not a time."""
    parsed = parse_clock(value)
    return f"{parsed.hour:02d}:{parsed.minute:02d}" if parsed is not None else None


def room_settings_entry(room: dict[str, Any], unit: str) -> dict[str, Any]:
    """One room's settings as the Settings tab shows them (Issue #1911): read-only, each field already resolved to
    the value in force (a missing field is its default), the target offset in ``unit`` (a difference).

    ``drives`` is None for an advice-only room (then ``when`` and the schedule are None too). The in-use signal is
    ``room_targets.room_in_use_entity``, so a room saved before 1.0.40 shows its steering ``occupancy_entity``.
    """
    drives = room_drives(room)
    when = room_when(room) if drives is not None else None
    on_schedule = when == WHEN_SCHEDULE
    sensor = room.get("sensor")
    return {
        "name": str(room.get("name") or ""),
        "sensor": sensor if isinstance(sensor, str) and sensor else None,
        "drives": drives,
        "when": when,
        "schedule_start": _clock(room.get(CONF_SCHEDULE_START)) if on_schedule else None,
        "schedule_end": _clock(room.get(CONF_SCHEDULE_END)) if on_schedule else None,
        **room_settings_view(room, unit),
        "fireplace": room_has_fireplace(room),  # Issue #1920
        "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
    }


def build_settings_extra(
    config: dict[str, Any], early: EarlyStartLive | None = None, awake: AwakeScheduleLive | None = None
) -> dict[str, Any]:
    """Pure builder (unit-testable without a coordinator). ``early``: the zone's "Start early" schedules; ``awake``:
    its awake schedule."""
    unit = config.get("temp_unit", FAHRENHEIT)
    changed: dict[str, Any] = {}
    for key, meta in CONFIG_METADATA.items():
        if meta.get("sensitive") or key == "notify_service":
            continue
        default = default_for(key, meta)
        current = config.get(key)
        if default is None or current is None or isinstance(current, (list, dict)):
            continue
        if not _same(current, default):
            shown, sym = _display(default, meta, unit)
            entry: dict[str, Any] = {"default": shown}
            if sym:
                entry["unit"] = sym
            changed[key] = entry

    # Issues #1558/#1565: the stored form from the one schedule field list (optional fields appear only when set).
    # Issue #1984: the pre-heat / pre-cool limits (stored °F) in the zone's unit, with the unit symbol when one is set.
    schedules = []
    for s in config.get("schedules") or []:
        parsed = schedule_from_dict(s)
        if parsed is not None:
            row = schedule_to_dict(parsed)
            for key in SCHEDULE_TEMP_FIELDS:
                if row.get(key) is not None:
                    row[key] = display_temp(float(row[key]), unit)
                    row["unit"] = UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT])
            # Issue #1984 (part B): a Lower period's "Lower by" in the zone's unit (a difference), default included.
            row.pop("lower_by_f", None)
            if parsed.during_period == DURING_LOWER:
                row["lower_by"] = display_delta(float(parsed.lower_by_f), unit)
                row["unit"] = UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT])
            schedules.append(row)

    repo = config.get(CONF_GITHUB_REPO) or ""
    return {
        "changed": changed,
        "schedules": schedules,
        # Issue #2004: the comfort periods in priority order, and the 7-day calendar.
        "comfort_periods": [
            {
                "name": p.name,
                "entity": p.entity,
                "heat": display_temp(p.heat, unit),
                "cool": display_temp(p.cool, unit),
                "start_early": p.start_early,
                "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
            }
            for p in stored_periods(config)
        ],
        # The fixed minutes "Start early" uses while this home is not learned well enough yet (None: learned, or off).
        "start_early_fixed_minutes": early.learning_lead() if early is not None and early.asked_for else None,
        "schedule_week": zone_schedule_week(config),
        # Issue #2055: where the wake-up time and bedtime come from, and what looks wrong in the awake schedule.
        "sleep_times": awake.view() if awake is not None else None,
        "rooms": [room_settings_entry(room, unit) for room in stored_rooms(config)],
        "github": {
            "repo": repo,
            "token_set": bool(config.get(CONF_GITHUB_TOKEN)),
            "configured": bool(repo and config.get(CONF_GITHUB_TOKEN)),
        },
    }


def _reload_needed(hass: Any, entry_id: str) -> bool:
    """True while the "reload needed" Repairs issue is open for this zone (saved-but-pending settings)."""
    if not entry_id:
        return False
    try:
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

        return ir.async_get(hass).async_get_issue(DOMAIN, f"reload_needed_{entry_id}") is not None
    except Exception:  # noqa: BLE001 - a banner hint must never break the Settings tab
        return False


class ClimateAdvisorSettingsExtraView(HomeAssistantView):
    """GET /api/climate_advisor/settings_extra - changed-from-default, TOU schedules, rooms, GitHub status."""

    url = API_SETTINGS_EXTRA
    name = "api:climate_advisor:settings_extra"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        coordinator, ambiguous_refused = _get_coordinator(hass, request)
        if ambiguous_refused:
            return self.json(_ambiguous_zone_payload(hass), status_code=400)
        if not coordinator:
            return self.json(_error_body(hass, "not_loaded"), status_code=503)
        with log_capture.zone_scope(coordinator.zone_label):
            payload = build_settings_extra(coordinator.config, coordinator.early, coordinator.awake)
            payload["reload_needed"] = _reload_needed(hass, getattr(coordinator, "_entry_id", ""))
            return self.json(payload)


DASHBOARD_VIEWS = [ClimateAdvisorSettingsExtraView]
