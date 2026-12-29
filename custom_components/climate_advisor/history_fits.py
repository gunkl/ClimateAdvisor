"""What the chart history teaches about the house (estimators, Issues #137, #147, #312, #587, #1505).

Pure rules without the running zone: what each chart_log row was (fan, settling, ventilator), the rate one window gives,
which of two estimates to keep, and when on a sunny day the room is warmest. ``history_fits_live`` picks the windows and
hands the results to the learning engine.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, cast

from homeassistant.util import dt as dt_util

from . import ventilation as vent_input
from .const import (
    REJECT_AC_INSUFFICIENT_MIDDAY_ACTIVITY,
    REJECT_AC_NO_COOL_SETPOINTS,
    REJECT_AC_NO_SETPOINT_BREACH,
    REJECT_AC_SETPOINT_OUT_OF_RANGE,
    REJECT_AC_SETPOINT_UNSTABLE,
    REJECT_NO_INTERIOR_PEAK,
    REJECT_SMALL_DELTA,
    REJECT_TOO_FEW_SAMPLES,
    REJECT_WINDOW_TOO_SHORT,
    THERMAL_CHART_LOG_PASSIVE_MIN_DT_F,
    THERMAL_CHART_LOG_PASSIVE_MIN_MINUTES,
    THERMAL_CHART_LOG_VENT_MIN_MINUTES,
    THERMAL_COAST_MAX_S,
    THERMAL_DUAL_AGREE_REL,
    THERMAL_DUAL_OLS_GOOD,
    THERMAL_DUAL_OLS_OK,
    THERMAL_K_PASSIVE_MAX,
    THERMAL_K_PASSIVE_MIN,
    THERMAL_POST_WINDOW_CLOSE_SETTLE_MINUTES,
    THERMAL_SOLAR_PHASE_AC_MIN_COOL_ENTRIES,
    THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_END_H,
    THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_START_H,
    THERMAL_SOLAR_PHASE_AC_SETPOINT_MAX_F,
    THERMAL_SOLAR_PHASE_AC_SETPOINT_MIN_F,
    THERMAL_SOLAR_PHASE_AC_SETPOINT_STABILITY_F,
    THERMAL_SOLAR_PHASE_AC_STABILITY_WINDOW_END_H,
    THERMAL_SOLAR_PHASE_MIN_DT_F,
    THERMAL_SOLAR_PHASE_MIN_ENTRIES,
    THERMAL_SOLAR_PHASE_MIN_WINDOW_H,
    THERMAL_SOLAR_PHASE_OFFSET_MAX,
    THERMAL_SOLAR_PHASE_OFFSET_MIN,
    THERMAL_VENT_POST_FAN_SETTLE_MINUTES,
)
from .learning import compute_k_passive_endpoint

_LOGGER = logging.getLogger(__name__)


def ventilation_row_states(entries: list[dict]) -> list[dict[str, bool]]:
    """Per chart_log row: is the fan physically running, is a session armed with the fan paused, is the house still
    settling after the fan stopped or the windows closed (Issue #1505).

    The one rule both chart_log decay extractors read, so the passive, windows-only and fan fits agree on what each
    row was. ``fan_running`` is the physical state (``_fan_physically_running``); rows written before it existed
    (Issue #331) fall back to the legacy ``fan`` flag. The legacy ``fan`` flag, and ``nat_vent_active``, stay True while
    a session is paused between fan cycles: such a row is neither windows-only nor fan. Settle times:
    ``THERMAL_VENT_POST_FAN_SETTLE_MINUTES`` after the fan stops, ``THERMAL_POST_WINDOW_CLOSE_SETTLE_MINUTES`` after
    the windows close. ``settling_hvac`` (Issue #1512) is True on a row that is NOT itself heating/cooling and falls
    within ``THERMAL_COAST_MAX_S`` (the coast tracker's own window) after the last heating/cooling row: the furnace or
    compressor has stopped but the house is still coasting, so the row is not a closed-house stretch. A row that is
    itself heating or cooling is never ``settling_hvac`` (otherwise every active interval would look settling).

    Issue #1914: ``vent_recovery`` / ``vent_outdoor_air`` are the mechanical ventilator's modes on the row (chart_log
    ``vent_on`` / ``vent_bypass`` above 0; a row without them reads not running), and ``settling_vent_recovery`` /
    ``settling_vent_outdoor_air`` are True within ``ventilation.VENT_SETTLE_MINUTES`` after that mode last ran (a row
    in that mode is never settling from it).
    """

    def _flag(value: Any) -> bool:
        # the legacy ``fan`` field is a bool on recent rows and "on"/"off" text on old ones (the solar extractor's
        # reading); bool("off") would be True
        if isinstance(value, str):
            return value.strip().lower() in ("on", "true", "1")
        return bool(value)

    out: list[dict[str, bool]] = []
    last_running: datetime | None = None
    last_close: datetime | None = None
    off_edge: datetime | None = None  # ts of the first row after a heating/cooling row (the off edge)
    prev_active = False
    prev_open: bool | None = None
    last_vent: dict[str, datetime | None] = {vent_input.KIND_RECOVERY: None, vent_input.KIND_OUTDOOR_AIR: None}
    for entry in entries:
        has_physical = "fan_running" in entry
        running = _flag(entry.get("fan_running")) if has_physical else _flag(entry.get("fan"))
        armed = _flag(entry.get("nat_vent_active")) or (has_physical and _flag(entry.get("fan")))
        win_open = bool(entry.get("windows_open"))
        ts: datetime | None
        try:
            ts = datetime.fromisoformat(entry.get("ts", ""))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
        except ValueError, TypeError:
            ts = None
        if ts is not None and prev_open and not win_open:
            last_close = ts
        settling_fan = (
            not running
            and ts is not None
            and last_running is not None
            and (ts - last_running).total_seconds() < THERMAL_VENT_POST_FAN_SETTLE_MINUTES * 60
        )
        settling_close = (
            not win_open
            and ts is not None
            and last_close is not None
            and (ts - last_close).total_seconds() < THERMAL_POST_WINDOW_CLOSE_SETTLE_MINUTES * 60
        )
        _hvac_txt = str(entry.get("hvac") or "").lower()
        hvac_active = "heat" in _hvac_txt or "cool" in _hvac_txt
        # The coast window is timed from the off edge, not from the last active row: a long run's last row can be
        # many minutes before the equipment actually stopped being logged as off.
        if hvac_active:
            off_edge = None
        elif prev_active and ts is not None:
            off_edge = ts
        prev_active = hvac_active
        settling_hvac = (
            not hvac_active
            and ts is not None
            and off_edge is not None
            and (ts - off_edge).total_seconds() < THERMAL_COAST_MAX_S
        )
        vent_rec, vent_oa = vent_input.row_fractions(entry)
        vent_now = {vent_input.KIND_RECOVERY: vent_rec > 0.0, vent_input.KIND_OUTDOOR_AIR: vent_oa > 0.0}
        vent_settling = {
            kind: (
                not on
                and ts is not None
                and last_vent[kind] is not None
                and (ts - cast(datetime, last_vent[kind])).total_seconds() < vent_input.VENT_SETTLE_MINUTES * 60
            )
            for kind, on in vent_now.items()
        }
        out.append(
            {
                "running": running,
                "paused": armed and not running,
                "settling_fan": settling_fan,
                "settling_close": settling_close,
                "settling_hvac": settling_hvac,
                "vent_recovery": vent_now[vent_input.KIND_RECOVERY],
                "vent_outdoor_air": vent_now[vent_input.KIND_OUTDOOR_AIR],
                "settling_vent_recovery": vent_settling[vent_input.KIND_RECOVERY],
                "settling_vent_outdoor_air": vent_settling[vent_input.KIND_OUTDOOR_AIR],
            }
        )
        for kind, on in vent_now.items():
            if on and ts is not None:
                last_vent[kind] = ts
        if running and ts is not None:
            last_running = ts
        prev_open = win_open
    return out


def select_estimator(
    result_a: dict | None,
    result_b: dict | None,
) -> dict | None:
    """Choose between endpoint (A) and block-OLS (B) estimates.

    Decision table:
      A=no, B=no               → None
      A=yes, B=no              → A, grade=low
      A=no,  B=yes, R²<0.20   → None (B unreliable, A absent)
      A=no,  B=yes, R²≥0.20   → B, grade=low(R²<0.50) or medium(R²≥0.50)
      A=yes, B=yes, R²<0.20   → A, grade=low
      A=yes, B=yes, R²0.20-0.50, agree → B, grade=low
      A=yes, B=yes, R²0.20-0.50, disagree → A, grade=low
      A=yes, B=yes, R²≥0.50, agree → B, grade=medium
      A=yes, B=yes, R²≥0.50, disagree → A, grade=low
    """
    a_valid = result_a is not None and result_a.get("k") is not None
    b_valid = result_b is not None and result_b.get("k") is not None
    if not a_valid and not b_valid:
        return None

    if result_a is not None and a_valid and not b_valid:
        chosen = dict(result_a)
        chosen["grade"] = "low"
        return chosen

    r2_b = result_b.get("r_squared") if result_b else None

    if result_b is not None and not a_valid and b_valid:
        if r2_b is None or r2_b < THERMAL_DUAL_OLS_OK:
            return None
        chosen = dict(result_b)
        chosen["grade"] = "medium" if r2_b >= THERMAL_DUAL_OLS_GOOD else "low"
        return chosen

    # Both valid (a_valid and b_valid both hold here, so both results are dicts; mypy cannot follow the flags)
    a_res = cast(dict, result_a)
    b_res = cast(dict, result_b)
    if r2_b is None or r2_b < THERMAL_DUAL_OLS_OK:
        chosen = dict(a_res)
        chosen["grade"] = "low"
        _LOGGER.info(
            "chart_log dual_estimator: k_A=%.4f k_B=%s R²_B=%s agree=%s → source=%s grade=%s",
            a_res["k"],
            f"{result_b['k']:.4f}" if result_b else "n/a",
            f"{r2_b:.2f}" if r2_b is not None else "n/a",
            "n/a",
            chosen["source"],
            chosen["grade"],
        )
        return chosen

    denom_agree = (abs(a_res["k"]) + abs(b_res["k"])) / 2.0
    agree = denom_agree > 0 and (abs(a_res["k"] - b_res["k"]) / denom_agree) <= THERMAL_DUAL_AGREE_REL

    if r2_b >= THERMAL_DUAL_OLS_GOOD and agree:
        chosen = dict(b_res)
        chosen["grade"] = "medium"
    elif r2_b >= THERMAL_DUAL_OLS_OK and agree:
        chosen = dict(b_res)
        chosen["grade"] = "low"
    else:
        chosen = dict(a_res)
        chosen["grade"] = "low"

    _LOGGER.info(
        "chart_log dual_estimator: k_A=%.4f k_B=%s R²_B=%s agree=%s → source=%s grade=%s",
        a_res["k"],
        f"{result_b['k']:.4f}" if result_b else "n/a",
        f"{r2_b:.2f}" if r2_b is not None else "n/a",
        agree,
        chosen["source"],
        chosen["grade"],
    )
    return chosen


def passive_endpoint_estimate(window: list[dict]) -> dict | None:
    """Compute endpoint k_passive estimate for a passive decay window.

    Returns {"k": float, "r_squared": None, "source": "endpoint", "grade": "low"} or None.
    """
    t_start = window[0]["indoor"]
    t_end = window[-1]["indoor"]

    try:
        ts0 = datetime.fromisoformat(window[0]["ts"])
        ts1 = datetime.fromisoformat(window[-1]["ts"])
        if ts0.tzinfo is None:
            ts0 = ts0.replace(tzinfo=UTC)
        if ts1.tzinfo is None:
            ts1 = ts1.replace(tzinfo=UTC)
        dt_hours = (ts1 - ts0).total_seconds() / 3600.0
    except ValueError, KeyError:
        return None

    if abs(t_end - t_start) < THERMAL_CHART_LOG_PASSIVE_MIN_DT_F:
        return None
    if dt_hours < THERMAL_CHART_LOG_PASSIVE_MIN_MINUTES / 60.0:
        return None

    # Issue #587 Defect A: root-finds k against the window's real per-sample
    # outdoor trace (RK4 forward-integration) instead of assuming a constant
    # window-average outdoor temperature — see compute_k_passive_endpoint().
    k = compute_k_passive_endpoint(window, THERMAL_K_PASSIVE_MIN, THERMAL_K_PASSIVE_MAX)
    if k is None:
        return None

    return {"k": k, "r_squared": None, "source": "endpoint", "grade": "low"}


def vent_endpoint_estimate(window: list[dict]) -> dict | None:
    """Compute endpoint k estimate for a ventilated decay window (vent_window or vent_fan).

    Returns {"k": float, "r_squared": None, "source": "endpoint", "grade": "low"} or None.

    Shared by both vent_window_decay and vent_fan_decay call sites (Issue #587) — the
    endpoint math doesn't care why the window is a decay window. This is the one
    function Defect A's RK4/bisection fix modifies exactly once, covering both
    call sites.
    """
    t_start = window[0]["indoor"]
    t_end = window[-1]["indoor"]

    try:
        ts0 = datetime.fromisoformat(window[0]["ts"])
        ts1 = datetime.fromisoformat(window[-1]["ts"])
        if ts0.tzinfo is None:
            ts0 = ts0.replace(tzinfo=UTC)
        if ts1.tzinfo is None:
            ts1 = ts1.replace(tzinfo=UTC)
        dt_hours = (ts1 - ts0).total_seconds() / 3600.0
    except ValueError, KeyError:
        return None

    if abs(t_end - t_start) < THERMAL_CHART_LOG_PASSIVE_MIN_DT_F:
        return None
    if dt_hours < THERMAL_CHART_LOG_VENT_MIN_MINUTES / 60.0:
        return None

    # Issue #587 Defect A: root-finds k against the window's real per-sample
    # outdoor trace (RK4 forward-integration) instead of assuming a constant
    # window-average outdoor temperature — see compute_k_passive_endpoint().
    k = compute_k_passive_endpoint(window, THERMAL_K_PASSIVE_MIN, THERMAL_K_PASSIVE_MAX)
    if k is None:
        return None

    return {"k": k, "r_squared": None, "source": "endpoint", "grade": "low"}


def estimate_solar_phase_offset(
    window_entries: list[dict],
) -> tuple[float | None, str | None]:
    """Estimate solar phase offset from a daytime passive window.

    Returns (phase_obs, None) on success, (None, reject_reason) on failure.
    phase_obs = actual_indoor_peak_hour − 13, clamped to [OFFSET_MIN, OFFSET_MAX].

    Quality gates:
      - ≥ THERMAL_SOLAR_PHASE_MIN_ENTRIES entries
      - window span ≥ THERMAL_SOLAR_PHASE_MIN_WINDOW_H hours
      - indoor ΔT ≥ THERMAL_SOLAR_PHASE_MIN_DT_F°F
      - peak is interior (not first or last entry)
    """
    if len(window_entries) < THERMAL_SOLAR_PHASE_MIN_ENTRIES:
        return None, REJECT_TOO_FEW_SAMPLES

    # Parse timestamps
    try:
        times = [datetime.fromisoformat(str(e["ts"])) for e in window_entries]
    except KeyError, ValueError, TypeError:
        return None, REJECT_TOO_FEW_SAMPLES

    # Window span check
    span_h = (times[-1] - times[0]).total_seconds() / 3600.0
    if span_h < THERMAL_SOLAR_PHASE_MIN_WINDOW_H:
        return None, REJECT_WINDOW_TOO_SHORT

    # Extract indoor temps
    try:
        indoor_temps = [float(e["indoor"]) for e in window_entries]
    except KeyError, ValueError, TypeError:
        return None, REJECT_SMALL_DELTA

    # Indoor ΔT check
    temp_range = max(indoor_temps) - min(indoor_temps)
    if temp_range < THERMAL_SOLAR_PHASE_MIN_DT_F:
        return None, REJECT_SMALL_DELTA

    # Peak must not be at the first entry — a first-entry peak means the window
    # captured the tail of a prior peak, not the rise. A last-entry peak is
    # acceptable: the window end may have truncated a still-rising temperature.
    peak_idx = indoor_temps.index(max(indoor_temps))
    if peak_idx == 0:
        return None, REJECT_NO_INTERIOR_PEAK

    # Peak local hour — prefer as_local(); fall back to raw UTC hour if the
    # as_local result is not a real datetime (e.g. in test stubs).
    peak_time = times[peak_idx]
    peak_local = dt_util.as_local(peak_time)
    peak_hour = peak_local.hour if isinstance(peak_local, datetime) else peak_time.hour

    # phase_obs = peak_hour − 13, clamped to [MIN, MAX]
    phase_obs = float(peak_hour - 13)
    phase_obs_clamped = max(
        float(THERMAL_SOLAR_PHASE_OFFSET_MIN),
        min(float(THERMAL_SOLAR_PHASE_OFFSET_MAX), phase_obs),
    )

    return phase_obs_clamped, None


def entry_hour(entry: dict) -> int | None:
    """Parse local hour from a chart_log entry ts field. Returns None on failure."""
    try:
        return datetime.fromisoformat(entry["ts"]).hour
    except KeyError, ValueError, TypeError:
        return None


def is_ac_duty_solar_day(day_entries: list[dict]) -> tuple[bool, str]:
    """Quality filter for AC duty cycle solar phase estimation.

    Returns (True, "") if the day qualifies, or (False, reject_reason) otherwise.
    Pure function — no instance state.

    Quality gates (in order):
      1. At least one entry in 11:00-18:00 has setpoint_cool field.
      1b. Setpoint must be in [SETPOINT_MIN_F, SETPOINT_MAX_F].
      2. Setpoint spread across 11:00-18:00 < SETPOINT_STABILITY_F.
      3. >= AC_MIN_COOL_ENTRIES cool entries in 11:00-16:00.
      4. At least one 11:00-16:00 entry has indoor > median setpoint.
    """
    # Collect entries in the stability window (11:00-18:00)
    stability_entries = [
        e
        for e in day_entries
        if (hour := entry_hour(e)) is not None
        and THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_START_H <= hour < THERMAL_SOLAR_PHASE_AC_STABILITY_WINDOW_END_H
    ]

    # Gate 1: must have setpoint_cool field in at least one stability-window entry
    setpoints = [e["setpoint_cool"] for e in stability_entries if e.get("setpoint_cool") is not None]
    if not setpoints:
        return False, REJECT_AC_NO_COOL_SETPOINTS

    # Gate 1b: setpoint must be in a reasonable range
    if min(setpoints) < THERMAL_SOLAR_PHASE_AC_SETPOINT_MIN_F or max(setpoints) > THERMAL_SOLAR_PHASE_AC_SETPOINT_MAX_F:
        return False, REJECT_AC_SETPOINT_OUT_OF_RANGE

    # Gate 2: setpoint must be stable across the stability window
    if max(setpoints) - min(setpoints) > THERMAL_SOLAR_PHASE_AC_SETPOINT_STABILITY_F:
        return False, REJECT_AC_SETPOINT_UNSTABLE

    # Gate 3: >= AC_MIN_COOL_ENTRIES cool entries in peak window (11:00-16:00)
    peak_cool_count = sum(
        1
        for e in day_entries
        if e.get("hvac") == "cool"
        and (hour := entry_hour(e)) is not None
        and THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_START_H <= hour < THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_END_H
    )
    if peak_cool_count < THERMAL_SOLAR_PHASE_AC_MIN_COOL_ENTRIES:
        return False, REJECT_AC_INSUFFICIENT_MIDDAY_ACTIVITY

    # Gate 4: at least one peak-window entry has indoor > median setpoint
    median_setpoint = sorted(setpoints)[len(setpoints) // 2]
    breach = any(
        e.get("indoor", 0) > median_setpoint
        for e in day_entries
        if (hour := entry_hour(e)) is not None
        and THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_START_H <= hour < THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_END_H
    )
    if not breach:
        return False, REJECT_AC_NO_SETPOINT_BREACH

    return True, ""


def estimate_ac_duty_solar_phase(day_entries: list[dict]) -> float | None:
    """Estimate solar phase offset from AC duty cycle peak hour.

    Counts cool entries per hour in the 11:00-16:00 window, computes duty fraction,
    finds the peak-duty hour, and returns (peak_hour - 13) clamped to
    [THERMAL_SOLAR_PHASE_OFFSET_MIN, THERMAL_SOLAR_PHASE_OFFSET_MAX].

    Returns None if no cool entries exist in the window.
    Pure function — no instance state.
    """
    # Count cool and total entries per hour in 11:00-16:00 window
    cool_counts: dict[int, int] = {}
    total_counts: dict[int, int] = {}
    for e in day_entries:
        h = entry_hour(e)
        _start = THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_START_H
        _end = THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_END_H
        if h is None or not (_start <= h < _end):
            continue
        total_counts[h] = total_counts.get(h, 0) + 1
        if e.get("hvac") == "cool":
            cool_counts[h] = cool_counts.get(h, 0) + 1

    if not cool_counts:
        return None

    # Duty fraction per hour
    duty = {h: cool_counts[h] / total_counts[h] for h in cool_counts if total_counts.get(h, 0) > 0}
    if not duty:
        return None

    peak_hour = max(duty, key=lambda h: duty[h])
    offset = float(peak_hour - 13)
    return max(float(THERMAL_SOLAR_PHASE_OFFSET_MIN), min(float(THERMAL_SOLAR_PHASE_OFFSET_MAX), offset))
