"""What the Status chart draws, worked out from history rows and forecast hours (pure, display only).

Occupant view: the past lines come from the recorded rows as they were, the lines ahead from the forecast and the plan.
``chart_live`` collects the inputs. Nothing here reads a sensor or decides anything.
"""

from __future__ import annotations

import contextlib
import math
from datetime import date, datetime
from typing import Any, Final

from homeassistant.util import dt as dt_util

from . import zone_capability as zc
from .comfort_periods import comfort_setting
from .const import (
    CONF_FAN_MODE,
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_NATURAL_VENT_DELTA,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_NATURAL_VENT_DELTA,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    NAT_VENT_HYSTERESIS_F,
)
from .feels_like import feels_like_f, wind_speed_to_mph
from .nat_vent_cycling import compute_nat_vent_target
from .nat_vent_exit import NatVentExitInputs, NatVentExitReason, decide_nat_vent_exit
from .nat_vent_gate import NatVentGateInputs, decide_nat_vent_gate
from .nat_vent_plan import nat_vent_ceiling_breach_reached
from .ode_ceiling_guard import OdeCeilingGuardInputs, OdeCeilingGuardOutcome, decide_ode_ceiling_guard
from .schedule_times import _in_sleep_window
from .swing import measured_swing_f
from .temperature import convert_delta, display_delta, display_temp
from .timeline_surfaces import strip_covers

# Issue #1015: chart-log temperature keys that get_chart_data()'s state_log_row() converts
# from internal Fahrenheit to the display unit when building ``state_log``. These are exactly
# the keys the frontend reads straight from ``state_log`` (the pred_* overlays and the
# historical Target Band lower/upper). Deliberately NOT included: ``indoor``/``outdoor`` (read
# pre-conversion into the actual_* series, which are converted separately) and
# ``setpoint``/``nat_vent_target`` (consumed by extract_historical_effective_target() AFTER
# this conversion and converted again via _conv(e["target"]) -- converting them here would
# double-convert effective_target_history). tests/test_chart_celsius.py structurally requires
# every temperature field ChartStateLog.append() emits to be listed here or on its allowlist.
# ``indoor_primary`` (Issue #1234, hvac_action_change rows only): no frontend or post-conversion
# reader uses it (tools/thermal_replay.py reads the raw file), so it is converted like any
# display-facing temperature and a Celsius state_log never carries a stray F value.
# ``hold_lower``/``hold_upper`` (Issue #1406): the past band the frontend draws straight from state_log during a
# time-of-use bank, so converted like ``lower``/``upper``.
CHART_LOG_CONVERTED_TEMP_KEYS: Final[tuple[str, ...]] = (
    "pred_outdoor",
    "pred_indoor",
    "pred_outdoor_avg",
    "pred_indoor_avg",
    "lower",
    "upper",
    "hold_lower",
    "hold_upper",
    "indoor_primary",
    # Issue #1414: the indoor / outdoor feels-like the frontend draws straight from state_log (humidity is %, raw).
    "feelslike",
    "outdoor_feelslike",
)
# Issue #1230 R0: chart-log keys that get_chart_data() deliberately REMOVES from ``state_log``. ``indoor_sensors`` is a
# nested {entity_id: degrees F} mapping for the v4 thermal model (read from the raw file); no frontend or
# post-conversion reader uses it, so stripping (not converting) guarantees a Celsius state_log can never carry a stray F
# value and keeps the 24h/3d raw payload small. Issue #1353: ``room_temps`` ({room_id: degrees F}) is the same kind of
# field. tests/test_chart_celsius.py requires every dict kwarg here.
# Issue #1903 follow-up: ``steer_f`` (the rooms' steering offset, an F difference) is read only by the Rooms card from
# the raw rows, so it is stripped too and a Celsius state_log never carries it.
# Issue #1930: ``steer_by`` (who steered: room ids and the push, an F difference) is read only by the Rooms payload from
# the raw rows, so it is stripped too.
# Issue #1914: ``vent_on`` / ``vent_bypass`` (the ventilator's modes, 0..1) are read by the learning and the forecast
# from the raw rows only, so they stay out of the chart payload too.
CHART_LOG_STATE_LOG_STRIPPED_KEYS: Final[tuple[str, ...]] = (
    "indoor_sensors",
    "room_temps",
    "steer_f",
    "steer_by",
    "vent_on",
    "vent_bypass",
    "heat_out",  # Issue #1987: read by the nightly fits from the raw rows only
    "heat_w",  # Issue #2149: likewise, and by the heater's power now
    "near_f",  # Issue #1986: a linked room zone's main zone, read by the fits and the forecast from the raw rows only
    "near_u",
    "sunlight",  # Issue #2134: read by the nightly fits from the raw rows only
)


def band_with_commanded_window(
    band: list[dict] | None, window: tuple[datetime, float] | None, now: Any
) -> list[dict] | None:
    """``band`` with each entry's ``upper`` lowered to the commanded cool setpoint while ``window`` holds (#1694).

    ``window`` = ``(until, commanded_f)`` from ``AutomationEngine.overcool_commanded_window``: humid overcool tells
    the thermostat a cool setpoint below the band's ceiling until at most ``until``. Only the ODE's copy changes (the
    chart draws ``band`` itself); entries after ``until`` or before ``now`` are left as they are. None/empty in, out.
    """
    if not band or window is None:
        return band
    until, commanded = window
    out: list[dict] = []
    for entry in band:
        try:
            ts = dt_util.parse_datetime(str(entry.get("ts")))
            inside = ts is not None and now <= ts <= until
        except TypeError, ValueError:
            inside = False
        upper = entry.get("upper")
        if inside and isinstance(upper, int | float) and commanded < upper:
            entry = {**entry, "upper": float(commanded)}
        out.append(entry)
    return out


def swing_debug_for_display(summary: dict[str, Any], unit: str) -> dict[str, Any]:
    """The learning engine's swing audit summary (all degF) in the user's display unit (Issue #1233)."""
    out: dict[str, Any] = {"definition": summary.get("definition")}
    for mode in ("heat", "cool"):
        block = summary.get(mode) or {}
        recent = []
        for r in block.get("recent") or []:
            recent.append(
                {
                    "ts": r.get("ts"),
                    "mode": r.get("mode"),
                    "accepted": r.get("accepted"),
                    "reason": r.get("reason"),
                    "value": display_delta(r.get("value_f"), unit, 2),
                    "setpoint": display_temp(r.get("setpoint_f"), unit, 1),
                    "setpoint_age_s": r.get("setpoint_age_s"),
                    "on_indoor": display_temp(r.get("on_indoor_f"), unit, 2),
                    "off_indoor": display_temp(r.get("off_indoor_f"), unit, 2),
                    "indoor_entity": r.get("indoor_entity"),
                    "resolution": display_delta(r.get("resolution_f"), unit, 2),
                    "reading_unit": r.get("reading_unit"),
                    "trigger": r.get("trigger"),
                    "since_prev_off_s": r.get("since_prev_off_s"),
                }
            )
        out[mode] = {**block, "recent": recent}
    return out


def coast_for_display(thermal_model: dict[str, Any], mode: str, unit: str) -> dict[str, Any]:
    """Coast overshoot for the chart payload: apart from the swing, which stays the on-point hysteresis."""
    return {
        "value": display_delta(thermal_model.get(f"coast_{mode}_f"), unit, 2),
        "past_setpoint": display_delta(thermal_model.get(f"coast_{mode}_past_setpoint_f"), unit, 2),
        "count": thermal_model.get(f"observation_count_coast_{mode}", 0),
    }


def derive_predicted_setpoint(
    target_band: list[dict],
    hvac_mode: str | None,
) -> list[dict]:
    """Derive predicted setpoint list from target_band entries.

    Heat mode: lower bound; cool mode: upper bound; off/None: null.
    """
    result = []
    for entry in target_band:
        ts = entry.get("ts")
        if hvac_mode == "heat":
            sp = entry.get("lower")
        elif hvac_mode == "cool":
            sp = entry.get("upper")
        else:
            sp = None
        result.append({"ts": ts, "setpoint": sp})
    return result


def extract_historical_setpoint(log_entries: list[dict]) -> list[dict]:
    """Extract {ts, setpoint} pairs from state_log entries."""
    result = []
    for e in log_entries:
        ts = e.get("ts")
        if not ts:
            continue
        result.append({"ts": ts, "setpoint": e.get("setpoint")})
    return result


def extract_historical_target_band(log_entries: list[dict]) -> list[dict]:
    """Extract {ts, lower, upper} pairs from state_log entries (Issue #514).

    Mirrors ``extract_historical_setpoint()`` exactly — same null-safe shape via
    plain ``dict.get()``, which returns ``None`` for both an explicit ``null`` and a
    missing key. Entries persisted before this fix simply have no "lower"/"upper"
    keys at all (old ``chart_log`` schema); ``.get()`` returns ``None`` for those the
    same way it already does for setpoint on entries predating that field, requiring
    no separate "is this an old entry" branch.

    Issue #1406: a row (raw or bucketed) that carries ``hold_lower``/``hold_upper`` is drawn as that hold, the band
    the live chart drew at that time (a time-of-use bank as what the thermostat held); rows without the pair (every
    row before 0.9.6, and every row where the chart drew the band schedule) keep ``lower``/``upper``.
    """
    result = []
    for e in log_entries:
        ts = e.get("ts")
        if not ts:
            continue
        if e.get("band_off"):  # Issue #1985: every thermostat was completely off, no band was drawn
            result.append({"ts": ts, "lower": None, "upper": None})
        elif e.get("hold_lower") is not None and e.get("hold_upper") is not None:
            result.append({"ts": ts, "lower": e["hold_lower"], "upper": e["hold_upper"]})
        else:
            result.append({"ts": ts, "lower": e.get("lower"), "upper": e.get("upper")})
    return result


def extract_historical_effective_target(log_entries: list[dict]) -> list[dict]:
    """Historical (past) portion of the unified "effective target" chart line (Phase 3a).

    Per cycle: ``chart_log``'s real ``setpoint`` when present (compressor-commanded,
    genuinely source-agnostic — comfort-band and TOU banking both land here identically
    since it only reads what the thermostat's ``temperature`` attribute reads),
    else ``nat_vent_target`` when ``nat_vent_active`` was true that cycle (the real
    thermostatic value the fan was cycling around — not a band-edge approximation),
    else ``None`` only when genuinely undefined (thermostat off, no nat-vent, no
    comfort-band-active mode).

    This is the corrected replacement for the dead ``historical_setpoint``/
    ``extract_historical_setpoint()`` field (Investigation B): that field was a naive
    setpoint-only pass-through, ``None`` for 3 of chart_log's 4 write call sites (fixed
    in Phase 3a step 2 above) and always ``None`` while nat-vent was active (nat-vent
    never calls ``set_temperature``, so it never populates ``setpoint``). Kept as a
    separate function/field rather than repurposing ``extract_historical_setpoint()``
    in place — that function and its ``historical_setpoint`` API field are directly
    pinned by ``tests/test_chart_setpoint.py``'s locked band-edge-only contract and are
    left untouched for backward compatibility.
    """
    result = []
    for e in log_entries:
        ts = e.get("ts")
        if not ts:
            continue
        setpoint = e.get("setpoint")
        comfort = e.get("comfort_target")
        if comfort is not None:
            # Issue #1194 (d): the remote-sensor outer loop holds an offset, so ``setpoint`` is the COMMANDED value
            # (target + offset). The Target line is what the room is supposed to be; the commanded value is drawn as
            # its own series (``extract_historical_commanded_setpoint``). The offset is never a band change.
            target = comfort
        elif setpoint is not None:
            target = setpoint
        elif e.get("nat_vent_active"):
            target = e.get("nat_vent_target")
        else:
            target = None
        result.append({"ts": ts, "target": target})
    return result


def extract_historical_commanded_setpoint(log_entries: list[dict]) -> list[dict]:
    """Historical {ts, target} pairs of the thermostat's COMMANDED setpoint on rows where an offset was in force.

    Issue #1194 (d): rows without a ``comfort_target`` (no offset) carry ``None`` so the chart's second line only
    exists during an offset and breaks across every other stretch, exactly like the Target line's null handling.
    """
    result = []
    for e in log_entries:
        ts = e.get("ts")
        if not ts:
            continue
        result.append({"ts": ts, "target": e.get("setpoint") if e.get("comfort_target") is not None else None})
    return result


def compute_defense_lines(target_band: list[dict], zone_service: zc.ZoneService | None = None) -> list[dict]:
    """Return [{ts, heat, cool}] from target_band — both bounds for a zone that serves both families.

    Unlike derive_predicted_setpoint (single bound per hvac_mode), this always
    exposes both the heat-defense threshold (lower) and cool-defense threshold (upper)
    so the frontend can render them as always-present automation intent lines.
    Issue #1544: a family the zone does not serve defends nothing, so its line is None (the band edge stays, drawn as
    advisory from ``band_advisory``).
    """
    svc = zone_service if zone_service is not None else zc.FULL_SERVICE
    return [
        {"ts": e["ts"], "heat": e.get("lower") if svc.heat else None, "cool": e.get("upper") if svc.cool else None}
        for e in target_band
    ]


def walk_forward_regime(
    day_modes: dict[date, str],
    predicted_indoor: list[dict],
    forecast_outdoor: list[dict],
    target_band: list[dict],
    config: dict,
    occupancy_mode: str,
    thermal_model: dict | None,
    manual_override_active: bool,
    manual_override_mode: str | None,
    ceiling_threshold: float | None,
    initial_session_active: bool,
    house_stepper: Any = None,
) -> dict[str, dict]:
    """Forward-walk the real, already-validated production nat-vent gate/exit/ceiling-guard
    functions hour by hour (Issue #802), replacing the old standalone temperature-inequality
    heuristic that had no session memory and was self-defeating against nat-vent's own
    predicted cooling effect.

    All temperature inputs (``predicted_indoor``, ``forecast_outdoor``, ``target_band``,
    ``config`` values, ``ceiling_threshold``) must be in the SAME (raw, internal Fahrenheit)
    unit system — matching how ``decide_nat_vent_gate()``/``decide_nat_vent_exit()``/
    ``decide_ode_ceiling_guard()`` are already used elsewhere in this file (e.g.
    ``status.next_automation_action()``'s own nat-vent-start prediction, Issue #528).

    Per calendar day (from ``day_modes``, itself derived once via
    ``_compute_day_hvac_modes()``):
      - Day mode ``heat`` (Cold days) -> HVAC regime for the whole day; nat-vent is not
        evaluated at all — ``classifier.py`` has no window-opportunity concept for Cold
        days.
      - Day mode ``off`` (Warm/Mild) or ``cool`` (Hot) -> nat-vent-eligible. Each hour,
        in order:
          1. Resolve nat-vent's session-active state FIRST (``decide_nat_vent_exit()`` if
             currently active, ``decide_nat_vent_gate()`` if not) — this hour's result, not
             a stale one, since step 2 depends on it. Issue #878-followup: on a ``cool``
             day, the gate call's ``indoor`` input is ``comfort_cool`` (the day's
             committed AC target), not the live predicted-indoor curve — that curve can
             be pulled well below ``comfort_cool`` overnight by unrelated features (e.g.
             pre-cool banking ahead of a hotter following day), and comparing
             REACTIVATION eligibility against that banked value let banking silently
             suppress a genuine nat-vent opportunity. The exit call is unaffected (still
             reads the real predicted-indoor curve) — exit questions ("should an
             already-running session stop") are correctly answered against real/predicted state;
             only entry/reactivation questions ("should we override the day's committed
             target") are answered against the stable target. ``off`` days have no such
             committed target, so their gate call is unchanged.
          2. On an ``off`` day only: check ``decide_ode_ceiling_guard()`` using THIS
             hour's session-active state as its ``natural_vent_active`` input, scanning
             only the *remaining* predicted-indoor curve from this hour forward (matching
             production's own "if evaluated right now" semantics). On ``ESCALATE``: the
             rest of this calendar day becomes HVAC-cool regime; the nat-vent walk stops
             for the remainder of the day. A ``cool`` day skips this step entirely — it's
             semantically inapplicable (there's no "off -> cool" transition to escalate
             for a day already at "cool") and provably redundant:
             ``decide_nat_vent_exit()``'s own ``CEILING_THRESHOLD`` exit already stops
             nat-vent the moment outdoor gets too warm. Applying the persistent
             ``escalated_to_cool`` concept to Hot days would wrongly suppress a later
             same-day evening reopen — a Hot day's morning window and evening reopen are
             two independent opportunities, unlike an "off" day's single escalate-once
             pattern. A new calendar day always gets a fresh evaluation either way.

    Returns ``{ts: {"nat_vent_active": bool, "hvac_mode": str}}`` — ``hvac_mode`` is the day's
    classified mode, overridden to ``"cool"`` for hours at/after an ``off``-day escalation.
    Composition of three pre-existing, differentially-validated pure functions plus the
    day-mode lookup and the ``comfort_cool`` reactivation substitution above.
    """
    indoor_by_ts = {e["ts"]: e.get("temp") for e in predicted_indoor if e.get("ts")}
    outdoor_by_ts = {e["ts"]: e.get("temp") for e in forecast_outdoor if e.get("ts")}
    predicted_indoor_index = {e["ts"]: i for i, e in enumerate(predicted_indoor) if e.get("ts")}

    comfort_heat_raw = float(config.get("comfort_heat", DEFAULT_COMFORT_HEAT))
    sleep_heat = float(config.get("sleep_heat", comfort_heat_raw))
    saved_cool = comfort_cool = float(config.get("comfort_cool", DEFAULT_COMFORT_COOL))
    saved_ceiling = ceiling_threshold
    nat_vent_delta = float(config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA))
    hysteresis = float(config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
    fan_mode = str(config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
    aggressive_savings = bool(config.get("aggressive_savings", False))

    _tm = thermal_model or {}
    k_passive = _tm.get("k_passive")
    confidence_k_passive = _tm.get("confidence_k_passive") or _tm.get("confidence", "none")
    k_active_cool = _tm.get("k_active_cool")

    result: dict[str, dict] = {}
    session_active = initial_session_active
    current_day: date | None = None
    escalated_to_cool = False
    # Issue #948: paired fix to compute_nat_vent_plan()'s evening_open_time guard.
    # outdoor_rise_closed_today tracks whether THIS calendar day has already had an
    # OUTDOOR_RISE exit (the hourly-walk twin of nat_vent_plan's "outdoor_rise"
    # nat_vent_cutoff) -- only once that's happened is a later gate activation a
    # genuine "reopen" rather than the day's first, ordinary morning activation.
    # ceiling_breached_today tracks whether outdoor has come within
    # nat_vent_ceiling_breach_reached()'s margin of comfort_cool at any STRICTLY
    # EARLIER hour today (NOT a bare outdoor > comfort_cool -- see that function's
    # docstring for why a strict-ceiling requirement is wrong: it also rejects a
    # legitimate sub-ceiling close/reopen, the Issue #788 case this must stay
    # symmetric with). A reactivation (gate firing while outdoor_rise_closed_today
    # is True) is only honored once ceiling_breached_today is also True --
    # otherwise the gate is reacting to an ordinary pre-peak dip, not a real "got
    # too hot, now cooling back down" event (the exact spurious pre-peak reopen
    # this issue reported). Both reset on a fresh calendar day, same as
    # escalated_to_cool.
    outdoor_rise_closed_today = False
    ceiling_breached_today = False

    for entry in target_band:
        ts_str = entry.get("ts")
        if not ts_str:
            continue
        ts_dt: datetime | None = None
        with contextlib.suppress(ValueError, TypeError):
            ts_dt = datetime.fromisoformat(ts_str)
        if ts_dt is None:
            continue

        local_dt = dt_util.as_local(ts_dt) if ts_dt.tzinfo else ts_dt
        day = local_dt.date()
        if day != current_day:
            current_day = day
            escalated_to_cool = False  # a fresh calendar day gets a fresh evaluation
            outdoor_rise_closed_today = False
            ceiling_breached_today = False

        # Issue #2004: each hour is judged by the temperatures in force in it, as the live guard is. The ceiling moves
        # with a comfort period, and an hour where it moves gets a fresh evaluation.
        hour_cool = float(comfort_setting(config, "comfort_cool", DEFAULT_COMFORT_COOL, at=local_dt))
        comfort_heat_raw = float(comfort_setting(config, "comfort_heat", DEFAULT_COMFORT_HEAT, at=local_dt))
        if hour_cool != comfort_cool:
            escalated_to_cool = False
        comfort_cool = hour_cool
        ceiling_threshold = None if saved_ceiling is None else saved_ceiling + hour_cool - saved_cool

        day_mode = day_modes.get(day, "off")

        # Issue #878-followup: only "heat"-mode days (Cold — classifier.py has no
        # window-opportunity concept for them) and already-escalated hours skip
        # nat-vent evaluation entirely. "cool"-mode days (Hot) fall through to the
        # same gate/exit resolution "off" days use below — Hot days have their own
        # real, classifier-driven nat-vent eligibility (window_opportunity_morning/
        # evening) and their own real production automation behavior (AC deferred
        # while nat-vent runs), so hard-coding nat_vent_active=False for the whole
        # day (as this used to do for any day_mode != "off") made this walk-forward
        # chart simulation permanently disagree with compute_nat_vent_plan() (used
        # by the briefing) on every single Hot day.
        if day_mode == "heat" or escalated_to_cool:
            effective_mode = "cool" if escalated_to_cool else day_mode
            result[ts_str] = {"nat_vent_active": False, "hvac_mode": effective_mode}
            continue

        lower = entry.get("lower")
        upper = entry.get("upper")
        indoor = indoor_by_ts.get(ts_str)
        outdoor = outdoor_by_ts.get(ts_str)
        in_sleep_window = _in_sleep_window(local_dt, config)

        # Step 1: resolve nat-vent's session-active state for THIS hour first.
        # Runs identically for "off" (Warm/Mild) and "cool" (Hot) days — the gate/
        # exit functions are generic and already used this way in live production
        # for both.
        if session_active:
            exit_decision = decide_nat_vent_exit(
                NatVentExitInputs(
                    indoor=indoor,
                    outdoor=outdoor,
                    comfort_heat_raw=comfort_heat_raw,
                    sleep_heat=sleep_heat,
                    in_sleep_window=in_sleep_window,
                    hysteresis=hysteresis,
                    comfort_cool=comfort_cool,
                    nat_vent_delta=nat_vent_delta,
                    occupancy_mode=occupancy_mode,
                    manual_override_active=manual_override_active,
                    manual_override_mode=manual_override_mode,
                )
            )
            if exit_decision.reason != NatVentExitReason.NONE:
                session_active = False
                if exit_decision.reason == NatVentExitReason.OUTDOOR_RISE:
                    outdoor_rise_closed_today = True
        elif lower is not None and upper is not None:
            # Issue #948: once this day has already closed via an OUTDOOR_RISE exit,
            # a later gate activation is a REACTIVATION ("reopen"), not the day's
            # first, ordinary morning activation -- and per compute_nat_vent_plan()'s
            # evening_open_time guard (the briefing-side twin of this exact rule),
            # a reopen is only genuine once outdoor has actually exceeded
            # comfort_cool at an earlier hour that same day. Without this, the gate
            # reacts to an ordinary pre-peak dip (outdoor cooling briefly hours
            # before the day's real peak) and reopens hours too early -- the same
            # spurious "reopen at noon" bug reported for the briefing text, just via
            # this chart's independent hourly walk instead. A day that hasn't closed
            # yet (outdoor_rise_closed_today is False) is unaffected -- its first
            # activation is evaluated normally, unchanged.
            _reactivation_blocked = outdoor_rise_closed_today and not ceiling_breached_today
            # Issue #878-followup: for a "cool"-mode day (Hot), indoor is committed
            # to comfort_cool as its base target. The ODE-predicted indoor curve can
            # dip well below that overnight (pre-cool banking ahead of a hotter
            # following day) — comparing REACTIVATION eligibility against that
            # banked value lets an unrelated banking feature silently suppress a
            # genuine nat-vent opportunity (the exact defect reported live; see
            # compute_nat_vent_plan()'s evening_open_time fix for the briefing-side
            # twin of this same rule). "off"-mode days have no such committed
            # target — indoor is the only signal there, so they keep comparing
            # against the real predicted curve, unchanged.
            _gate_indoor = comfort_cool if day_mode == "cool" else indoor
            session_active = not _reactivation_blocked and decide_nat_vent_gate(
                NatVentGateInputs(
                    outdoor=outdoor,
                    indoor=_gate_indoor,
                    comfort_heat_raw=comfort_heat_raw,
                    sleep_heat=sleep_heat,
                    in_sleep_window=in_sleep_window,
                    comfort_cool=comfort_cool,
                    nat_vent_delta=nat_vent_delta,
                    hysteresis=hysteresis,
                    fan_mode=fan_mode,
                    aggressive_savings=aggressive_savings,
                )
            )

        # Issue #948: record a genuine ceiling breach for FUTURE hours' reactivation
        # check above -- this hour's own decision (step 1) already ran against the
        # flag's prior value, so this update only ever makes a STRICTLY LATER hour's
        # reactivation eligible, never this one. Uses nat_vent_ceiling_breach_reached()
        # (the same margin-based comparator nat_vent_plan.py's evening_open_time now
        # uses), NOT a bare outdoor > comfort_cool -- a strict-ceiling requirement
        # would also reject a legitimate sub-ceiling close/reopen pair (see that
        # function's docstring for the Issue #788 case this must stay symmetric
        # with) alongside the spurious pre-peak reopen this guard exists to reject.
        if outdoor is not None and nat_vent_ceiling_breach_reached(outdoor, comfort_cool):
            ceiling_breached_today = True

        # Step 2: ceiling-guard escalation check — only meaningful for an "off"-mode
        # day that might need to proactively commit to AC for the rest of the day.
        # A "cool"-mode day (Hot) is already at that base mode, and its own exit
        # chain's CEILING_THRESHOLD check (above) already stops nat-vent the moment
        # outdoor gets too warm — applying the persistent escalated_to_cool concept
        # to Hot days would wrongly suppress a later same-day evening reopen (a
        # Hot day's morning window and evening reopen are two separate, independent
        # opportunities in the same day, unlike an "off" day's single escalate-once
        # pattern).
        #
        # Issue #1093: a WHF/BOTH home's ceiling_threshold is only non-None when the house is sealed
        # right now (the caller holds that state forward). In a forecast hour where this walk plans a
        # nat-vent/WHF session the windows are open and the fan owns the cooling, so the guard is
        # skipped -- matching classification_fsm.py's NOT_EVALUATED_WHF_ARCHETYPE defer. Unsealed WHF
        # homes have ceiling_threshold=None and could never escalate here, so this changes nothing there.
        # Issue #1142 D7: the blower is held to the same rule -- ventilating with a window open holds the
        # thermostat Off,
        # so the guard never escalates to cool inside a planned blower session either.
        _whf_archetype_session = session_active and fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH, FAN_MODE_HVAC)
        if day_mode == "off" and not _whf_archetype_session:
            _idx = predicted_indoor_index.get(ts_str)
            _remaining_predicted_indoor = predicted_indoor[_idx:] if _idx is not None else []
            guard_decision = decide_ode_ceiling_guard(
                OdeCeilingGuardInputs(
                    predicted_indoor=_remaining_predicted_indoor,
                    hvac_mode=day_mode,
                    k_passive=k_passive,
                    confidence_k_passive=confidence_k_passive,
                    k_active_cool=k_active_cool,
                    comfort_cool=comfort_cool,
                    outdoor=outdoor,
                    indoor=indoor,
                    natural_vent_active=session_active,
                    ceiling_threshold=ceiling_threshold,
                    now=ts_dt,
                    house_stepper=house_stepper,  # Issue #1517: the walk plans what the live guard will do
                )
            )
            if guard_decision.outcome == OdeCeilingGuardOutcome.ESCALATE:
                escalated_to_cool = True
                result[ts_str] = {"nat_vent_active": False, "hvac_mode": "cool"}
                continue

        result[ts_str] = {"nat_vent_active": session_active, "hvac_mode": day_mode}

    return result


def compute_predicted_activity(
    target_band: list[dict],
    regime_by_ts: dict[str, dict],
    config: dict,
    plan_spans: list[dict] | None = None,
) -> list[dict]:
    """Per forecast hour: hvac_mode intent, fan_active, windows_recommended.

    Issue #802: ``hvac_mode`` reads the already-resolved per-hour regime map from
    ``walk_forward_regime()`` (a genuine forward walk of the real production
    decide_nat_vent_gate()/decide_nat_vent_exit()/decide_ode_ceiling_guard() functions).

    Issue #1436: ``fan_active`` and ``windows_recommended`` are the PLAN's when ``plan_spans`` is given
    (``timeline_surfaces.strip_spans``: the operation timeline's nat-vent sessions and window periods, the same spans
    the chart's faded strips draw), so the forward Target line's nat-vent tier never runs past the plan's close time.
    The chart no longer draws a strip from this field. ``plan_spans=None`` (a coordinator with no timeline, the
    degraded path) keeps the walk's nat-vent flag for both.
    """
    fan_mode = str(config.get("fan_mode", "auto"))

    result = []
    for band_entry in target_band:
        ts = band_entry.get("ts")
        if not ts:
            continue
        regime = regime_by_ts.get(ts, {})
        hvac_mode = regime.get("hvac_mode", "off")

        if plan_spans is None:
            fan_active = True if fan_mode == "on" else bool(regime.get("nat_vent_active"))
            windows_recommended = fan_active
        else:
            at: datetime | None = None
            with contextlib.suppress(TypeError, ValueError):
                at = datetime.fromisoformat(str(ts))
            in_session = at is not None and strip_covers(plan_spans, "natvent", at)
            fan_active = True if fan_mode == "on" else in_session
            windows_recommended = at is not None and strip_covers(plan_spans, "windowsplan", at)

        result.append(
            {
                "ts": ts,
                "hvac_mode": hvac_mode,
                "fan_active": fan_active,
                "windows_recommended": windows_recommended,
            }
        )
    return result


def compute_effective_target_forward(
    target_band: list[dict],
    predicted_activity: list[dict],
    hvac_mode_by_ts: dict[str, str],
    hysteresis: float,
    config: dict,
    tou_precondition_window: tuple[datetime, datetime, float, str] | None = None,
) -> list[dict]:
    """Forward (future) portion of the unified "effective target" chart line (Phase 3b).

    Per future timestamp, in priority order:
      1. The TOU banking target (``tou_precondition_window``'s resolved ``target``)
         while ``ts`` falls inside ``[precondition_start, schedule_start)`` — reusing
         Phase 2's already-cached band-schedule input verbatim, no new resolution.
      2. Else ``nat_vent_cycling.compute_nat_vent_target()``'s output — fed from this
         timestamp's own ``target_band.lower``/``.upper`` (already sleep/wake/TOU-ramp
         -aware per Phase 2) and this timestamp's in-sleep-window state — while
         ``predicted_activity[].fan_active`` is true for this timestamp (Investigation
         B's pre-existing, already-accepted forward nat-vent-active proxy; not
         re-derived or made more accurate here, per Assumption Audit #5).
      3. Else the plain active comfort-band edge for this timestamp's effective HVAC mode
         (heat: lower, cool: upper), read from ``hvac_mode_by_ts`` — a per-timestamp map
         (Issue #802) rather than one static mode for the whole forecast, so a day the
         forecast classifies differently from today, or an hour the ceiling-guard walk
         escalated to active cooling, picks the correct edge instead of a stale whole-
         forecast value. Same derivation ``derive_predicted_setpoint()`` used, now only
         the fallback tier instead of the whole answer.

    Degrades gracefully to tier 3 whenever tiers 1/2 don't apply or their inputs are
    incomplete (missing band bounds, unparseable timestamp) — never raises, never
    fabricates a value out of tier 3's band-edge range.
    """
    activity_fan_active_by_ts = {e.get("ts"): bool(e.get("fan_active")) for e in predicted_activity if e.get("ts")}

    result: list[dict] = []
    for entry in target_band:
        ts_str = entry.get("ts")
        if not ts_str:
            continue
        lower = entry.get("lower")
        upper = entry.get("upper")

        ts_dt: datetime | None = None
        with contextlib.suppress(ValueError, TypeError):
            ts_dt = datetime.fromisoformat(ts_str)

        target: float | None = None

        # Tier 1: TOU banking target.
        if tou_precondition_window is not None and ts_dt is not None:
            _window_start, _window_end, _tou_target, _tou_mode = tou_precondition_window
            if _window_start <= ts_dt < _window_end:
                target = _tou_target

        # Tier 2: nat-vent thermostatic cycling target.
        if (
            target is None
            and activity_fan_active_by_ts.get(ts_str)
            and lower is not None
            and upper is not None
            and ts_dt is not None
        ):
            in_sleep_window = _in_sleep_window(ts_dt, config)
            target = compute_nat_vent_target(
                sleep_heat=lower,
                in_sleep_window=in_sleep_window,
                comfort_heat_raw=lower,
                comfort_cool=upper,
                hysteresis=hysteresis,
            )

        # Tier 3: plain active comfort-band edge for this timestamp's effective mode.
        if target is None:
            _ts_hvac_mode = hvac_mode_by_ts.get(ts_str)
            if _ts_hvac_mode == "heat":
                target = lower
            elif _ts_hvac_mode == "cool":
                target = upper

        result.append({"ts": ts_str, "target": target})
    return result


def build_outdoor_humidity_feelslike_forecast(
    hourly_forecast: list[dict] | None, now: datetime, wind_speed_unit: str | None
) -> tuple[list[dict], list[dict]] | None:
    """Future (ts > now) outdoor humidity and feels-like points from the REAL hourly forecast (Issue #1414).

    CHART DISPLAY ONLY. ``hourly_forecast`` is ``weather.hourly`` (temperature already internal F; provider
    fields such as ``humidity`` / ``wind_speed`` kept as the weather entity reports them, wind in the entity's
    ``wind_speed_unit``). Returns ``(humidity, feelslike_f)`` as ``[{"ts", "value"}]`` lists, or None when no future
    entry carries a humidity (the provider does not forecast it: both lists are then left out of the payload).
    Feels-like follows the same NWS rule as the chart rows; a point with no defined value is omitted. Never rounded.
    """
    if not hourly_forecast:
        return None
    humidity: list[dict] = []
    feels: list[dict] = []
    carried = False
    raw_entries: list[Any] = hourly_forecast  # Any: the isinstance guard below drops malformed entries
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        dt_str: Any = entry.get("datetime") or entry.get("time")
        try:
            dt_obj = datetime.fromisoformat(dt_str)
        except ValueError, TypeError:
            continue
        local_dt = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
        try:
            if local_dt <= now:
                continue
        except TypeError:
            continue
        rh = entry.get("humidity")
        if rh is None or isinstance(rh, bool):
            continue
        try:
            rh_f = float(rh)
        except ValueError, TypeError:
            continue
        if not math.isfinite(rh_f) or not 0.0 <= rh_f <= 100.0:
            continue
        carried = True
        ts = local_dt.isoformat()
        humidity.append({"ts": ts, "value": rh_f})
        temp = entry.get("temperature") if entry.get("temperature") is not None else entry.get("temp")
        wind_mph = wind_speed_to_mph(entry.get("wind_speed"), wind_speed_unit)
        fl = feels_like_f(temp, rh_f, wind_mph)
        if fl is not None:
            feels.append({"ts": ts, "value": fl})
    if not carried:
        return None
    humidity.sort(key=lambda x: x["ts"])
    feels.sort(key=lambda x: x["ts"])
    return humidity, feels


def actual_lines(log_entries: list[dict[str, Any]], unit: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The measured ``(outdoor, indoor)`` lines in the display unit, one point per row that has a reading."""
    actual_outdoor: list[dict[str, Any]] = []
    actual_indoor: list[dict[str, Any]] = []
    for _e in log_entries:
        _ts = _e.get("ts")
        if not _ts:
            continue
        # Raw/hourly buckets use "indoor"/"outdoor"; daily buckets use "indoor_avg"/"outdoor_avg"
        _indoor = _e.get("indoor") if _e.get("indoor") is not None else _e.get("indoor_avg")
        _outdoor = _e.get("outdoor") if _e.get("outdoor") is not None else _e.get("outdoor_avg")
        if _indoor is not None:
            actual_indoor.append({"time": _ts, "temp": _indoor})
        if _outdoor is not None:
            actual_outdoor.append({"time": _ts, "temp": _outdoor})

    def _shown(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"time": p["time"], "temp": display_temp(p["temp"], unit)} for p in points]

    return _shown(actual_outdoor), _shown(actual_indoor)


def state_log_row(e: dict[str, Any], unit: str) -> dict[str, Any]:
    """A history row as the dashboard gets it: temperatures in the display unit, without the learning-only fields."""
    e = dict(e)
    for k in CHART_LOG_STATE_LOG_STRIPPED_KEYS:
        e.pop(k, None)
    for k in CHART_LOG_CONVERTED_TEMP_KEYS:
        if e.get(k) is not None:
            e[k] = display_temp(e[k], unit)
    # Back-compat: old entries written before Issue #331 lack these keys.
    # Default to False so state_log always carries both fields.
    e.setdefault("fan_running", False)
    e.setdefault("nat_vent_active", False)
    return e


def sensor_lines(log_entries: list[dict[str, Any]], unit: str) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    """The indoor sensors with a reading in these rows, in the order they first appear, and each one's line."""
    _sensor_order: list[str] = []
    _actual_by_sensor: dict[str, list[dict[str, Any]]] = {}
    for _row in log_entries:
        _row_ts = _row.get("ts")
        _readings = _row.get("indoor_sensors")
        if not _row_ts or not isinstance(_readings, dict):
            continue
        for _sid, _val in _readings.items():
            if _sid not in _sensor_order:
                _sensor_order.append(_sid)
            if _val is not None:
                _actual_by_sensor.setdefault(_sid, []).append({"time": _row_ts, "temp": display_temp(_val, unit)})
    return [sid for sid in _sensor_order if sid in _actual_by_sensor], _actual_by_sensor


def thermal_model_view(thermal_model: dict[str, Any], unit: str) -> dict[str, Any]:
    """What the thermostat model learned, for the dashboard: rates and swing in the display unit."""
    return {
        "confidence": thermal_model.get("confidence", "none"),
        "observation_count_heat": thermal_model.get("observation_count_heat", 0),
        "observation_count_cool": thermal_model.get("observation_count_cool", 0),
        "heating_rate": (
            convert_delta(thermal_model["heating_rate_f_per_hour"], unit)
            if thermal_model.get("heating_rate_f_per_hour") is not None
            else None
        ),
        "cooling_rate": (
            convert_delta(thermal_model["cooling_rate_f_per_hour"], unit)
            if thermal_model.get("cooling_rate_f_per_hour") is not None
            else None
        ),
        "unit": unit,
        "learning_health": thermal_model.get("learning_health", {}),
        "confidence_k_passive": thermal_model.get("confidence_k_passive", "none"),
        "k_passive": thermal_model.get("k_passive"),
        "k_vent_window": thermal_model.get("k_vent_window"),
        "k_vent_fan": thermal_model.get("k_vent_fan"),
        "k_vent_mech": thermal_model.get("k_vent_mech"),  # Issue #1914
        "k_vent_bypass": thermal_model.get("k_vent_bypass"),
        "k_solar": (
            convert_delta(thermal_model["k_solar"], unit) if thermal_model.get("k_solar") is not None else None
        ),
        "avg_r_squared_passive": thermal_model.get("avg_r_squared_passive"),
        "last_observation_date": thermal_model.get("last_observation_date"),
        "observation_count_passive": thermal_model.get("observation_count_passive", 0),
        "observation_count_vent_window": thermal_model.get("observation_count_vent_window", 0),
        "observation_count_vent_fan": thermal_model.get("observation_count_vent_fan", 0),
        "observation_count_vent_mech": thermal_model.get("observation_count_vent_mech", 0),
        "observation_count_vent_bypass": thermal_model.get("observation_count_vent_bypass", 0),
        "observation_count_solar": thermal_model.get("observation_count_solar", 0),
        "swing_heat": display_delta(thermal_model.get("swing_heat_f_display", 1.5), unit, 2),
        "swing_cool": display_delta(thermal_model.get("swing_cool_f_display", 1.5), unit, 2),
        # Issue #1477 owner decision: the MEASURED (unrounded) swing the bedroom loop acts on, next to the
        # rounded-up swing above (detectors, thermostat model). Same default when nothing is learned.
        "swing_heat_raw": display_delta(measured_swing_f(thermal_model, "heat"), unit, 2),
        "swing_cool_raw": display_delta(measured_swing_f(thermal_model, "cool"), unit, 2),
        "swing_heat_measured": thermal_model.get("swing_heat_f") is not None,
        "swing_cool_measured": thermal_model.get("swing_cool_f") is not None,
        # Issue #1234: reading granularity (the swing is +/- resolution/2) and the stop point
        # (kept separate from the swing; None until a cycle with an unchanged setpoint ends).
        "swing_heat_resolution": display_delta(thermal_model.get("swing_heat_resolution_f", 0.0), unit, 2),
        "swing_cool_resolution": display_delta(thermal_model.get("swing_cool_resolution_f", 0.0), unit, 2),
        "swing_heat_off_point": (
            display_delta(thermal_model["swing_heat_off_point_f"], unit, 2)
            if thermal_model.get("swing_heat_off_point_f") is not None
            else None
        ),
        "swing_cool_off_point": (
            display_delta(thermal_model["swing_cool_off_point_f"], unit, 2)
            if thermal_model.get("swing_cool_off_point_f") is not None
            else None
        ),
        "observation_count_swing_heat": thermal_model.get("observation_count_swing_heat", 0),
        "observation_count_swing_cool": thermal_model.get("observation_count_swing_cool", 0),
        "confidence_swing_heat": thermal_model.get("confidence_swing_heat", "none"),
        "confidence_swing_cool": thermal_model.get("confidence_swing_cool", "none"),
        # Issue #1233: how the swing was learned (recent cycles + inputs, reject counts) and what
        # it means, plus the coast overshoot - reported apart from the swing.
        "swing_debug": swing_debug_for_display(thermal_model.get("swing_debug") or {}, unit),
        "coast_heat": coast_for_display(thermal_model, "heat", unit),
        "coast_cool": coast_for_display(thermal_model, "cool", unit),
        "solar_phase_offset_h": thermal_model.get("solar_phase_offset_h"),
    }
