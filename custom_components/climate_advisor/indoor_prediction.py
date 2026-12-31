"""The indoor temperature ahead by the first model (v3): the physics step, the day's modes and the curve (pure).

Occupant view: the predicted indoor line of a home that uses the v3 engine, and the plain schedule estimate every home
gets while its engine is still learning. The planning cycle calls it once, the chart and the plan of the day for what
they try out. The Standard model (v4) and the radiator / underfloor model have their own predictors.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from . import ventilation as vent_input  # Issue #1914
from . import window_span
from . import zone_capability as zc
from .automation import compute_pre_cool_target, resolve_pre_cool_modifier_for_night
from .comfort_family_decision import (
    COMFORT_MIN_ARMING_MARGIN_F,
    ComfortFamilyInputs,
    ComfortFamilyOutcome,
    decide_comfort_family,
)
from .const import (
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_SETBACK_HEAT,
    OCCUPANCY_HOME,
    THERMAL_BUCKET_INTERP_HALF_F,
    THERMAL_COLD_BUCKET_LIMIT_F,
    THERMAL_MILD_BUCKET_LIMIT_F,
    THERMAL_SOLAR_DAYTIME_END_H,
    THERMAL_SOLAR_DAYTIME_START_H,
    THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT,
    THRESHOLD_HOT,
    THRESHOLD_MILD,
    THRESHOLD_WARM,
)
from .outdoor_curve import _synthesize_hourly_day
from .schedule_times import CONF_WAKE_TIME, schedule_time
from .target_band import _compute_target_band_schedule
from .thermal_confidence import physics_eligibility

_LOGGER = logging.getLogger(__name__)


def _compute_thermal_factors(chart_entries: list[dict]) -> dict:
    """Compute thermal lag and conditional differential from historical chart data.

    Returns:
        {
            "time_lag_hours": float,
            "cold_diff": float,    # indoor-outdoor when outdoor < THERMAL_COLD_BUCKET_LIMIT_F
            "mild_diff": float,    # THERMAL_COLD_BUCKET_LIMIT_F <= outdoor < THERMAL_MILD_BUCKET_LIMIT_F
            "warm_diff": float,    # indoor-outdoor when outdoor >= THERMAL_MILD_BUCKET_LIMIT_F
            "has_data": bool,
        }
    """
    valid = [e for e in chart_entries if e.get("indoor") is not None and e.get("outdoor") is not None]
    if len(valid) < 20:
        return {
            "time_lag_hours": 1.0,
            "cold_diff": 15.0,
            "mild_diff": 8.0,
            "warm_diff": 0.0,
            "has_data": False,
        }

    # Time lag: cross-correlation of consecutive outdoor vs indoor changes
    outdoors = [e["outdoor"] for e in valid]
    indoors = [e["indoor"] for e in valid]
    d_out = [outdoors[i + 1] - outdoors[i] for i in range(len(outdoors) - 1)]
    d_in = [indoors[i + 1] - indoors[i] for i in range(len(indoors) - 1)]
    best_lag, best_score = 0, float("-inf")
    for lag in range(min(5, len(d_out))):
        score = sum(d_out[i] * d_in[i + lag] for i in range(len(d_out) - lag))
        if score > best_score:
            best_score, best_lag = score, lag

    # Conditional differential from HVAC-idle entries
    idle_hvac = {"", "idle", "off"}
    buckets: dict[str, list[float]] = {"cold": [], "mild": [], "warm": []}
    for e in valid:
        if str(e.get("hvac", "")).lower() not in idle_hvac:
            continue
        delta = e["indoor"] - e["outdoor"]
        outdoor = e["outdoor"]
        if outdoor < THERMAL_COLD_BUCKET_LIMIT_F:
            buckets["cold"].append(delta)
        elif outdoor < THERMAL_MILD_BUCKET_LIMIT_F:
            buckets["mild"].append(delta)
        else:
            buckets["warm"].append(delta)

    def _median(vals: list[float], fallback: float) -> float:
        if len(vals) < 3:
            return fallback
        s = sorted(vals)
        return s[len(s) // 2]

    return {
        "time_lag_hours": float(best_lag),
        "cold_diff": round(_median(buckets["cold"], 15.0), 1),
        "mild_diff": round(_median(buckets["mild"], 8.0), 1),
        "warm_diff": round(_median(buckets["warm"], 0.0), 1),
        "has_data": True,
    }


def _outdoor_conditional_diff(outdoor: float, thermal_factors: dict) -> float:
    """Return the learned indoor-outdoor differential for a given outdoor temp.

    Linear interpolation over ±THERMAL_BUCKET_INTERP_HALF_F transition zones at bucket
    boundaries (THERMAL_COLD_BUCKET_LIMIT_F, THERMAL_MILD_BUCKET_LIMIT_F) eliminates the
    hard jump that occurs when outdoor crosses a threshold.
    """
    cold: float = thermal_factors.get("cold_diff", 15.0)
    mild: float = thermal_factors.get("mild_diff", 8.0)
    warm: float = thermal_factors.get("warm_diff", 0.0)

    _cold_lo = THERMAL_COLD_BUCKET_LIMIT_F - THERMAL_BUCKET_INTERP_HALF_F
    _cold_hi = THERMAL_COLD_BUCKET_LIMIT_F + THERMAL_BUCKET_INTERP_HALF_F
    _mild_lo = THERMAL_MILD_BUCKET_LIMIT_F - THERMAL_BUCKET_INTERP_HALF_F
    _mild_hi = THERMAL_MILD_BUCKET_LIMIT_F + THERMAL_BUCKET_INTERP_HALF_F

    if outdoor <= _cold_lo:
        return cold
    elif outdoor < _cold_hi:
        frac = (outdoor - _cold_lo) / (2 * THERMAL_BUCKET_INTERP_HALF_F)
        return cold + frac * (mild - cold)
    elif outdoor <= _mild_lo:
        return mild
    elif outdoor < _mild_hi:
        frac = (outdoor - _mild_lo) / (2 * THERMAL_BUCKET_INTERP_HALF_F)
        return mild + frac * (warm - mild)
    else:
        return warm


def _simulate_indoor_physics(
    t_start: float,
    t_outdoor: float,
    k_passive: float,
    k_active: float | None,
    dt_hours: float,
    setpoint: float | None,
    *,
    comfort_heat: float,
    comfort_cool: float,
    hvac_mode: str | None = None,
    clamp_bound: float | None = None,
) -> float:
    """Advance indoor temperature by dt_hours using the two-parameter ODE.

    dT/dt = k_passive * (T - T_outdoor) + Q
    Q = k_active when HVAC is driving toward setpoint, 0 otherwise.

    Pass hvac_mode="heat" or "cool" for correct behavior with sleep setback setpoints
    (sleep_heat < comfort_heat). When hvac_mode is None, falls back to threshold
    inference — only valid for comfort-range setpoints.

    clamp_bound: overrides the overshoot/undershoot clamp target (normally `setpoint`).
    Defaults to None, which preserves the original clamp-to-setpoint behavior used by
    the production predicted-indoor forecast. Callers that need to model a real
    hysteresis band (e.g. a simulated thermostat allowing overshoot to
    setpoint+deadband before shutting off) pass the deadband-adjusted bound instead.
    """
    import math

    k_p = k_passive
    q = 0.0
    if setpoint is not None and k_active is not None:
        if hvac_mode == "heat":
            if t_start < setpoint:
                q = abs(k_active)
        elif hvac_mode == "cool":
            if t_start > setpoint:
                q = -abs(k_active)
        else:
            # legacy: threshold inference — backward-compat for callers without hvac_mode
            if setpoint >= comfort_heat and t_start < setpoint:
                q = abs(k_active)  # heating: always positive
            elif setpoint <= comfort_cool and t_start > setpoint:
                q = -abs(k_active)  # cooling: always negative

    exp_kp = math.exp(k_p * dt_hours)
    t_next = (
        t_outdoor + (t_start - t_outdoor) * exp_kp + (q / k_p) * (exp_kp - 1) if k_p != 0 else t_start + q * dt_hours
    )

    # Clamp: heating won't overshoot the bound; cooling won't undershoot it.
    # clamp_bound defaults to setpoint (original behavior) when not overridden.
    _bound = setpoint if clamp_bound is None else clamp_bound
    if _bound is not None:
        if q > 0:
            t_next = min(t_next, _bound)
        elif q < 0:
            t_next = max(t_next, _bound)
    return t_next


def _solar_factor(
    local_hour: int,
    phase_offset_h: float = THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT,
) -> float:
    """Return a 0–1 solar intensity factor for the given local hour.

    phase_offset_h shifts the effective peak: effective_hour = local_hour − offset.
    With offset=0 the peak is at local hour 13. With the default offset=2 the peak
    is at local hour 15 (3pm), matching typical thermal-mass lag.
    """
    try:
        h = int(local_hour)
    except TypeError, ValueError:
        return 0.0
    effective_hour = h - int(round(phase_offset_h))
    if effective_hour < THERMAL_SOLAR_DAYTIME_START_H or effective_hour >= THERMAL_SOLAR_DAYTIME_END_H:
        return 0.0
    span = (THERMAL_SOLAR_DAYTIME_END_H - THERMAL_SOLAR_DAYTIME_START_H) / 2.0
    return math.sin(math.pi * (effective_hour - THERMAL_SOLAR_DAYTIME_START_H) / (span * 2))


def _simulate_indoor_physics_v3(
    t_start: float,
    t_outdoor: float,
    k_passive: float,
    k_active: float | None,
    dt_hours: float,
    setpoint: float | None,
    *,
    comfort_heat: float,
    comfort_cool: float,
    k_solar: float | None = None,
    solar_factor: float = 0.0,
    hvac_mode: str | None = None,
) -> float:
    """Advance indoor temperature using the v3 ODE with a solar term.

    Issue #587: k_vent/ventilation_active removed — k_vent was confirmed dead (the
    sole caller always passed ventilation_active=False, so it never affected a live
    prediction). Ventilation is represented instead via k_passive_for_hour substitution
    at the call site (k_vent_window swapped in for window-open hours).
    """
    k_eff = k_passive

    q_hvac = 0.0
    if setpoint is not None and k_active is not None:
        if hvac_mode == "heat":
            if t_start < setpoint:
                q_hvac = abs(k_active)
        elif hvac_mode == "cool":
            if t_start > setpoint:
                q_hvac = -abs(k_active)
        else:
            # legacy: threshold inference — backward-compat for callers without hvac_mode
            if setpoint >= comfort_heat and t_start < setpoint:
                q_hvac = abs(k_active)
            elif setpoint <= comfort_cool and t_start > setpoint:
                q_hvac = -abs(k_active)

    q_solar = (k_solar * solar_factor) if (k_solar is not None) else 0.0
    q_total = q_hvac + q_solar

    exp_keff = math.exp(k_eff * dt_hours)
    if k_eff != 0:
        t_next = t_outdoor + (t_start - t_outdoor) * exp_keff + (q_total / k_eff) * (exp_keff - 1)
    else:
        t_next = t_start + q_total * dt_hours

    if setpoint is not None:
        if q_hvac > 0:
            t_next = min(t_next, setpoint)
        elif q_hvac < 0:
            t_next = max(t_next, setpoint)
    return t_next


def _find_ceiling_breach_time(
    predicted_indoor: list[dict] | None,
    comfort_cool: float,
    tolerance: float = 0.0,
) -> datetime | None:
    """Return the first timestamp in predicted_indoor where temp > comfort_cool + tolerance.

    Args:
        predicted_indoor: List of {"ts": ISO-string, "temp": float} dicts from ODE curve.
        comfort_cool: Upper comfort bound (°F).
        tolerance: Additional threshold buffer (°F); 0.0 by default. (The gate-bridge tolerance that
            used it was removed in Issue #1512.)

    Returns:
        datetime of first breach entry, or None if no breach or empty curve.
    """
    if not predicted_indoor:
        return None
    threshold = comfort_cool + tolerance
    for entry in predicted_indoor:
        temp = entry.get("temp")
        if temp is not None and temp > threshold:
            ts_str = entry.get("ts")
            if ts_str:
                try:
                    return datetime.fromisoformat(ts_str)
                except ValueError, TypeError:
                    continue
    return None


def _compute_day_hvac_modes(
    hourly_forecast: list[dict] | None,
    now: Any,
    classification: Any | None = None,
) -> dict[Any, str]:
    """Classify each future calendar day's HVAC mode ("heat"/"cool"/"off") from its
    forecast high (Issue #802 — extracted verbatim from
    ``_build_predicted_indoor_future()``'s former inline block; that function now calls
    this in place of its own copy — bit-identical output required. The chart's forward
    regime prediction (``walk_forward_regime()``) is this function's second caller).

    Today's entry is overridden with the live classification's real ``hvac_mode`` —
    ``_day_mode()``'s own threshold logic only sees remaining forecast entries, which in
    the evening are cold night temps (max<60°F even on a 68°F day), causing a spurious
    "heat" mode that triggers the Q_hvac bug.

    Returns ``{}`` when ``hourly_forecast`` has no parseable entries (mirrors the
    original code's "no valid entries" early-return path — callers must handle an empty
    dict explicitly, the same way the original handled an empty ``day_highs``).
    """
    day_highs: dict = {}
    parse_errors = 0
    for entry in hourly_forecast or []:
        dt_str = entry.get("datetime") or entry.get("time")
        if not dt_str:
            parse_errors += 1
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
            local_ts = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
            temp = entry.get("temperature")
            if temp is not None:
                day_highs.setdefault(local_ts.date(), []).append(float(temp))
        except (ValueError, TypeError) as exc:
            parse_errors += 1
            _LOGGER.debug("_compute_day_hvac_modes: skipping %r — %s", dt_str, exc)

    if parse_errors:
        _LOGGER.warning(
            "_compute_day_hvac_modes: %d entries failed to parse",
            parse_errors,
        )
    if not day_highs:
        return {}

    def _day_mode(temps: list[float]) -> str:
        high = max(temps)
        if high >= THRESHOLD_HOT:
            return "cool"
        if high >= THRESHOLD_WARM or high >= THRESHOLD_MILD:
            return "off"
        return "heat"

    day_modes = {d: _day_mode(t) for d, t in day_highs.items()}
    _today_date = dt_util.as_local(now).date()
    if classification is not None and hasattr(classification, "hvac_mode"):
        day_modes[_today_date] = classification.hvac_mode
        _LOGGER.debug(
            "_compute_day_hvac_modes: today mode overridden from classification: %s",
            classification.hvac_mode,
        )
    _LOGGER.debug(
        "_compute_day_hvac_modes: %d days classified: %s",
        len(day_modes),
        {str(d): m for d, m in sorted(day_modes.items())},
    )
    return day_modes


def _build_predicted_indoor_future(
    hourly_forecast: list[dict] | None,
    config: dict[str, Any],
    now: Any,
    current_indoor_temp: float | None = None,
    thermal_model: dict | None = None,
    occupancy_mode: str = OCCUPANCY_HOME,
    classification: Any | None = None,
    band_schedule: list[dict] | None = None,
    tou_precondition_window: tuple[datetime, datetime, float, str] | None = None,
    tomorrow_window: tuple[bool, Any, Any] | None = None,
    zone_service: zc.ZoneService | None = None,
    observed: tuple[str, float | None] | None = None,
    ventilation: vent_input.VentilationForecast | None = None,
) -> list[dict]:
    """Build future predicted indoor temps from the automation plan.

    ``ventilation`` (Issue #1914): what the zone's mechanical ventilator is expected to do (``_ventilation_forecast``).
    With the windows closed, an hour expected in outdoor-air (bypass) mode uses the learned ``k_vent_bypass`` and an
    hour expected in heat recovery ``k_vent_mech`` in place of ``k_passive`` (each only once learned: until then the
    closed-house rate). Each step is judged by the hour it starts in. None = no ventilator (unchanged).

    ``observed`` (Issue #1775, observe-only display): the thermostat's own ``(mode, setpoint_f)``. heat / cool with a
    setpoint hold that setpoint on that side for every hour, off is passive drift; the plan's day mode and band are
    not used (the zone's equipment still decides what can run). None, or any other mode = the plan, as before.

    ``zone_service`` (Issue #1544): the families the zone serves. A day mode the zone cannot run (cool on a heat-only
    zone, heat on a cool-only one, or a side a lockout / the season takes away) is simulated as passive drift, the
    nearest-edge heating override needs heat, and the overnight pre-cool needs cool. None = both (unchanged).

    Window-open hours (k_vent_window substitution) follow ``window_span.planned_window_spans``, the one rule v4 uses
    (Issue #1391): today's planned span on today's date and, when known, ``tomorrow_window`` (recommended, open, close)
    on tomorrow's. The clock times are never repeated on another day; ``None`` (tomorrow unknown) = closed.

    When thermal_model has "low" confidence or above, uses the physics ODE:
      T(t+dt) = T_outdoor + (T - T_outdoor)*exp(k_p*dt) + (Q/k_p)*(exp(k_p*dt) - 1)
    Otherwise falls back to the setpoint-schedule approach (mirrors automation plan).

    Fallback (setpoint-schedule):
    - heat days: sleep_heat overnight, comfort_heat waking
    - cool days: sleep_cool overnight, comfort_cool waking
    - off days: outdoor + 2°F buffer, floored at setback_heat

    Args:
        band_schedule: Pre-computed _compute_target_band_schedule() output (Issue #470).
            When provided, reused directly instead of recomputing pre-cool trigger/target
            and calling _compute_target_band_schedule() again — the caller (get_chart_data())
            already computes it once via the canonical self._compute_pre_cool_trigger_time().
            When omitted (e.g. direct unit tests of this function), falls back to computing
            it internally as before, for full backward compatibility.

    Returns list of {"ts": ISO_str, "temp": float} for hours strictly after now.
    """
    if not hourly_forecast:
        if classification is not None:
            _LOGGER.debug("_build_predicted_indoor_future: no hourly_forecast — using cosine fallback")
            # Build synthetic hourly list from cosine model so the function can proceed
            # normally. Each hour is anchored to today's calendar date unless that hour
            # has already passed, in which case it rolls to tomorrow — giving a rolling
            # ~24h window starting from "now".
            now_local = dt_util.as_local(dt_util.now())
            today_entries = _synthesize_hourly_day(
                classification.today_high, classification.today_low, now_local.date()
            )
            tomorrow_entries = _synthesize_hourly_day(
                classification.today_high,
                classification.today_low,
                now_local.date() + timedelta(days=1),
            )
            synthetic = []
            for today_entry, tomorrow_entry in zip(today_entries, tomorrow_entries, strict=True):
                future_dt = datetime.fromisoformat(today_entry["datetime"])
                synthetic.append(tomorrow_entry if future_dt <= now_local else today_entry)
            hourly_forecast = synthetic
        else:
            _LOGGER.debug("_build_predicted_indoor_future: no hourly_forecast — returning empty")
            return []

    _LOGGER.debug(
        "_build_predicted_indoor_future: %d forecast entries, now=%s",
        len(hourly_forecast),
        now.isoformat() if hasattr(now, "isoformat") else now,
    )

    comfort_heat = float(config.get("comfort_heat", DEFAULT_COMFORT_HEAT))
    comfort_cool = float(config.get("comfort_cool", DEFAULT_COMFORT_COOL))
    setback_heat = float(config.get("setback_heat", DEFAULT_SETBACK_HEAT))  # absolute floor for heat

    # --- Classify each future day by forecast high (Issue #802: extracted to
    # _compute_day_hvac_modes() so the chart's forward regime prediction can reuse the
    # exact same per-day classification instead of a second, divergent copy) ---
    day_modes = _compute_day_hvac_modes(hourly_forecast, now, classification)
    _service = zone_service if zone_service is not None else zc.FULL_SERVICE
    _observed_mode: str | None = None
    _observed_sp: float | None = None
    if observed is not None and observed[0] in ("heat", "cool", "off"):
        _observed_mode = observed[0]
        _observed_sp = observed[1] if observed[0] != "off" and isinstance(observed[1], (int, float)) else None
        if _observed_mode != "off" and _observed_sp is None:
            _observed_mode = None  # no setpoint to hold: the plan
    if not day_modes:
        _LOGGER.warning(
            "_build_predicted_indoor_future: no valid entries in %d-entry forecast — "
            "predicted indoor will be empty. First entry: %r",
            len(hourly_forecast),
            hourly_forecast[0] if hourly_forecast else None,
        )
        return []

    # Decide whether to use physics simulation or setpoint-schedule fallback.
    # Physics requires: k_passive from any confident source, and a seed temp.
    _use_physics = False
    _k_passive: float | None = None
    _k_active_heat: float | None = None
    _k_active_cool: float | None = None
    _k_solar: float | None = None
    _k_vent_window: float | None = None
    # Issue #587 (2.8 scope boundary): k_vent_fan is learned/displayed but NOT wired
    # into per-hour forecast selection below — there is no forecast-time fan/WHF
    # schedule to key a per-hour fan-active computation off (classification's window
    # fields are window_open_time/window_close_time/windows_recommended only, no
    # fan/WHF-schedule field exists). Retrofitting a forecast fan-schedule concept is
    # its own future dedicated design pass. Its only live use here is the conservative
    # "does *any* solar/vent signal exist" branch condition below.
    _k_vent_fan: float | None = None
    _k_vent_mech: float | None = None  # Issue #1914
    _k_vent_bypass: float | None = None
    # _phase_offset: when model has a learned value use it; otherwise 0.0 preserves
    # pre-feature behavior for callers that do not supply solar_phase_offset_h.
    # (THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT=2 is applied by the coordinator's
    # self._solar_phase_offset instance attribute, not by this standalone function.)
    _phase_offset: float = 0.0
    if thermal_model and current_indoor_temp is not None:
        _conf = thermal_model.get("confidence", "none")
        _conf_k_passive = thermal_model.get("confidence_k_passive")
        _k_passive = thermal_model.get("k_passive")
        _k_active_heat = thermal_model.get("k_active_heat")
        _k_active_cool = thermal_model.get("k_active_cool")
        _k_solar = thermal_model.get("k_solar")
        # Not learned_vent_rate (Issue #1872 review B#4, deliberately left): this physics path takes the stored value
        # as is, a 0.0 window rate included (an inert house, test_thermal_predictions), while the start gate reads a
        # non-negative rate as "not learned".
        _k_vent_window = thermal_model.get("k_vent_window")
        _k_vent_fan = thermal_model.get("k_vent_fan")
        _k_vent_mech = thermal_model.get("k_vent_mech")
        _k_vent_bypass = thermal_model.get("k_vent_bypass")
        _raw_phase = thermal_model.get("solar_phase_offset_h")
        _phase_offset = float(_raw_phase) if _raw_phase is not None else 0.0
        # Issue #1512: no gate bridge. A home with no closed-house k_passive is not physics-eligible; the
        # window-open hours below still use k_vent_window, but it never stands in for k_passive.
        _physics_eligible, _k_passive = physics_eligibility(_conf, _conf_k_passive, _k_passive, _k_vent_window)
        if _physics_eligible:
            _use_physics = True
            _LOGGER.debug(
                "_build_predicted_indoor_future: using physics model "
                "(conf=%s conf_k_passive=%s k_passive=%.4f k_active_heat=%s k_active_cool=%s)",
                _conf,
                _conf_k_passive,
                _k_passive,
                f"{_k_active_heat:.2f}" if _k_active_heat is not None else "None",
                f"{_k_active_cool:.2f}" if _k_active_cool is not None else "None",
            )
        else:
            _LOGGER.debug(
                "_build_predicted_indoor_future: using fallback ramp (conf=%s k_passive=%s indoor=%s)",
                _conf,
                f"{_k_passive:.4f}" if _k_passive is not None else "None",
                f"{current_indoor_temp:.1f}" if current_indoor_temp is not None else "None",
            )
    elif not _use_physics:
        _LOGGER.debug("_build_predicted_indoor_future: using fallback ramp (no model or no indoor temp)")

    # B3: Pre-compute the full band schedule for all future timestamps in one call,
    # then look up per entry. Avoids re-parsing config + ramp math 24+ times.
    #
    # Issue #470: when the caller (get_chart_data()) already computed this schedule
    # once via the canonical self._compute_pre_cool_trigger_time(), reuse it directly
    # instead of recomputing it here via an independent (and not identical) inline
    # pre-cool trigger-time formula. Both read the same configured sleep temperatures (Issue #2058).
    if band_schedule is not None:
        _band_lookup: dict[str, dict] = {b["ts"]: b for b in band_schedule}
    else:
        _future_timestamps_for_band: list = []
        for _fc in hourly_forecast:
            _dt_s = _fc.get("datetime") or _fc.get("time")
            if not _dt_s:
                continue
            try:
                _dt_o = datetime.fromisoformat(_dt_s)
                _lts = dt_util.as_local(_dt_o) if _dt_o.tzinfo else _dt_o
                if _lts > now:
                    _future_timestamps_for_band.append(_lts)
            except ValueError, TypeError:
                pass
        # Compute pre-cool band parameters so the prediction curve tracks the pre-cool setpoint
        _ode_pc_trigger_h: float | None = None
        _ode_pc_target: float | None = None
        # Issue #1378: eligibility for the coming night (the one ending at the next wake-up), judged on the day it
        # wakes into, as the scheduler judges it.
        _ode_pc_modifier = (
            resolve_pre_cool_modifier_for_night(classification, config, at=now, now=now)
            if classification is not None
            else None
        )
        if _ode_pc_modifier is not None and not _service.cool:
            _ode_pc_modifier = None  # Issue #1544: no overnight pre-cool in a zone that cannot cool now
        if _ode_pc_modifier is not None:
            from .const import (
                PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
                PRE_COOL_WAKE_OFFSET_HOURS,
            )

            _wct = getattr(classification, "window_close_time", None)
            if _wct is not None:
                _ode_pc_trigger_h = _wct.hour + _wct.minute / 60.0 + PRE_COOL_POST_NAT_VENT_DELAY_MINUTES / 60.0
            else:
                _wake_str = schedule_time(config, CONF_WAKE_TIME, "06:30")
                _wake_h_raw = int(_wake_str.split(":")[0]) + int(_wake_str.split(":")[1]) / 60.0
                _ode_pc_trigger_h = _wake_h_raw - PRE_COOL_WAKE_OFFSET_HOURS
            _ode_pc_target = compute_pre_cool_target(config, _ode_pc_modifier)

        _computed_band_schedule = _compute_target_band_schedule(
            _future_timestamps_for_band,
            config,
            occupancy_mode,
            now,
            thermal_model=thermal_model,
            classification=classification,
            pre_cool_trigger_h=_ode_pc_trigger_h,
            pre_cool_target=_ode_pc_target,
            tou_precondition_window=tou_precondition_window,
        )
        _band_lookup = {b["ts"]: b for b in _computed_band_schedule}

    # Pre-compute window schedule for per-hour ventilation switching (Phase 2C).
    # k_vent_window is the total measured k during ventilated conditions — replacement
    # semantics, not addition. Window-open hours substitute k_vent_window for k_passive.
    _windows_recommended = bool(classification.windows_recommended) if classification else False
    _window_open_time = getattr(classification, "window_open_time", None) if classification else None
    _window_close_time = getattr(classification, "window_close_time", None) if classification else None
    _window_spans = window_span.planned_window_spans(
        now,
        (_windows_recommended, _window_open_time, _window_close_time),
        tomorrow_window,
        fallback_hours=0,  # v3 never invented a span without planned times
    )

    result: list[dict[str, Any]] = []
    skipped_past = 0
    _t_current = current_indoor_temp  # running indoor temp for physics simulation
    _prev_ts = now  # previous timestamp for dt calculation

    for entry in hourly_forecast:
        dt_str = entry.get("datetime") or entry.get("time")
        if not dt_str:
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
            local_ts = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
        except ValueError, TypeError:
            continue
        if local_ts <= now:
            skipped_past += 1
            continue
        outdoor = entry.get("temperature")
        mode = day_modes.get(local_ts.date(), "off")
        if not _service.serves(mode):
            mode = "off"  # Issue #1544: nothing runs the family this zone cannot serve; the house drifts

        # Look up pre-computed band entry for this timestamp
        _band = _band_lookup.get(local_ts.isoformat(), {"lower": comfort_heat, "upper": comfort_cool})
        if _observed_mode is not None:
            # Issue #1775: observe-only, the thermostat's own mode and setpoint, not the plan's.
            mode = _observed_mode if _service.serves(_observed_mode) else "off"
            if _observed_sp is not None:
                _band = {"lower": _observed_sp, "upper": _observed_sp}

        # Per-hour window-open check.
        _hour_windows_open = _k_vent_window is not None and window_span.window_open_at(_window_spans, local_ts)

        _use_physics_for_hour = _use_physics

        # Issue #1067: nearest-edge arming, HEATING breach only. The real thermostat defends whichever
        # comfort edge the house is outside of, so a cool mild morning that starts under the floor heats
        # even though the day mode is "off"/"cool". Uses the SAME pure leaf as the engine
        # (decide_comfort_family) and the SAME band the chart displays (_band), so no band math is
        # duplicated. Only a below-floor BREACH overrides the day mode: inside the band the armed edge
        # exerts no force in the ODE, so margin/hysteresis-gap picks cannot change the curve.
        # The ABOVE-ceiling direction of THIS function is deliberately UNCHANGED (day-mode driven; we never
        # clamp the curve at the ceiling). BUT the curve's LATER hours can now be higher: after a morning
        # floor-heating the whole remaining curve starts from the floor instead of drifting below it, so
        # the ODE ceiling guard (automation.py -> decide_ode_ceiling_guard) may predict an afternoon
        # ceiling breach sooner, or for the first time. This is deliberate and more realistic (the real
        # thermostat does heat), and it also shifts the nat-vent plan cutoff, the briefing, the
        # chart-log archive and control_quality prediction_error.
        # Divergence (documented in docs/08-COMPUTATION-REFERENCE.md): the settling guard (Issue #1073)
        # is left disabled (recency_window_min=0) -- the forecast has no equipment-run clock.
        # Physics hours only: the setpoint-schedule fallback is a coarse ramp, left untouched. The
        # leaf reads the ODE state (_t_current), never a fallback band-edge value.
        if _use_physics_for_hour and outdoor is not None and _t_current is not None:
            _tou_active_hour = False
            if tou_precondition_window is not None:
                _tou_active_hour = tou_precondition_window[0] <= local_ts < tou_precondition_window[1]
            _arm_decision = decide_comfort_family(
                ComfortFamilyInputs(
                    current_family=None,  # no carried family: only used by the (disabled) settling guard
                    default_family="heating" if mode == "heat" else "cooling",
                    indoor=_t_current,
                    floor=float(_band["lower"]),
                    ceiling=float(_band["upper"]),
                    margin_f=COMFORT_MIN_ARMING_MARGIN_F,
                    # Open-window hours are nat-vent hours: the engine's selector defers there.
                    natural_vent_active=_hour_windows_open,
                    whf_owns_hvac=False,
                    now=local_ts,
                    tou_precondition_active=_tou_active_hour,
                )
            )
            if (
                _arm_decision.outcome is not ComfortFamilyOutcome.NOT_APPLICABLE
                and _arm_decision.breach
                and _arm_decision.target_family == "heating"
                and mode != "heat"
                and _service.heat
                and _observed_mode is None
            ):
                _LOGGER.debug(
                    "_build_predicted_indoor_future: hour=%s nearest-edge arming overrides day mode %s -> heat "
                    "(indoor=%.1f floor=%.1f)",
                    local_ts.strftime("%H:%M"),
                    mode,
                    _t_current,
                    float(_band["lower"]),
                )
                mode = "heat"

        if _use_physics_for_hour and _t_current is not None and outdoor is not None:
            if mode == "heat":
                setpoint = _band["lower"]
                k_active_for_mode = _k_active_heat
            elif mode == "cool":
                setpoint = _band["upper"]
                k_active_for_mode = _k_active_cool
            else:
                setpoint = None  # HVAC off — pure passive decay
                k_active_for_mode = None

            # Time step in hours between consecutive entries
            try:
                dt_hours = (local_ts - _prev_ts).total_seconds() / 3600.0
            except Exception:
                dt_hours = 1.0
            dt_hours = max(dt_hours, 1 / 60.0)  # floor at 1 min

            # Per-hour k selection: window-open hours use k_vent_window (total ventilated
            # rate) as a replacement for k_passive. k_vent_window is measured as the total
            # effective k during ventilated conditions — replacement semantics, not addition.
            _k_passive_for_hour = _k_vent_window if _hour_windows_open else _k_passive
            # Issue #1914: windows closed, the ventilator expected to run this hour: its own learned rate, the same
            # replacement semantics (each rate is the total measured with the ventilator running).
            _vent_kind = ventilation.kind_at(_prev_ts) if ventilation is not None and not _hour_windows_open else None
            if _vent_kind == vent_input.KIND_OUTDOOR_AIR and _k_vent_bypass is not None:
                _k_passive_for_hour = _k_vent_bypass
            elif _vent_kind == vent_input.KIND_RECOVERY and _k_vent_mech is not None:
                _k_passive_for_hour = _k_vent_mech
            if _vent_kind is not None:
                _LOGGER.debug(
                    "_build_predicted_indoor_future: hour=%s ventilation=%s k=%s",
                    local_ts.strftime("%H:%M"),
                    _vent_kind,
                    _k_passive_for_hour,
                )
            if _hour_windows_open:
                _LOGGER.debug(
                    "_build_predicted_indoor_future: hour=%s using k_vent_window=%.4f (windows open %s–%s)",
                    local_ts.strftime("%H:%M"),
                    _k_vent_window,
                    _window_open_time,
                    _window_close_time,
                )

            # Issue #587: conservative branch-selection form — includes k_vent_fan
            # alongside k_solar/k_vent_window rather than assuming it's never
            # independently populated (verified: it can be, once vent_fan_decay
            # observations commit; see 2.8 for why it's not used in _k_passive_for_hour
            # selection above even when this branch is taken for its sake).
            if _k_solar is not None or _k_vent_window is not None or _k_vent_fan is not None:
                _t_current = _simulate_indoor_physics_v3(
                    _t_current,
                    float(outdoor),
                    _k_passive_for_hour,  # type: ignore[arg-type]
                    k_active_for_mode,
                    dt_hours,
                    setpoint,
                    comfort_heat=comfort_heat,
                    comfort_cool=comfort_cool,
                    k_solar=_k_solar,
                    solar_factor=_solar_factor(local_ts.hour, _phase_offset),
                    hvac_mode=mode,
                )
            else:
                _t_current = _simulate_indoor_physics(
                    _t_current,
                    float(outdoor),
                    _k_passive_for_hour,  # type: ignore[arg-type]
                    k_active_for_mode,
                    dt_hours,
                    setpoint,
                    comfort_heat=comfort_heat,
                    comfort_cool=comfort_cool,
                    hvac_mode=mode,
                )
            temp = _t_current
        else:
            # Setpoint-schedule fallback
            if mode == "heat":
                temp = _band["lower"]
            elif mode == "cool":
                temp = _band["upper"]
            else:
                # Off-day ramp: anchor to current indoor when available — a stable home
                # sitting at 69°F is better predicted by its actual reading than by
                # outdoor+2°F (which would be ~58°F on a cold day).  Fall back to
                # outdoor+2°F only when no indoor seed exists.
                if _t_current is not None:
                    temp = _t_current
                elif outdoor is not None:
                    temp = max(setback_heat, float(outdoor) + 2.0)
                else:
                    temp = comfort_heat

        _prev_ts = local_ts
        result.append({"ts": local_ts.isoformat(), "temp": round(temp, 1)})

    _LOGGER.debug(
        "_build_predicted_indoor_future: %d past skipped, %d future returned",
        skipped_past,
        len(result),
    )
    if not result:
        _LOGGER.warning(
            "_build_predicted_indoor_future: zero future entries (now=%s, forecast %r → %r)",
            now.isoformat() if hasattr(now, "isoformat") else now,
            ((hourly_forecast[0].get("datetime") or hourly_forecast[0].get("time")) if hourly_forecast else None),
            ((hourly_forecast[-1].get("datetime") or hourly_forecast[-1].get("time")) if hourly_forecast else None),
        )

    # Expand hourly ODE output to 30-min resolution via linear interpolation.
    # This gives the prediction archive 30-min granularity matching chart_log cadence
    # and eliminates the step-function artifact on the historical chart.
    _interp: list[dict] = []
    for _i, _pt in enumerate(result):
        _interp.append(_pt)
        if _i + 1 < len(result):
            _next = result[_i + 1]
            try:
                _pt_dt = datetime.fromisoformat(_pt["ts"])
                _next_dt = datetime.fromisoformat(_next["ts"])
            except ValueError, KeyError:
                continue
            _mid_dt = _pt_dt + (_next_dt - _pt_dt) / 2
            _mid_temp = round((_pt["temp"] + _next["temp"]) / 2, 1)
            _interp.append({"ts": _mid_dt.isoformat(), "temp": _mid_temp})
    result = _interp

    return result
