"""Each feature's live state in one place (Issues #1943, #2179).

Occupant view: the assistant ("why is it cooler right now?") and the Debug page's *Features now* say the same thing
about a feature, because both read it here. Every read is tolerant (a description never fails on one field) and a
feature the zone does not use is left out. The texts are English: AI input, and the Debug page's values.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Final, NamedTuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import (
    api,
    i18n,
    linked_zones_live,
    room_balance,
    zone_registry,
)
from . import assistant_helper as ah
from . import emitter_limiter as el
from . import feature_watch as fw
from .arrival_window_live import ArrivalWindowLive
from .blower_learning import WOULD_HELP_KEY
from .comfort_periods import active_period
from .const import (
    ATTR_LEARNING_SUGGESTIONS,
    CONF_BACKUP_TAKEOVER,
    CONF_COOL_LOCKOUT_OUTDOOR_TEMP,
    CONF_EMITTER_OVERSHOOT_CONTROL,
    CONF_FAN_MODE,
    CONF_FIREPLACE_ROOM_SENSOR,
    CONF_HEAT_LOCKOUT_OUTDOOR_TEMP,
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
)
from .current_hold import linked_sentence_msg
from .feature_watch_live import FeatureWatchLive
from .heating_demand import REASON_HEATING_OFF as HEATING_DEMAND_OFF
from .heating_demand_live import heating_demand_now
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
from .rooms import BEDROOM_SENSOR_STEER_ID, fire_room, stored_rooms
from .runtime_today import KEY_COOLING, KEY_FAN, KEY_HEATING
from .safety_hold import AWAY_STRATEGY_SETBACK, away_strategy
from .schedule_times import CONF_WAKE_TIME, DEFAULT_SCHEDULE_TIMES, normalize_schedule_time, schedule_time
from .scheduler import DURING_OFF
from .setpoint_combinations import (
    safety_limits,
)
from .source_router import normalize_backup_takeover, second_source_of
from .temperature import FAHRENHEIT, UNIT_SYMBOL, display_delta, display_temp
from .ventilation import ventilation_configured, ventilation_fractions

_LOGGER = logging.getLogger(__name__)

HIGH_COST_PERIODS_MAX = 6  # Issue #2098: enough for two days of several periods, small in the answer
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


def blower_balancing(hass: HomeAssistant, entry: ConfigEntry, coordinator: Any) -> dict[str, Any] | None:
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


def read_view(obj: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """``obj.name(*args, **kwargs)``, or None when it is missing or fails (a description never fails on one field)."""
    fn = getattr(obj, name, None)
    if not callable(fn):
        return None
    try:
        return fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 - a description never fails on one field
        _LOGGER.debug("describe_zone: %s unavailable", name, exc_info=True)
        return None


def _entity_text(texts: Mapping[str, str], path: str, code: str) -> str:
    """An entity translation's English text (``entity.<path>.<code>``), or the code itself."""
    return texts.get(f"{_ENTITY_PREFIX}{path}.{code}") or code


def feature_states(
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
    blocks = read_view(getattr(coordinator, "outdoor_air", None), "blocks")
    if isinstance(blocks, list) and blocks:
        reason_path = "binary_sensor.windows_recommended.state_attributes.reason.state"
        out["outdoor_air_blocked_by"] = [
            _entity_text(texts, reason_path, _WINDOW_REASON_OF_BLOCK.get(str(b), str(b))) for b in blocks
        ]
    held = read_view(getattr(coordinator, "fan", None), "nat_vent_held_by")
    if isinstance(held, str) and held:
        out["fan_held"] = i18n.render_en(i18n.Msg(f"dashboard.status.fan_held_{held}", name="The whole-house fan"))
    if (whf := _whf_recommended(coordinator, texts)) is not None:
        out["whole_house_fan_recommended"] = whf
    climate = config.get("climate_entity")
    second = second_source_of(config, climate if isinstance(climate, str) else "", CONF_SECOND_CLIMATE_ENTITY)
    if second is not None:
        use = read_view(getattr(coordinator, "sources", None), "heat_source_setting")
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
    coming = read_view(getattr(coordinator, "away_off", None), "coming")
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
    hold = read_view(getattr(coordinator, "target_band", None), "current_hold")
    if hold is None:
        return None
    writes = read_view(getattr(coordinator, "automation_engine", None), "tou_bank_gates_pass") is True
    enabled = bool(getattr(coordinator, "_automation_enabled", True))
    return ah.night_temperatures(
        hold.band, in_control=writes and enabled, unit=str(config.get("temp_unit", FAHRENHEIT))
    )


def with_main_name(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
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
    note = read_view(getattr(zone, "target_band", None), "linked_note")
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
    view = read_view(engine, "away_off_view") if engine is not None else None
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
        exposure = read_view(getattr(coordinator, "away_off", None), "exposure")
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
    view = read_view(getattr(coordinator, "sources", None), "outage_view")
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
    view = read_view(getattr(coordinator, "tou", None), "high_cost_hours_ahead")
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
    view = read_view(getattr(coordinator, "emitter", None), "runs_view")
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
    signal = read_view(getattr(coordinator, "signals", None), "whole_house_fan_recommendation")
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
    status = read_view(getattr(coordinator, "fireplace", None), "status")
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
    rec = read_view(getattr(coordinator, "signals", None), "ventilation_recommendation")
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
    status = read_view(getattr(coordinator, "learning_pause", None), "status")
    if isinstance(status, dict):
        out["thermal_learning_switch"] = "on" if status.get("switch_on") else "off"
        reasons = [str(r) for r in status.get("reasons") or []]
        out["learning_now"] = not reasons
        if reasons:
            out["not_learning_because"] = [_NOT_LEARNING_BECAUSE.get(r, r) for r in reasons]
    if read_view(getattr(coordinator, "thermostat", None), "no_report_notice"):
        out["cannot_learn"] = _CANNOT_LEARN_SPEED  # Issue #2104, as the setup check says
    suggestions = data.get(ATTR_LEARNING_SUGGESTIONS)
    out["pending_suggestions"] = len(suggestions) if isinstance(suggestions, list) else 0
    return out


# ---- the Debug page's "Features now" (Issue #2179) ----


class Feature(NamedTuple):
    """One feature on the Debug page: its ``feature_states`` fields, the setting that says a zone uses it (an
    ``assistant_helper.OPTIONAL_FEATURES`` id) for one that only answers while it acts, and what ``feature_watch`` calls
    it when it is watched."""

    id: str
    states: tuple[str, ...] = ()
    guide: str | None = None
    watched: tuple[str, ...] = ()


#: Every field of ``feature_states`` and every optional feature is in here or in ``NOT_ON_DEBUG``
#: (tests/test_feature_states_2179.py), so a new feature cannot be left off the Debug page.
FEATURES: Final[tuple[Feature, ...]] = (
    Feature("night", ("night_temperatures", "bedroom_sensor_in_charge"), "bedroom_sensor"),
    Feature("awake_schedule", (), "awake_schedule"),
    Feature("comfort_period", ("comfort_period",), "comfort_periods", (fw.COMFORT_PERIOD,)),
    Feature("start_early", ("starting_early",), None, (fw.START_EARLY,)),
    Feature("arrival", ("arrival_window",)),
    Feature(
        "high_cost",
        ("time_of_use_period", "high_cost_hours", "preheat_limited_to", "precool_limited_to"),
        "time_of_use",
        (fw.HIGH_COST,),
    ),
    Feature("away_off", ("away_off", "delay_after_leaving"), None, (fw.AWAY_OFF,)),
    Feature("safe_temperatures", ("safety_limits",)),
    Feature("outdoor_limits", (), None, (fw.NO_HEAT, fw.NO_COOL)),
    Feature("linked_zones", ("linked_zones",), None, (fw.LINKED_WAIT, fw.LINKED_TEST)),
    Feature("two_thermostats", ("heat_source",), "two_thermostats"),
    Feature("commands", (), None, (fw.REFUSING,)),
    Feature("room_steering", ("steering",), "room_steering"),
    Feature("blower_balancing", ("blower_balancing",)),
    Feature("radiators", ("radiant_overshoot_control", "radiator_runs")),
    Feature("heating_demand", ("heating_demand",)),
    Feature("fireplace", ("fireplace",), "fireplace"),
    Feature("whole_house_fan", ("whole_house_fan_recommended", "fan_held"), "whole_house_fan"),
    Feature("outdoor_air", ("outdoor_air_blocked_by",), "outdoor_air"),
    Feature("ventilator", ("ventilator",), "ventilator"),
    Feature("ran_today", ("ran_today",)),
    Feature("learning", ("learning",)),
)
#: Optional features the Debug page shows in a group of their own, or that never act on the house.
NOT_ON_DEBUG: Final[dict[str, str]] = {
    "occupancy": "the Occupancy group",
    "doors_windows": "the Doors, windows & pause group",
    "rooms": "room steering and the blower are listed; the rooms themselves are on Analysis",
    "high_cost_hours": "part of high_cost",
    "cost_estimate": "a number in Analysis > Days",
}


def _acts(feature: Feature, states: Mapping[str, Any], acting: Mapping[str, Any]) -> bool | None:
    """Whether a feature acts on the house now; None when that question has no answer for it."""
    if feature.watched:
        return any(name in acting for name in feature.watched)
    own = states.get(feature.states[0]) if feature.states else None
    if feature.id == "arrival":
        return isinstance(own, Mapping) and own.get("state") == "preparing"
    if feature.id == "fireplace" and isinstance(own, Mapping):
        return own.get("burning") is True
    if feature.id == "ventilator" and isinstance(own, Mapping):
        return own.get("running") is True
    if feature.id == "blower_balancing" and isinstance(own, Mapping):
        return own.get("running_to_balance") is True or own.get("testing") is True
    if feature.id == "radiators" and isinstance(own, Mapping):
        return own.get("acting") is not None
    if feature.id == "room_steering" and isinstance(own, Mapping):
        return own.get("who_steers") not in (_WHO_STEERS[room_balance.WHO_MAIN], _WHO_STEERS[room_balance.WHO_AWAY])
    return None


def _used(feature: Feature, coordinator: Any, config: Mapping[str, Any], states: Mapping[str, Any]) -> bool:
    """Whether the zone uses a feature now."""
    if any(key in states for key in feature.states):
        return True
    if feature.guide is not None and ah.OPTIONAL_FEATURES[feature.guide](config):
        return True
    if feature.id == "start_early":
        return getattr(getattr(coordinator, "early", None), "asked_for", False) is True
    if feature.id == "outdoor_limits":
        keys = (CONF_HEAT_LOCKOUT_OUTDOOR_TEMP, CONF_COOL_LOCKOUT_OUTDOOR_TEMP)
        return any(config.get(key) is not None for key in keys)
    return False


def features_now(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: Any, texts: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """The Debug page's rows: each feature the zone uses (``id``), whether it acts on the house now (``acting``: True,
    False, or None when that question has no answer), since when, and its fields in English."""
    config = entry.data
    data = getattr(coordinator, "data", None) or {}
    states = feature_states(hass, entry, coordinator, data, texts or {})
    if (blower := blower_balancing(hass, entry, coordinator)) is not None:
        states["blower_balancing"] = blower
    watch = getattr(coordinator, "feature_watch", None)
    acting = watch.acting if isinstance(watch, FeatureWatchLive) else {}
    rows: list[dict[str, Any]] = []
    for feature in FEATURES:
        on = [name for name in feature.watched if name in acting]
        if not on and not _used(feature, coordinator, config, states):
            continue
        details = {key: states[key] for key in feature.states if key in states}
        if feature.id in ("outdoor_limits", "linked_zones") and on:
            details["now"] = [_WATCHED_EN[name] for name in on]
        rows.append(
            {
                "id": feature.id,
                "acting": _acts(feature, states, acting),
                "since": min(acting[name].since for name in on).isoformat() if on else None,
                "details": details,
            }
        )
    return rows


_WATCHED_EN: Final = {
    fw.NO_HEAT: "no heating: it is warmer outdoors than the limit",
    fw.NO_COOL: "no cooling: it is colder outdoors than the limit",
    fw.LINKED_WAIT: "waiting for a linked zone",
    fw.LINKED_TEST: "waiting for a test of a linked zone's heater or cooler",
}
