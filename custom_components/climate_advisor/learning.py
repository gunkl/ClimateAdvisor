"""Learning engine for Climate Advisor.

Tracks human compliance with suggestions, HVAC runtime patterns, and
environmental outcomes to generate adaptive improvement suggestions.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict, TypeGuard, cast

from homeassistant.util import dt as dt_util

from . import i18n, store_json
from .const import (
    COMPLIANCE_THRESHOLD_LOW,
    LEARNING_DB_FILE,
    MIN_DATA_POINTS_FOR_SUGGESTION,
    MIN_WEATHER_BIAS_OBSERVATIONS,
    OBS_TYPE_HVAC_HEAT,
    OVERCOOL_MAX_F,
    OVERCOOL_TRIGGER_DP_F,
    REJECT_ABANDONED,
    REJECT_NO_K_PASSIVE,
    REJECT_OLS_BAD_FIT,
    REJECT_OLS_BOUNDS,
    REJECT_OLS_WRONG_SIGN,
    REJECT_SMALL_DELTA,
    REJECT_TOO_FEW_BLOCKS,
    REJECT_TOO_FEW_SAMPLES,
    THERMAL_BLOCK_OLS_BLOCK_MINUTES,
    THERMAL_BLOCK_OLS_MIN_BLOCKS,
    THERMAL_EVIDENCE_HALF_N,
    THERMAL_HVAC_MIN_SIGNAL_F,
    THERMAL_K_ACTIVE_COOL_MAX,
    THERMAL_K_ACTIVE_COOL_MIN,
    THERMAL_K_ACTIVE_HEAT_MAX,
    THERMAL_K_ACTIVE_HEAT_MIN,
    THERMAL_K_PASSIVE_MAX,
    THERMAL_K_PASSIVE_MIN,
    THERMAL_K_SOLAR_MAX_F_PER_HR,
    THERMAL_LEGACY_OBS_WEIGHT,
    THERMAL_MIN_DECAY_SAMPLES,
    THERMAL_MIN_POST_HEAT_SAMPLES,
    THERMAL_MIN_R_SQUARED,
    THERMAL_OBS_KIND_CAPS,
    THERMAL_SOLAR_FACTOR_MIN_RANGE,
    THERMAL_SWING_CONF_HIGH,
    THERMAL_SWING_CONF_LOW,
    THERMAL_SWING_CONF_MEDIUM,
    THERMAL_SWING_DEFAULT_F,
    THERMAL_SWING_DEFINITION_VERSION,
    WEATHER_BIAS_MAX_OBS,
)
from .cycle_model import CYCLE_INFO_MAX, CYCLE_MAX_CYCLES, HELD_MIN_KEEP
from .cycle_model import MODEL_VERSION as CYCLE_MODEL_VERSION
from .storage_paths import migrate_legacy_storage_file, resolve_entry_scoped_path
from .swing import (
    SWING_DEFINITION_TEXT,
    apply_coast_samples,
    apply_swing_samples,
    record_swing_audit,
    refresh_swing_cache,
    reset_swing_cache,
    swing_debug_summary,
)
from .thermal_confidence import displaced_keep as _displaced_keep
from .thermal_confidence import (
    drop_stored_grades,
    explain_physics_eligibility,
    grade_hvac_confidence,
    grade_passive_confidence,
    grade_solar_confidence,
    hvac_evidence_count,
)
from .thermal_confidence import evidence_keep as _evidence_keep
from .thermal_confidence import fit_agrees_with_prior as _fit_agrees_with_prior
from .ventilation import MECH_VENT_TYPES

_LOGGER = logging.getLogger(__name__)

# Every suggestion key generate_suggestions() can produce and accept_suggestion() recognizes. The
# respond_to_suggestion service rejects any other key (quality scale action-exceptions, #1637).
SUGGESTION_KEYS = frozenset(
    {
        "low_window_compliance",
        "frequent_overrides",
        "short_departures",
        "thermal_model_ready",
        "forecast_bias_significant",
        "high_runtime_mild_days",
        "humid_overcool",
    }
)

# Issue #1695 (plan #1507 wave 3b, I6): "Turn on Humid Overcool" (advice only, #1652) needs this many minutes of
# reported cooling with the overcool humid latch on (indoor dew point at or above OVERCOOL_TRIGGER_DP_F, released at
# OVERCOOL_RELEASE_DP_F) over the last 14 daily records. Chosen by what-if (docs/05-LEARNING-ENGINE-DESIGN.md
# "Pattern: Humid Cooling With Humid Overcool Off"): a humid-climate house (indoor dew point ~59-65 °F, 1.5-2.3 h of AC
# on a humid day) reaches it in 2-5 humid days and within 13 days even in the slowest case; the owner's dry-summer
# house reaches it only in its single muggiest fortnight (max 281 min in any 14 days, May-Oct 2026), when overcool
# would have acted. 360 min never fires there and misses the slowest humid case (19 days).
HUMID_OVERCOOL_SUGGEST_MINUTES = 240.0

# Issue #1110: which shutdown path persisted the restart-cause diagnostics.
SHUTDOWN_KIND_UNLOAD = "unload"  # config-entry unload (zone reload / repair / removal)
SHUTDOWN_KIND_HA_STOP = "ha_stop"  # EVENT_HOMEASSISTANT_STOP (real HA restart/stop)
SHUTDOWN_KINDS = frozenset({SHUTDOWN_KIND_UNLOAD, SHUTDOWN_KIND_HA_STOP})


class ObsSample(TypedDict):
    timestamp: str
    indoor_temp_f: float
    outdoor_temp_f: float
    elapsed_minutes: float


class PendingObservation(TypedDict):
    obs_type: str
    obs_id: str
    start_time: str
    status: str
    samples: list
    flags_at_start: dict
    schema_version: int


class ThermalRejectionEvent(TypedDict, total=False):
    # Issue #1775: ``reason`` (free text) is additive; events stored before 0.9.106 do not carry it
    obs_type: str
    reason_code: str
    n_samples: int
    n_required: int
    r_squared: float | None
    r_squared_required: float | None
    delta_t_f: float | None
    delta_t_required: float | None
    elapsed_minutes: int | None
    timestamp: str


# Hard cap on daily records — 2 years of data is the absolute maximum.
# The 90-day rolling trim in record_day() normally keeps the list much shorter;
# this cap protects against edge cases (e.g., trim logic bypassed, time jumps).
MAX_DAILY_RECORDS = 730


@dataclass
class ThermalObservation:
    """A single observed HVAC session — v2 two-parameter physics model."""

    event_id: str
    timestamp: str  # ISO8601 — when committed
    date: str  # YYYY-MM-DD — for rolling trim
    hvac_mode: str  # "heat" / "cool" / "fan_only"
    session_minutes: float
    start_indoor_f: float
    end_indoor_f: float
    peak_indoor_f: float
    start_outdoor_f: float
    avg_outdoor_f: float
    delta_t_avg: float
    k_passive: float  # hr⁻¹, always negative
    k_active: float | None  # °F/hr; None for fan_only sessions
    passive_baseline_rate: float
    r_squared_passive: float
    r_squared_active: float | None  # None for fan_only
    sample_count_pre: int
    sample_count_active: int
    sample_count_post: int
    confidence_grade: str  # "low" | "medium" | "high"
    schema_version: int = 2


# ---------------------------------------------------------------------------
# Module-level physics functions (importable for tests)
# ---------------------------------------------------------------------------


def _grade_passive_confidence(cache: dict) -> str:
    """Compute confidence tier for k_passive based on combined observation count.

    Counts passive observations (chart_log and duty_balance passive fits) plus the evidence behind the pre-upgrade
    value (``rate_prior["k_passive"]["n"] * keep``, halved for every THERMAL_EVIDENCE_HALF_N new passive observations,
    never by time alone). Heat/cool runs
    no longer write k_passive (Issue #1512), so they are counted only for a cache that has no prior yet.

    Excluded types (they write to different cache fields):
      - observation_count_vent_window / observation_count_vent_fan → write to
        k_vent_window / k_vent_fan only (guarded by _envelope_modes check in
        learning.py commit path)
      - observation_count_solar → writes to k_solar only

    Issue #587: fan_only_decay's observation_count_fan_only was previously folded in
    here as an approximation — fan-only-no-windows genuinely resembles passive decay
    with a small forced-convection perturbation, so it was treated as a close proxy
    for envelope decay. That type is retired outright, and its count is DROPPED here
    rather than replaced with observation_count_vent_window/observation_count_vent_fan:
    window-open decay (and especially fan-driven ventilation) are NOT close proxies for
    envelope-only decay — they measure a materially larger, different rate (the same
    premise behind the over-prediction concern that removed the forecast gate bridge in Issue #1512).
    Folding either into *envelope* confidence would be scientifically wrong in a way
    the original fan_only inclusion was not. This is a real, intentional behavior
    change: houses previously getting confidence credit from fan_only_decay will show
    slightly lower confidence_k_passive after upgrade — called out explicitly in the
    CHANGELOG as deliberate, not a silent regression.
    """
    return grade_passive_confidence(cache)


def _ewma_update_field(cache: dict, field_name: str, value: float, alpha: float) -> None:
    """Blend value into cache[field_name] via EWMA, initializing on first observation.

    Factors out the `if cache.get(field) is None: cache[field] = value; else: cache[field]
    = (1-alpha)*cache[field] + alpha*value` pattern that would otherwise be repeated per
    field (Issue #587) — small, but the same class of duplication the vent-split trigger/
    abort logic avoids. Immediately reusable by k_passive/k_active_heat/k_active_cool's
    own EWMA blocks too if touched later (not required for this change).
    """
    if cache.get(field_name) is None:
        cache[field_name] = value
    else:
        cache[field_name] = (1.0 - alpha) * cache[field_name] + alpha * value


# "duty_balance" observations are no longer written (Issue #1512: retired); stored ones stay and age out.
_CHART_LOG_FIT_SOURCES = ("endpoint", "block_ols", "duty_balance")

# The cycle-model outputs kept in thermal_model_cache["cycle_fit_<mode>"] (SPEC2 Estimator, outputs per mode).
CYCLE_FIT_KEYS = (
    "q",
    "sd_q",
    "k_p_cycle",
    "sd_k",
    "coast_area_f",
    "tau",
    "ne",
    "n_cycles",
    "er_q",
    "grade",
    "resolution_f",
    "k_pinned",
    "reasons",
    "prior_source",
    "prior_q",
    "prior_sd_q",
    "ne_w",
    "entity",
    "t_first",
    "t_last",
    # Issue #1512 reopened: sensor lag, honesty of the grade, sensor class, information units, model version
    "sensor_class",
    "k_source",
    "k_dependent",
    "q_sd_from_k",
    "q_if_k_alt",
    "lag_min",
    "lag_sd_min",
    "lag_identified",
    "lag_profile",
    "lag_pooled",
    "edge_delay_min",
    "run_median_min",
    "grade_caps",
    "n_contradicted",
    "contradicted_share",
    "overdispersion",
    "info_ref",
    "model_version",
)
# The fields of a usable fit kept as ``cycle_fit_<mode>["held"]`` once its cycles leave the pool (finding 4); plus
# ``at`` (when it was fitted) and ``keep`` (the share of its evidence newer cycles left it).
_HELD_KEYS = ("q", "sd_q", "ne_w", "entity", "t_first", "t_last", "applied", "grade", "info_ref")


def _new_information(result: dict, t_new: list, unit: Any = None) -> float:
    """How much new evidence the new eligible cycles ``t_new`` of a fit carry, in reference cycles (Issue #1512).

    Each new cycle's information (``result["info_eligible"]``, parallel to ``t_eligible``) is already in reference
    cycles (``cycle_model._cycle_information``: time-weighted, so it does not depend on how often the sensor reports;
    a 10-minute maintenance run is about 1), and one cycle counts for at most ``CYCLE_INFO_MAX`` (5): a single long
    run cannot wipe the evidence carried from before (verification 2026-11-13: one 60-minute run used to count as
    397 cycles against the pool median). The unit is fixed, so the displacement does not depend on the neighbouring
    cycles. ``unit`` is accepted for callers and ignored. Falls back to the count of new cycles when the fit carries
    no information (an older result)."""
    del unit
    t_all = result.get("t_eligible") or []
    infos = result.get("info_eligible") or []
    if len(infos) != len(t_all) or not infos:
        return float(len(t_new))
    new = set(t_new)
    return sum(
        min(max(float(i), 0.0), CYCLE_INFO_MAX)
        for t, i in zip(t_all, infos, strict=True)
        if t in new and isinstance(i, int | float) and not isinstance(i, bool)
    )


def _same_chart_log_fit(a: dict, b: dict) -> bool:
    """True when ``a`` and ``b`` are chart_log fits of the same window (Issue #1476).

    Fits carry the window's first and last chart_log stamps; older fits (before #1476) did not, so
    those match on the fit itself: same mode, estimator, k and R^2 (a refit of one window reproduces
    them exactly, while two different windows never share both to full float precision).
    """
    if a.get("source") not in _CHART_LOG_FIT_SOURCES or a.get("hvac_mode") != b.get("hvac_mode"):
        return False
    if a.get("window_start") and b.get("window_start"):
        return a["window_start"] == b["window_start"] and a.get("window_end") == b.get("window_end")
    return (
        a.get("k_passive") is not None
        and a.get("source") == b.get("source")
        and a.get("k_passive") == b.get("k_passive")
        and a.get("r_squared") == b.get("r_squared")
    )


# Issue #1914: the mechanical ventilator's modes (observation ``hvac_mode``) and the rate each one writes. Like the
# window and fan rates they never feed k_passive. Their counts are read from the retained observations
# (no stored count).
_MECH_VENT_FIELD: dict[str, str] = {mode: field for _t, _k, mode, field in MECH_VENT_TYPES}
# Every ventilated mode: none of them is the closed house.
_VENTILATED_MODES: tuple[str, ...] = ("vent_window", "vent_fan", *_MECH_VENT_FIELD)
# obs_type -> the observation's ``hvac_mode`` for the decay commits (passive, windows, fan, ventilator).
_DECAY_TAG_MAP: dict[str, str] = {
    "passive_decay": "passive",
    "vent_window_decay": "vent_window",
    "vent_fan_decay": "vent_fan",
    **{t: mode for t, _k, mode, _f in MECH_VENT_TYPES},
}
# The ventilated decay commits, which try the two-parameter (rate plus sun) fit first.
_VENT_DECAY_TYPES: tuple[str, ...] = tuple(t for t, mode in _DECAY_TAG_MAP.items() if mode != "passive")


def mech_vent_observation_count(observations: list[dict] | None, mode: str) -> int:
    """How many retained observations of a ventilator mode (``vent_mech`` / ``vent_bypass``) there are (Issue #1914)."""
    return sum(1 for o in observations or [] if isinstance(o, dict) and o.get("hvac_mode") == mode)


def _replay_envelope_k_passive(obs_list: list[dict]) -> float | None:
    """EWMA ``k_passive`` as ``_update_thermal_model_cache`` builds it from these observations, from empty."""
    alpha_map = {"high": 0.3, "medium": 0.15, "low": 0.05}
    cache: dict = {}
    for o in obs_list:
        k = o.get("k_passive")
        if isinstance(k, (int, float)) and o.get("hvac_mode") not in _VENTILATED_MODES:
            _ewma_update_field(cache, "k_passive", k, alpha_map.get(o.get("confidence_grade", "low"), 0.05))
    return cache.get("k_passive")


def _apply_two_param_solar_update(cache: dict, obs: dict, grade: str) -> None:
    """Blend a 2-param vent-split commit's separated k_solar term into the cache.

    Shared by both vent_window_decay and vent_fan_decay commits (Issue #587) — factored
    out of what was previously written once for the single "ventilated" branch, now
    shared across both split branches rather than copy-pasted.
    """
    k_sol = obs.get("k_solar")
    if k_sol is not None and obs.get("two_param"):
        alpha_sol = {"high": 0.3, "medium": 0.15, "low": 0.05}.get(grade, 0.05)
        _ewma_update_field(cache, "k_solar", k_sol, alpha_sol)


def _new_thermal_cache() -> dict:
    """A fresh, empty thermal_model_cache (the one place its key set is spelled out)."""
    return {
        "k_passive": None,
        "k_active_heat": None,
        "k_active_cool": None,
        "k_vent_window": None,
        "k_vent_fan": None,
        "k_vent_mech": None,  # Issue #1914: heat recovery (windows closed, ventilator running)
        "k_vent_bypass": None,  # Issue #1914: outdoor-air / bypass mode
        "k_solar": None,
        "solar_phase_offset_h": None,
        "solar_phase_offset_last_obs_date": None,
        "solar_phase_offset_ac_h": None,
        "solar_phase_offset_ac_obs_count": 0,
        "solar_phase_offset_ac_last_obs_date": None,
        "observation_count_heat": 0,
        "observation_count_cool": 0,
        "observation_count_passive": 0,
        "observation_count_vent_window": 0,
        "observation_count_vent_fan": 0,
        "observation_count_solar": 0,
        "swing_heat_f": None,
        "swing_cool_f": None,
        "observation_count_swing_heat": 0,
        "observation_count_swing_cool": 0,
        "swing_definition_version": THERMAL_SWING_DEFINITION_VERSION,
        "last_observation_date": None,
        "avg_r_squared_passive": None,
        "rate_prior": {},
    }


def _grade_swing_confidence(count: int) -> str:
    """Compute confidence tier for thermostat swing based on observation count."""
    if count < THERMAL_SWING_CONF_LOW:
        return "none"
    if count < THERMAL_SWING_CONF_MEDIUM:
        return "low"
    if count < THERMAL_SWING_CONF_HIGH:
        return "medium"
    return "high"


def _resolve_solar_phase_offset(cache: dict) -> float:
    """Return the best current solar phase offset (Issues #312, #1524).

    The primary (passive-decay fit) gives way to the secondary (AC duty cycle) only as newer secondary evidence
    replaces or contradicts it, never with the passage of time (owner decision 2026-11-11, "fade only on new
    evidence"): ``solar_phase_offset_keep`` is the primary's share (1.0 at first), halved every
    THERMAL_EVIDENCE_HALF_N new AC-duty days that agree with it (every THERMAL_EVIDENCE_HALF_N_CONTRADICT that
    contradict it, ``update_ac_duty_solar_phase_offset``) and restored the same way by new passive windows (the
    secondary's share ``1 - keep`` halved per window count, ``update_solar_phase_offset``). The value is
    ``keep * primary + (1 - keep) * secondary``.

      * primary and a qualified secondary (obs >= THERMAL_SOLAR_PHASE_AC_MIN_OBS): the blend above
      * primary only: the primary;  qualified secondary only: the secondary
      * nothing learned: THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT
    (Was: a primary not observed for THERMAL_PARAM_STALE_DAYS lost to a fresher secondary on day 91 with no new
    measurement arriving.)
    """
    from .const import THERMAL_SOLAR_PHASE_AC_MIN_OBS, THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT

    primary = cache.get("solar_phase_offset_h")
    secondary = cache.get("solar_phase_offset_ac_h")
    ac_obs = cache.get("solar_phase_offset_ac_obs_count", 0)
    secondary_qualified = secondary is not None and ac_obs >= THERMAL_SOLAR_PHASE_AC_MIN_OBS

    if primary is not None and secondary_qualified:
        keep = _evidence_keep({"keep": cache.get("solar_phase_offset_keep")})
        # narrowing: secondary_qualified => secondary is not None
        return keep * float(primary) + (1.0 - keep) * float(cast("float", secondary))
    if primary is not None:
        return float(primary)
    if secondary_qualified:
        return float(cast("float", secondary))  # narrowing: qualified => not None

    # Nothing has ever been learned — use configured default
    return float(THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT)


def migrate_solar_phase_keep(cache: dict, today: Any) -> bool:
    """Give a cache from before Issue #1524 the primary's share once, so the offset in use does not change.

    The old resolver dropped a primary not observed for THERMAL_PARAM_STALE_DAYS in favour of a qualified secondary
    observed within them; such a cache starts with ``keep`` 0.0 (the secondary already replaced it), any other with
    1.0. Read once, at load, when the key is absent; from then on only new evidence moves it. Returns True when set.
    """
    from .const import THERMAL_PARAM_STALE_DAYS, THERMAL_SOLAR_PHASE_AC_MIN_OBS

    if not isinstance(cache, dict) or "solar_phase_offset_keep" in cache:
        return False
    if cache.get("solar_phase_offset_h") is None:
        return False

    def _old_stale(stamp: Any) -> bool:
        try:
            stale = (today - datetime.fromisoformat(str(stamp)[:10]).date()).days > THERMAL_PARAM_STALE_DAYS
            return cast("bool", stale)  # ``today`` is Any
        except ValueError, TypeError:
            return True

    secondary_fresh = (
        cache.get("solar_phase_offset_ac_h") is not None
        and cache.get("solar_phase_offset_ac_obs_count", 0) >= THERMAL_SOLAR_PHASE_AC_MIN_OBS
        and not _old_stale(cache.get("solar_phase_offset_ac_last_obs_date"))
    )
    displaced = _old_stale(cache.get("solar_phase_offset_last_obs_date")) and secondary_fresh
    cache["solar_phase_offset_keep"] = 0.0 if displaced else 1.0
    return True


def _smooth_temps(temps: list[float]) -> list[float]:
    """Apply 3-sample centered moving average to smooth 1-degF integer staircase noise.

    Edge samples are unchanged (no padding artifacts).
    """
    if len(temps) < 3:
        return list(temps)
    smoothed = [temps[0]]
    for i in range(1, len(temps) - 1):
        smoothed.append((temps[i - 1] + temps[i] + temps[i + 1]) / 3.0)
    smoothed.append(temps[-1])
    return smoothed


def compute_k_passive(
    post_samples: list[dict],
    pre_samples: list[dict] | None = None,
    min_samples: int | None = None,
) -> tuple[float | None, float, str | None]:
    """Estimate envelope decay rate (k_passive, hr⁻¹) from HVAC-off sample windows.

    Uses OLS regression forced through origin:
        rate_i = k_passive * delta_i
    where:
        rate_i = (T_indoor[i+1] - T_indoor[i]) / dt_hours
        delta_i = midpoint(T_indoor - T_outdoor) over interval

    Args:
        post_samples: Post-heat/cool samples (list of dicts with
            timestamp, indoor_temp_f, outdoor_temp_f, elapsed_minutes).
        pre_samples: Optional pre-heat samples (also HVAC-off), used to
            increase regression data density.
        min_samples: Override OLS floor (default: THERMAL_MIN_POST_HEAT_SAMPLES).
            Set to THERMAL_MIN_DECAY_SAMPLES for short rolling-window decay obs.

    Returns:
        Tuple of (k_passive, r_squared, reason_code). k_passive is None if regression
        fails validation (too few points, wrong sign, or bad R²). reason_code is one of
        the REJECT_* constants when k_passive is None, else None on success.
    """
    # Process each window independently to avoid spurious rates at the pre→post boundary.
    # The boundary between pre-heat and post-heat spans the active heating phase where
    # indoor temp rises — computing a rate across that gap yields a large positive spike
    # that corrupts the OLS estimate.
    _min_s = min_samples if min_samples is not None else THERMAL_MIN_POST_HEAT_SAMPLES
    windows: list[list[dict]] = []
    if pre_samples:
        windows.append(list(pre_samples))
    windows.append(list(post_samples))

    total_samples = sum(len(w) for w in windows)
    if total_samples < _min_s + 1:
        return None, 0.0, REJECT_TOO_FEW_SAMPLES

    rates: list[float] = []
    deltas: list[float] = []
    for window in windows:
        if len(window) < 2:
            continue
        indoor_raw = [s["indoor_temp_f"] for s in window]
        outdoor = [s["outdoor_temp_f"] for s in window]
        elapsed = [s["elapsed_minutes"] for s in window]
        indoor = _smooth_temps(indoor_raw)
        for i in range(len(indoor) - 1):
            dt_hours = (elapsed[i + 1] - elapsed[i]) / 60.0
            if dt_hours <= 0:
                continue
            rate = (indoor[i + 1] - indoor[i]) / dt_hours
            delta = ((indoor[i] + indoor[i + 1]) / 2.0) - ((outdoor[i] + outdoor[i + 1]) / 2.0)
            rates.append(rate)
            deltas.append(delta)

    if len(rates) < _min_s:
        return None, 0.0, REJECT_TOO_FEW_SAMPLES

    sum_rd = sum(r * d for r, d in zip(rates, deltas, strict=False))
    sum_d2 = sum(d * d for d in deltas)
    if sum_d2 == 0:
        return None, 0.0, REJECT_SMALL_DELTA

    k_p = sum_rd / sum_d2

    # Validate sign and bounds
    if k_p > 0:
        _LOGGER.debug(
            "compute_k_passive: wrong sign k_p=%.5f (must be < 0) n=%d",
            k_p,
            len(rates),
        )
        return None, 0.0, REJECT_OLS_WRONG_SIGN
    if not (THERMAL_K_PASSIVE_MIN <= k_p <= THERMAL_K_PASSIVE_MAX):
        _LOGGER.debug(
            "compute_k_passive: out of bounds k_p=%.5f (must be in [%.3f, %.3f]) n=%d",
            k_p,
            THERMAL_K_PASSIVE_MIN,
            THERMAL_K_PASSIVE_MAX,
            len(rates),
        )
        return None, 0.0, REJECT_OLS_BOUNDS

    # R² (vs forced-through-origin model)
    ss_res = sum((r - k_p * d) ** 2 for r, d in zip(rates, deltas, strict=False))
    ss_tot = sum(r * r for r in rates)
    r_squared = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0
    r_squared = max(0.0, r_squared)

    if r_squared < THERMAL_MIN_R_SQUARED:
        return None, r_squared, REJECT_OLS_BAD_FIT

    return k_p, r_squared, None


def compute_k_passive_blocks(
    window_entries: list[dict],
    block_minutes: int = THERMAL_BLOCK_OLS_BLOCK_MINUTES,
    min_blocks: int = THERMAL_BLOCK_OLS_MIN_BLOCKS,
) -> tuple[float | None, float, str | None]:
    """Block-averaged 1-param OLS estimator for k_passive using chart_log window data.

    Aggregates chart_log entries into block_minutes-wide blocks, averages indoor/outdoor
    temp within each block, then runs compute_k_passive on the block averages. This
    reduces 1°F thermostat quantization noise via CLT before OLS, giving a meaningful R².

    Args:
        window_entries: List of chart_log entry dicts with keys "ts" (ISO string),
            "indoor" (°F float), and "outdoor" (°F float).
        block_minutes: Width of each averaging block in minutes (default 60).
        min_blocks: Minimum number of blocks required (default 6, i.e. ≥6h window).

    Returns:
        Tuple of (k_passive, r_squared, reason_code) — same shape as compute_k_passive.
        reason_code is REJECT_TOO_FEW_BLOCKS when fewer than min_blocks remain after
        aggregation, or a downstream REJECT_* code if compute_k_passive itself rejects.
    """
    if not window_entries:
        return None, 0.0, REJECT_TOO_FEW_SAMPLES

    # Parse t0 from the first entry's ISO timestamp
    try:
        t0_str = window_entries[0]["ts"]
        t0 = datetime.fromisoformat(t0_str)
        if t0.tzinfo is None:
            t0 = t0.replace(tzinfo=UTC)
        t0_epoch = t0.timestamp()
    except ValueError, KeyError, TypeError:
        return None, 0.0, REJECT_TOO_FEW_SAMPLES

    # Group entries into block_minutes-wide blocks
    blocks: dict[int, list[dict]] = {}
    for entry in window_entries:
        try:
            ts_str = entry["ts"]
            ts = datetime.fromisoformat(ts_str)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            elapsed_s = ts.timestamp() - t0_epoch
            block_idx = int((elapsed_s / 60.0) // block_minutes)
            blocks.setdefault(block_idx, []).append(entry)
        except ValueError, KeyError, TypeError:
            continue

    # Build synthetic samples from block averages
    synthetic_samples: list[dict] = []
    for block_idx in sorted(blocks.keys()):
        block_entries = blocks[block_idx]
        if len(block_entries) < 2:
            continue
        mean_indoor = sum(float(e["indoor"]) for e in block_entries) / len(block_entries)
        mean_outdoor = sum(float(e["outdoor"]) for e in block_entries) / len(block_entries)
        mean_elapsed = sum(
            (
                datetime.fromisoformat(e["ts"])
                .replace(
                    tzinfo=UTC
                    if datetime.fromisoformat(e["ts"]).tzinfo is None
                    else datetime.fromisoformat(e["ts"]).tzinfo
                )
                .timestamp()
                - t0_epoch
            )
            / 60.0
            for e in block_entries
        ) / len(block_entries)
        synthetic_samples.append(
            {
                "indoor_temp_f": mean_indoor,
                "outdoor_temp_f": mean_outdoor,
                "elapsed_minutes": mean_elapsed,
            }
        )

    if len(synthetic_samples) < min_blocks:
        return None, 0.0, REJECT_TOO_FEW_BLOCKS

    return compute_k_passive(synthetic_samples, min_samples=min_blocks - 1)


def _interp_outdoor(times_hours: list[float], outdoors: list[float], t: float) -> float:
    """Piecewise-linear interpolation of outdoor temp at time t (hours since window start).

    Clamps to the first/last sample when t falls outside the window's time range.
    Windows are short (at most a few dozen samples), so a linear scan is simple and
    fast enough — no need for binary search.
    """
    if t <= times_hours[0]:
        return outdoors[0]
    if t >= times_hours[-1]:
        return outdoors[-1]
    for i in range(len(times_hours) - 1):
        t0, t1 = times_hours[i], times_hours[i + 1]
        if t0 <= t <= t1:
            if t1 == t0:
                return outdoors[i]
            frac = (t - t0) / (t1 - t0)
            return outdoors[i] + frac * (outdoors[i + 1] - outdoors[i])
    return outdoors[-1]


def _integrate_indoor_rk4(
    t_start_indoor: float,
    times_hours: list[float],
    outdoors: list[float],
    k: float,
    dt_hours: float,
    n_steps: int,
) -> float:
    """RK4 forward-integrate dT/dt = k*(T - T_out(t)) from t=0 to t=dt_hours.

    T_out(t) is the piecewise-linear interpolation of the window's real per-sample
    outdoor trace (_interp_outdoor) rather than a constant window-average — this is
    the mechanism behind Defect A's time-varying-outdoor bias fix (Issue #587).
    """
    if n_steps < 1:
        n_steps = 1
    h = dt_hours / n_steps
    t = 0.0
    temp = t_start_indoor
    for _ in range(n_steps):

        def _deriv(tt: float, tt_indoor: float) -> float:
            return k * (tt_indoor - _interp_outdoor(times_hours, outdoors, tt))

        k1 = _deriv(t, temp)
        k2 = _deriv(t + h / 2.0, temp + h / 2.0 * k1)
        k3 = _deriv(t + h / 2.0, temp + h / 2.0 * k2)
        k4 = _deriv(t + h, temp + h * k3)
        temp += (h / 6.0) * (k1 + 2.0 * k2 + 2.0 * k3 + k4)
        t += h
    return temp


def compute_k_passive_endpoint(
    window: list[dict],
    k_min: float,
    k_max: float,
) -> float | None:
    """Bisection root-find k using the window's real per-sample outdoor trace (Issue #587).

    Fixes Defect A: the prior closed-form endpoint formula
    (``ratio = (T_end - T_out_avg) / (T_start - T_out_avg); k = ln(ratio) / dt``) collapsed
    the window's outdoor readings into a single scalar average, assuming outdoor
    temperature held constant across the whole window. It doesn't — outdoor swings
    through the day — and this produced k values 1.3x-1.9x higher in magnitude than the
    ODE-consistent true rate on real overnight windows (confirmed via independent RK4
    numerical integration against the same raw samples).

    Root-finds (bisection) the k value whose RK4 forward-integration of
    dT/dt = k*(T - T_out(t)) — using the window's real per-sample outdoor trace,
    piecewise-linearly interpolated between samples (_interp_outdoor) — reproduces the
    observed T_end starting from T_start.

    Stays bookend-only on the *indoor* side (#141's blip-immunity design constraint,
    reaffirmed for this fix): only T_start/T_end (window[0]["indoor"]/window[-1]["indoor"])
    ever feed the root-find target — no interior indoor samples are read, so a mid-window
    indoor sensor blip cannot skew the result. Only the *outdoor* series gains full
    per-sample resolution. On a 2-sample window, piecewise-linear interpolation over the
    2 outdoor points *is* the whole trace, so the result naturally matches the old
    closed-form answer in that degenerate case.

    Args:
        window: chart_log window entries — dicts with "ts" (ISO string), "indoor" (°F),
            "outdoor" (°F), ordered by time, at least 2 entries.
        k_min: Lower bracket bound for bisection (e.g. THERMAL_K_PASSIVE_MIN).
        k_max: Upper bracket bound for bisection (e.g. THERMAL_K_PASSIVE_MAX).

    Returns:
        The root-found k (hr⁻¹), or None if no root exists in [k_min, k_max] — the same
        regime-filter role the old ratio<=0/ratio>=1.0 reject played: an unreachable
        T_end given the real outdoor path means this window doesn't fit a single-k decay
        model within the physically valid range, so the caller should fall back to
        block-OLS (Estimator B) instead.
    """
    if len(window) < 2:
        return None

    try:
        ts_list = [datetime.fromisoformat(s["ts"]) for s in window]
    except ValueError, KeyError, TypeError:
        return None
    ts_list = [ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts for ts in ts_list]
    t0_epoch = ts_list[0].timestamp()
    times_hours = [(ts.timestamp() - t0_epoch) / 3600.0 for ts in ts_list]
    try:
        outdoors = [float(s["outdoor"]) for s in window]
        t_start = float(window[0]["indoor"])
        t_end = float(window[-1]["indoor"])
    except KeyError, TypeError, ValueError:
        return None

    dt_hours = times_hours[-1]
    if dt_hours <= 0:
        return None

    # At least 4 RK4 sub-steps per sample interval, floor of 40 total steps so even a
    # 2-sample window integrates accurately.
    n_steps = max(40, (len(window) - 1) * 4)

    def _residual(k: float) -> float:
        return _integrate_indoor_rk4(t_start, times_hours, outdoors, k, dt_hours, n_steps) - t_end

    f_lo = _residual(k_min)
    f_hi = _residual(k_max)

    if f_lo == 0.0:
        return k_min
    if f_hi == 0.0:
        return k_max
    if (f_lo > 0) == (f_hi > 0):
        # No sign change across the bracket — no single-k decay model in the valid range
        # reproduces this window's observed T_end given its real outdoor path.
        return None

    lo, hi = k_min, k_max
    flo = f_lo
    for _ in range(60):
        mid = (lo + hi) / 2.0
        fmid = _residual(mid)
        if fmid == 0.0:
            return mid
        if (flo > 0) == (fmid > 0):
            lo = mid
            flo = fmid
        else:
            hi = mid
    return (lo + hi) / 2.0


def compute_k_env_solar(
    samples: list[dict],
    min_samples: int = 4,
) -> tuple[float | None, float | None, float | None]:
    """Two-parameter OLS: dT/dt = k_env*(T_in-T_out) + k_solar*solar_factor.

    Separates ventilation-driven heat transfer (k_env) from solar gain (k_solar)
    in ventilated_decay observations.  Uses the same sign convention as compute_k_passive:
    delta = midpoint(T_in - T_out), rate = k_env * delta + k_solar * sf.
    k_env < 0 means the envelope/ventilation cools the home (indoor > outdoor → rate < 0).

    Returns (k_env, k_solar, r_squared) or (None, None, None) on failure.
    k_env expected range: [THERMAL_K_PASSIVE_MIN, 0.001] (matches k_passive convention)
    k_solar expected range: [0.0, 8.0] °F/hr (positive; solar warms, not cools)

    Falls back to (None, None, None) if:
    - fewer than min_samples pairs are available
    - solar_factor range across samples is < THERMAL_SOLAR_FACTOR_MIN_RANGE (collinear / no solar signal)
    - OLS matrix is near-singular (det ≈ 0)
    """
    pairs = []
    for i in range(len(samples) - 1):
        s0, s1 = samples[i], samples[i + 1]
        # cast: the ``any(v is None ...)`` skip below proves these six are present
        t0_in = cast("float", s0.get("indoor_temp_f"))
        t1_in = cast("float", s1.get("indoor_temp_f"))
        t0_out = cast("float", s0.get("outdoor_temp_f"))
        t1_out = cast("float", s1.get("outdoor_temp_f"))
        sf0 = s0.get("solar_factor", 0.0)
        sf1 = s1.get("solar_factor", 0.0)
        e0 = cast("float", s0.get("elapsed_minutes"))
        e1 = cast("float", s1.get("elapsed_minutes"))
        if any(v is None for v in (t0_in, t1_in, t0_out, t1_out, e0, e1)):
            continue
        dt_hours = (e1 - e0) / 60.0
        if dt_hours <= 0:
            continue
        rate = (t1_in - t0_in) / dt_hours
        # delta = midpoint(T_in - T_out): positive when indoor warmer than outdoor
        delta = ((t0_in - t0_out) + (t1_in - t1_out)) / 2.0
        sf = (sf0 + sf1) / 2.0
        pairs.append((rate, delta, sf))

    if len(pairs) < min_samples:
        return None, None, None

    rates = [p[0] for p in pairs]
    deltas = [p[1] for p in pairs]
    sfs = [p[2] for p in pairs]

    # Collinearity guard: need sufficient solar_factor variation for 2-param separation
    sf_range = max(sfs) - min(sfs)
    if sf_range < THERMAL_SOLAR_FACTOR_MIN_RANGE:
        return None, None, None  # caller falls back to 1-param

    # 2×2 normal equations (no intercept): [x1x1 x1x2; x1x2 x2x2] @ [k_env; k_solar] = [x1y; x2y]
    x1x1 = sum(d * d for d in deltas)
    x2x2 = sum(s * s for s in sfs)
    x1x2 = sum(d * s for d, s in zip(deltas, sfs, strict=False))
    x1y = sum(d * r for d, r in zip(deltas, rates, strict=False))
    x2y = sum(s * r for s, r in zip(sfs, rates, strict=False))
    det = x1x1 * x2x2 - x1x2 * x1x2
    if abs(det) < 1e-12:
        return None, None, None  # numerical collinearity

    k_env = (x2x2 * x1y - x1x2 * x2y) / det
    k_solar = (x1x1 * x2y - x1x2 * x1y) / det

    # R² (mean-centered, 2-param)
    mean_r = sum(rates) / len(rates)
    ss_res = sum((r - k_env * d - k_solar * s) ** 2 for r, d, s in zip(rates, deltas, sfs, strict=False))
    ss_tot = sum((r - mean_r) ** 2 for r in rates)
    r_squared = max(0.0, 1.0 - ss_res / ss_tot) if ss_tot > 0 else 0.0

    return k_env, k_solar, r_squared


def compute_k_active(
    active_samples: list[dict],
    k_passive: float,
    session_mode: str,
) -> tuple[float | None, float]:
    """Estimate HVAC contribution rate (k_active, °F/hr) from active-phase samples.

    For each active interval:
        k_active_i = rate_i - k_passive * delta_i

    Args:
        active_samples: Samples during active heating/cooling phase.
        k_passive: Validated k_passive from the same event.
        session_mode: "heat", "cool", or "fan_only".

    Returns:
        Tuple of (k_active, r_squared). k_active is None for fan_only or
        when fewer than 2 active samples are available.
    """
    if session_mode == "fan_only" or len(active_samples) < 2:
        return None, 0.0

    indoor_raw = [s["indoor_temp_f"] for s in active_samples]
    outdoor = [s["outdoor_temp_f"] for s in active_samples]
    elapsed = [s["elapsed_minutes"] for s in active_samples]

    indoor = _smooth_temps(indoor_raw)

    k_actives: list[float] = []
    rates: list[float] = []
    for i in range(len(indoor) - 1):
        dt_hours = (elapsed[i + 1] - elapsed[i]) / 60.0
        if dt_hours <= 0:
            continue
        rate = (indoor[i + 1] - indoor[i]) / dt_hours
        delta = ((indoor[i] + indoor[i + 1]) / 2.0) - ((outdoor[i] + outdoor[i + 1]) / 2.0)
        k_a_i = rate - k_passive * delta
        k_actives.append(k_a_i)
        rates.append(rate)

    if not k_actives:
        return None, 0.0

    k_active = sum(k_actives) / len(k_actives)

    # Sanity bounds
    if session_mode == "heat" and not (THERMAL_K_ACTIVE_HEAT_MIN <= k_active <= THERMAL_K_ACTIVE_HEAT_MAX):
        return None, 0.0
    if session_mode == "cool" and not (THERMAL_K_ACTIVE_COOL_MIN <= k_active <= THERMAL_K_ACTIVE_COOL_MAX):
        return None, 0.0

    var_residual = sum((k_a - k_active) ** 2 for k_a in k_actives)
    var_total = sum((r - sum(rates) / len(rates)) ** 2 for r in rates)
    r_squared = 1.0 - (var_residual / var_total) if var_total > 0 else 0.0
    r_squared = max(0.0, r_squared)

    return k_active, r_squared


def compute_k_solar(
    samples: list[dict],
    k_passive: float,
) -> tuple[float | None, float]:
    """Estimate solar-gain rate (k_solar, °F/hr) from solar_gain window samples.

    Mirrors compute_k_active's per-interval subtraction pattern: the raw observed
    warming rate over each interval already includes ordinary conduction toward
    (or away from) outdoor temperature — that contribution, `k_passive * delta`,
    must be subtracted before what remains can be credited to solar gain (Issue
    #587, Defect B). Without this subtraction, a purely-conductive warming window
    (e.g. a warm outdoor with zero solar physics) is misreported as solar gain.

    For each interval:
        k_solar_i = rate_i - k_passive * delta_i

    Args:
        samples: Solar-gain window samples (indoor_temp_f, outdoor_temp_f,
            elapsed_minutes), at least 2.
        k_passive: Cached k_passive (envelope decay rate, hr⁻¹, always negative)
            from the current best thermal model — the subtrahend, never itself
            committed as part of this observation.

    Returns:
        Tuple of (k_solar, r_squared). k_solar is None when fewer than 2 samples
        are available or all intervals have non-positive dt. Bounded to
        [0.0, THERMAL_K_SOLAR_MAX_F_PER_HR] — a negative result (i.e. subtraction
        would credit "negative solar gain") is clamped to 0.0.
    """
    if len(samples) < 2:
        return None, 0.0

    indoor = [s["indoor_temp_f"] for s in samples]
    outdoor = [s["outdoor_temp_f"] for s in samples]
    elapsed = [s["elapsed_minutes"] for s in samples]

    k_solars: list[float] = []
    rates: list[float] = []
    for i in range(len(indoor) - 1):
        dt_hours = (elapsed[i + 1] - elapsed[i]) / 60.0
        if dt_hours <= 0:
            continue
        rate = (indoor[i + 1] - indoor[i]) / dt_hours
        delta = ((indoor[i] + indoor[i + 1]) / 2.0) - ((outdoor[i] + outdoor[i + 1]) / 2.0)
        k_solar_i = rate - k_passive * delta
        k_solars.append(k_solar_i)
        rates.append(rate)

    if not k_solars:
        return None, 0.0

    k_solar = sum(k_solars) / len(k_solars)
    k_solar = max(0.0, min(THERMAL_K_SOLAR_MAX_F_PER_HR, k_solar))

    var_residual = sum((k_s - k_solar) ** 2 for k_s in k_solars)
    var_total = sum((r - sum(rates) / len(rates)) ** 2 for r in rates)
    r_squared = 1.0 - (var_residual / var_total) if var_total > 0 else 0.0
    r_squared = max(0.0, r_squared)

    return k_solar, r_squared


def compute_k_active_single_point(
    T_start: float,
    T_peak: float,
    elapsed_hours: float,
    k_passive: float,
    avg_delta_t: float,
    session_mode: str,
) -> float | None:
    """Single-point k_active estimate using actual cycle duration and ΔT.

    Used when n_active < 2 (cycle shorter than sampling interval).
    Physics: k_active = (T_peak - T_start) / elapsed - k_passive * avg(T_in - T_out)

    Args:
        T_start: Indoor temperature at HVAC start (°F).
        T_peak: Peak indoor temperature during/after cycle (°F).
        elapsed_hours: True HVAC-on duration derived from timestamps (hours).
        k_passive: Envelope or proxy decay rate (hr⁻¹, expected negative).
        avg_delta_t: Mean (T_indoor - T_outdoor) across available samples (°F).
        session_mode: "heat" or "cool".

    Returns:
        k_active (°F/hr) within validated bounds, or None if signal is too small,
        elapsed is zero, or result falls outside physical bounds.
    """
    if elapsed_hours <= 0:
        return None
    signal = T_peak - T_start
    if session_mode == "heat" and signal < THERMAL_HVAC_MIN_SIGNAL_F:
        return None
    if session_mode == "cool" and signal > -THERMAL_HVAC_MIN_SIGNAL_F:
        return None
    gross_rate = signal / elapsed_hours
    k_active = gross_rate - k_passive * avg_delta_t
    if session_mode == "heat" and not (THERMAL_K_ACTIVE_HEAT_MIN <= k_active <= THERMAL_K_ACTIVE_HEAT_MAX):
        return None
    if session_mode == "cool" and not (THERMAL_K_ACTIVE_COOL_MIN <= k_active <= THERMAL_K_ACTIVE_COOL_MAX):
        return None
    return k_active


_GRADE_WEIGHT = {"high": 1.0, "medium": 0.6, "low": 0.3}


def weighted_median(pairs: list[tuple[float, float]]) -> float | None:
    """Median of ``(value, weight)`` pairs; the midpoint of the two values when the weight splits exactly."""
    pts = sorted((v, w) for v, w in pairs if w > 0)
    if not pts:
        return None
    half = sum(w for _, w in pts) / 2.0
    cum = 0.0
    for i, (v, w) in enumerate(pts):
        cum += w
        if cum > half + 1e-12:
            return v
        if abs(cum - half) <= 1e-12 and i + 1 < len(pts):
            return (v + pts[i + 1][0]) / 2.0
    return pts[-1][0]


def _obs_rate_weight(obs: dict, *, legacy: bool) -> float:
    """Base weight of one observation: grade weight x method weight (the newer-evidence share is applied after)."""
    grade_w = _GRADE_WEIGHT.get(obs.get("confidence_grade", "low"), _GRADE_WEIGHT["low"])
    return grade_w * (THERMAL_LEGACY_OBS_WEIGHT if legacy else 1.0)


def _newer_share(n_newer: float) -> float:
    """The share of its weight an observation keeps once ``n_newer`` newer ones feed the same rate (Issue #1523)."""
    return cast("float", 0.5 ** (n_newer / THERMAL_EVIDENCE_HALF_N))


def thermal_obs_kind(obs: dict) -> str:
    """The retention kind of an observation (Issue #1523): its ``hvac_mode`` when it has a share, else ``other``."""
    mode = obs.get("hvac_mode") if isinstance(obs, dict) else None
    return mode if isinstance(mode, str) and mode != "other" and mode in THERMAL_OBS_KIND_CAPS else "other"


def trim_thermal_observations(observations: list[dict], kind: str, held: int = 0) -> list[dict]:
    """Drop the oldest observations of ``kind`` beyond its share of the cap (Issue #1523); other kinds untouched.

    The share is ``THERMAL_OBS_KIND_CAPS[kind]``, or ``held`` when the kind already held more than that (a list
    stored before the shares existed): such a kind keeps its size, one in, one out, and is never cut at once, so the
    rates it feeds do not step. List order is the order of arrival (oldest first). Time never prunes: an observation
    leaves only when newer ones of its own kind take its place (owner decision 2026-11-11).
    """
    limit = max(THERMAL_OBS_KIND_CAPS[kind], int(held))
    excess = sum(1 for o in observations if thermal_obs_kind(o) == kind) - limit
    if excess <= 0:
        return observations
    out: list[dict] = []
    for o in observations:
        if excess > 0 and thermal_obs_kind(o) == kind:
            excess -= 1
            continue
        out.append(o)
    return out


_AGED_RATE_FIELDS = ("k_active_heat", "k_active_cool", "k_passive")


def aged_rates(observations: list[dict], prior: Any = None) -> dict[str, float]:
    """The three aged rates from these observations (Issues #1512, #1523): weighted medians.

    weight = grade_w x method_w x 0.5 ** (newer / THERMAL_EVIDENCE_HALF_N), where ``newer`` counts the observations
    after this one in the list (the order of arrival) that feed the same rate: an observation yields only to newer
    evidence of its own rate, never to the calendar (owner decision 2026-11-11), so a season with no passive window
    leaves ``k_passive`` exactly where it was and the first fits after it move it gradually, not in one step. Legacy
    heat/cool commits (no ``method`` key) weigh THERMAL_LEGACY_OBS_WEIGHT. ``prior`` (the cache's ``rate_prior``)
    adds one pseudo-observation per field weighing THERMAL_LEGACY_OBS_WEIGHT x its evidence count ``n`` (the
    observations behind the cached value) x its newer-evidence share: for ``k_passive`` the prior's ``keep`` (halved
    per THERMAL_EVIDENCE_HALF_N new passive observations, also those the cap has since let go), for heat/cool the
    same halving per retained observation of that rate stamped after the prior. Only fields with at least one usable
    value are returned, so a caller never sets a rate to None through ageing. vent_window/vent_fan never feed
    ``k_passive``; run-edge HVAC runs carry no ``k_passive``. One definition for the live engine and the backtest's
    as-of rebuild (tools/predict_backtest.py).
    """
    entries: dict[str, list[tuple[float, float, str]]] = {f: [] for f in _AGED_RATE_FIELDS}

    def _num(v: Any) -> TypeGuard[float]:
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    for o in observations:
        mode = o.get("hvac_mode")
        stamp = str(o.get("timestamp") or o.get("date") or "")
        has_method = "method" in o
        if mode in ("heat", "cool"):
            field_name = "k_active_heat" if mode == "heat" else "k_active_cool"
            w = _obs_rate_weight(o, legacy=not has_method)
            if _num(o.get("k_active")):
                entries[field_name].append((float(o["k_active"]), w, stamp))
            if _num(o.get("k_passive")):
                entries["k_passive"].append((float(o["k_passive"]), w, stamp))
        elif mode == "passive" and _num(o.get("k_passive")):
            # Passive fits are the closed-house learner itself (live decay commits, chart_log endpoint/block_ols,
            # duty_balance): full method weight, not the legacy HVAC post-fit.
            entries["k_passive"].append((float(o["k_passive"]), _obs_rate_weight(o, legacy=False), stamp))
    pairs: dict[str, list[tuple[float, float]]] = {
        f: [(v, w * _newer_share(len(lst) - 1 - i)) for i, (v, w, _s) in enumerate(lst)] for f, lst in entries.items()
    }
    if isinstance(prior, dict):
        for f, rec in prior.items():
            if f in pairs and isinstance(rec, dict) and _num(rec.get("value")):
                # The prior carries the evidence behind it: ``n`` observations fed the cached value before the upgrade,
                # so one pseudo-observation weighing 0.25 would let a handful of new fits yank it (it must not jump).
                n = rec.get("n")
                n = float(n) if _num(n) and n > 0 else 1.0
                if f == "k_passive":
                    share = _evidence_keep(rec)
                else:
                    ts = str(rec.get("ts") or "")
                    share = _newer_share(sum(1 for _v, _w, s in entries[f] if ts and s > ts))
                pairs[f].append((float(rec["value"]), THERMAL_LEGACY_OBS_WEIGHT * n * share))
    out: dict[str, float] = {}
    for f, plist in pairs.items():
        med = weighted_median(plist)
        if med is not None:
            out[f] = med
    return out


def estimate_daily_cost(
    heat_minutes: float,
    cool_minutes: float,
    total_minutes: float,
    energy_rate: float | None,
    heat_power_kw: float | None,
    cool_power_kw: float | None,
) -> float | None:
    """Estimated electricity cost of one day's heating and cooling (#1230 R5c, DP-10).

    ``minutes / 60 * power_kw * energy_rate`` per mode, summed. Returns ``None`` (never a guess) when:
    no positive energy rate is set; a mode that ran has no power rating; or the per-mode minutes do not
    account for the day's total runtime (a record from before the per-mode split). Fan-only runtime is not
    costed (its draw is not modelled). A day where nothing ran costs 0.0.
    """
    if not energy_rate or energy_rate <= 0:
        return None
    if heat_minutes + cool_minutes < total_minutes - 1.0:
        return None
    cost = 0.0
    for minutes, power_kw in ((heat_minutes, heat_power_kw), (cool_minutes, cool_power_kw)):
        if minutes <= 0:
            continue
        if not power_kw or power_kw <= 0:
            return None
        cost += minutes / 60.0 * power_kw * energy_rate
    return round(cost, 2)


@dataclass
class DailyRecord:
    """One day's worth of tracked data."""

    date: str
    day_type: str
    trend_direction: str

    # What we recommended
    windows_recommended: bool = False
    window_open_time: str | None = None
    window_close_time: str | None = None
    hvac_mode_recommended: str = ""

    # Physical window state (independent of recommendations)
    windows_physically_opened: bool = False
    window_physical_open_time: str | None = None
    window_physical_close_time: str | None = None

    # What actually happened
    windows_opened: bool = False
    window_open_actual_time: str | None = None
    window_close_actual_time: str | None = None
    hvac_runtime_minutes: float = 0.0
    # #1230 R5c: the same runtime split by mode (heat + cool == hvac_runtime_minutes for new records), so the
    # optional cost estimate can price heating and cooling at their own power ratings.
    hvac_heat_runtime_minutes: float = 0.0
    hvac_cool_runtime_minutes: float = 0.0
    # Issue #1695: the part of hvac_cool_runtime_minutes during which humid overcool would call the house humid
    # (humidity_facts.overcool_humid_from_facts: indoor dew point at or above the trigger, released at 58 F). Counted
    # only from reported cooling (hvac_action), like its parent; never above it. Additive field: a record stored
    # before 0.9.80 reads 0.
    hvac_cool_humid_runtime_minutes: float = 0.0
    # Issue #912: fan_only (thermostat or WHF-driven) runtime tracked separately from
    # true compressor/burner runtime above — never blend the two into a number that
    # implies heat/cool actually ran. Deliberately prefixed "thermostat_" to avoid
    # confusion with automation.py's unrelated WHF fan_runtime_minutes counter.
    thermostat_fan_only_runtime_minutes: float = 0.0
    # Issue #2066: the whole-house fan's minutes, or the blower's without heating or cooling (runtime_today)
    fan_runtime_minutes: float = 0.0
    occupancy_away_minutes: float = 0.0
    occupancy_mode: str = "home"
    door_window_pause_events: int = 0
    door_pause_by_sensor: dict[str, int] = field(default_factory=dict)
    manual_overrides: int = 0
    override_details: list[dict] = field(default_factory=list)

    # Outcomes
    avg_indoor_temp: float | None = None
    comfort_violations_minutes: float = 0.0  # Time outside the target range in effect (#1107)
    estimated_cost: float | None = None

    # User responded to suggestion?
    suggestion_sent: list[str] = field(default_factory=list)
    suggestion_response: str | None = None  # "accepted", "dismissed", "ignored"

    # Thermal observation tracking
    thermal_session_count: int = 0
    thermal_plateau_count: int = 0  # events abandoned by plateau guard (future use)
    peak_hvac_rate_f_per_hour: float | None = None

    # Weather forecast accuracy tracking
    forecast_high_f: float | None = None  # what weather service predicted for today's high
    forecast_low_f: float | None = None  # what weather service predicted for today's low
    observed_high_f: float | None = None  # actual max from outdoor temp history
    observed_low_f: float | None = None  # actual min from outdoor temp history

    # Bedtime setback tracking
    setback_heat_applied_f: float | None = None
    setback_cool_applied_f: float | None = None
    setback_depth_f: float | None = None
    setback_skipped_reason: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DailyRecord:
        """A saved record of today or yesterday, whichever release wrote it (``data`` is not changed).

        A key this release does not know is left out (Issue #2058: ``setback_was_adaptive`` was removed), so the first
        start after an update keeps the day under way. ``suggestion_sent`` was once a string or None: now a list.
        A record without its required fields raises ``TypeError``.
        """
        known = {f.name for f in fields(cls)}
        unknown = sorted(str(k) for k in data if k not in known)
        if unknown:
            _LOGGER.debug("Daily record %s: leaving out unknown keys: %s", data.get("date"), ", ".join(unknown))
        kept = {k: v for k, v in data.items() if k in known}
        sent = kept.get("suggestion_sent")
        if sent is None:
            kept["suggestion_sent"] = []
        elif isinstance(sent, str):
            kept["suggestion_sent"] = [sent]
        return cls(**kept)


@dataclass
class LearningState:
    """Persistent learning state."""

    records: list[dict] = field(default_factory=list)
    # Note: active_suggestions is reserved for future multi-day suggestion state tracking.
    # Currently, suggestion generation is stateless (generate_suggestions() returns fresh pairs
    # on each call) and dismissed_suggestions tracks display history.
    active_suggestions: list[dict] = field(default_factory=list)
    dismissed_suggestions: list[str] = field(default_factory=list)
    settings_history: list[dict] = field(default_factory=list)
    thermal_observations: list[dict] = field(default_factory=list)  # per-kind caps: THERMAL_OBS_KIND_CAPS
    thermal_model_cache: dict | None = None  # EWMA-accumulated k_passive, k_active_heat/cool
    rejection_log: dict = field(default_factory=dict)  # keyed by obs_type; each list capped at 100 entries
    # Restart-cause diagnostics (Issue #403)
    last_shutdown_version: str | None = None
    clean_shutdown: bool = False
    user_initiated_restart: bool = False
    # Issue #1110: which path wrote the clean-shutdown marker — "unload" (config-entry
    # unload/reload, async_shutdown) or "ha_stop" (EVENT_HOMEASSISTANT_STOP). None for
    # state persisted before #1110 (classifier falls back to hass.is_running).
    last_shutdown_kind: str | None = None


class LearningEngine:
    """Tracks patterns and generates adaptive suggestions."""

    def __init__(
        self,
        storage_path: Path,
        entry_id: str = "",
        temp_unit: str = "fahrenheit",
        humid_overcool_enabled: Callable[[], bool] | None = None,
    ) -> None:
        """Initialize the learning engine.

        Args:
            storage_path: Path to the HA config directory for persistent storage.
            entry_id: Owning config entry's entry_id, for multi-zone storage
                scoping (Issue #796). Empty string keeps the legacy unscoped
                path — see `storage_paths.resolve_entry_scoped_path`.
            temp_unit: The user's configured display unit ("fahrenheit"/"celsius"), used only to
                word temperatures in suggestion text (Issue #1048). All stored values stay degF.
            humid_overcool_enabled: reads the live Humid Overcool option (Issue #1695). ``None`` = unknown, and the
                "Turn on Humid Overcool" suggestion is never made (it must never suggest an option that may be on).

        Note: Call load_state() after construction to read persisted data
        from disk.  This is intentionally not done in __init__ because
        the file I/O is blocking and must be run via
        hass.async_add_executor_job from an async context.
        """
        self._storage_dir = storage_path
        self._entry_id = entry_id
        self._temp_unit = temp_unit
        self._humid_overcool_enabled = humid_overcool_enabled
        self._db_path = resolve_entry_scoped_path(storage_path, LEARNING_DB_FILE, entry_id)
        self._state = LearningState()
        self._last_suggestion_keys: list[str] = []
        self._last_suggestion_msgs: list[i18n.Msg] = []

    def _zone_log_id(self) -> str:
        """Zone identifier for log lines (the config entry id; ``-`` for the legacy unscoped engine)."""
        return getattr(self, "_entry_id", "") or "-"

    def load_state(self) -> None:
        """Load learning state from disk (blocking I/O — run via executor)."""
        migrate_legacy_storage_file(self._storage_dir, LEARNING_DB_FILE, self._entry_id)
        if self._db_path.exists():
            try:
                data = store_json.loads(self._db_path.read_bytes())
                if not isinstance(data, dict):
                    _LOGGER.warning("Learning state is not a JSON object, starting fresh")
                    self._state = LearningState()
                    return
                _LOGGER.debug(
                    "Loaded learning state — %d records",
                    len(data.get("records", [])),
                )
                data.pop("pending_thermal_event", None)  # v2 field removed in Issue #133
                # Issue #1437: retired (nothing wrote it since Issue #133; in-flight observations are not
                # recovered across a restart, by design). Dropped silently: not an unknown newer-release key.
                data.pop("pending_observations", None)
                # Forward compatibility: a file written by a newer release may hold keys this one does not know.
                # Ignore them (the known fields load intact) instead of raising and resetting the whole history.
                known = {f.name for f in fields(LearningState)}
                unknown = sorted(k for k in data if k not in known)
                if unknown:
                    # Visible at INFO (once per load): the next save drops these keys for good. A file with no known
                    # key at all is not a learning file (e.g. another file written over it): WARNING, it loads empty.
                    has_known = any(k in known for k in data)
                    _LOGGER.log(
                        logging.INFO if has_known else logging.WARNING,
                        "Learning state: ignoring unknown keys from a newer release: %s%s",
                        ", ".join(unknown),
                        "" if has_known else " (no known field present: loading an empty learning state)",
                    )
                    data = {k: v for k, v in data.items() if k in known}
                self._state = LearningState(**data)
                # Validate all list fields — corrupted JSON may have wrong types
                for field_name in (
                    "records",
                    "active_suggestions",
                    "dismissed_suggestions",
                    "settings_history",
                    "thermal_observations",
                ):
                    if not isinstance(getattr(self._state, field_name, None), list):
                        _LOGGER.warning(
                            "Learning state field %r is not a list (got %r), resetting to empty",
                            field_name,
                            type(getattr(self._state, field_name, None)).__name__,
                        )
                        setattr(self._state, field_name, [])
                # Validate thermal_observations entries are dicts
                self._state.thermal_observations = [
                    obs for obs in self._state.thermal_observations if isinstance(obs, dict)
                ]
                # Validate dict|None fields
                for field_name in ("thermal_model_cache",):
                    val = getattr(self._state, field_name, None)
                    if val is not None and not isinstance(val, dict):
                        _LOGGER.warning(
                            "Learning state field %r has unexpected type %r, resetting to None",
                            field_name,
                            type(val).__name__,
                        )
                        setattr(self._state, field_name, None)
                # Issue #1234: the swing DEFINITION changed (half the temperature rise per run ->
                # the thermostat's own hysteresis). Null values learned under the old one so they
                # re-learn; they fall back to THERMAL_SWING_DEFAULT_F meanwhile.
                _cache_mig = self._state.thermal_model_cache
                if isinstance(_cache_mig, dict) and reset_swing_cache(_cache_mig):
                    _LOGGER.info(
                        "Thermal model cache: swing values from the retired definition reset (Issue #1234); "
                        "they re-learn from real heat/cool start points"
                    )
                # Issue #1477: recompute the stored swing from the retained samples with the current estimator
                # (finest-resolution samples, rounded up to the next half degree F), so a value stored by an
                # older estimator is right from the first cycle after the update.
                if isinstance(_cache_mig, dict):
                    _before_swing = {m: _cache_mig.get(f"swing_{m}_f") for m in ("heat", "cool")}
                    for _mode in refresh_swing_cache(_cache_mig):
                        _LOGGER.info(
                            "Thermal model cache: %s swing recomputed %s -> %s F (raw median %s F; Issue #1477)",
                            _mode,
                            _before_swing[_mode],
                            _cache_mig.get(f"swing_{_mode}_f"),
                            _cache_mig.get(f"swing_{_mode}_raw_f"),
                        )
                # Issue #1277: confidence grades are computed live from the counts; the stored copies were
                # never refreshed and misled the diagnostic tools, so drop them.
                if isinstance(_cache_mig, dict) and drop_stored_grades(_cache_mig):
                    _LOGGER.debug("Thermal model cache: dropped stale stored confidence grades (Issue #1277)")
                # Issue #1524: the primary solar phase offset's share against the AC-duty secondary, set once.
                if isinstance(_cache_mig, dict) and migrate_solar_phase_keep(_cache_mig, dt_util.now().date()):
                    _LOGGER.info(
                        "Solar phase offset: primary share set to %s (Issue #1524: it now gives way only to newer "
                        "AC-duty evidence)",
                        _cache_mig.get("solar_phase_offset_keep"),
                    )
                # Issue #1476: undo repeated chart_log fits of one window.
                self._drop_duplicate_chart_log_fits()
                # Issue #1512: keep the cached rates as an ageing prior, then age them against retained observations.
                self._ensure_rate_prior()
                self._recompute_aged_rates()
                # Validate rejection_log is a dict; apply per-obs-type cap on load
                # cast Any: loaded JSON may hold any type, which the dataclass annotations cannot say
                if not isinstance(cast("Any", self._state.rejection_log), dict):
                    self._state.rejection_log = {}
                else:
                    for _obs_type, _entries in list(self._state.rejection_log.items()):
                        if not isinstance(_entries, list):
                            self._state.rejection_log[_obs_type] = []
                        elif len(_entries) > 100:
                            self._state.rejection_log[_obs_type] = _entries[-100:]
                # Validate restart-cause diagnostics fields (Issue #403)
                if not isinstance(self._state.last_shutdown_version, str):
                    self._state.last_shutdown_version = None
                if not isinstance(cast("Any", self._state.clean_shutdown), bool):
                    self._state.clean_shutdown = False
                if not isinstance(cast("Any", self._state.user_initiated_restart), bool):
                    self._state.user_initiated_restart = False
                if self._state.last_shutdown_kind not in SHUTDOWN_KINDS:
                    self._state.last_shutdown_kind = None
                return
            except (json.JSONDecodeError, TypeError) as err:
                _LOGGER.warning("Failed to load learning state, starting fresh: %s", err)
        self._state = LearningState()

    def save_state(self) -> None:
        """Persist learning state to disk (blocking I/O — run via executor).

        Issue #493: uses tempfile.mkstemp() for a unique per-call temp filename,
        mirroring state.py's save() — a fixed, shared ".tmp" path let concurrent
        calls (9 call sites in coordinator.py, one of them fire-and-forget from
        ObservationsLive.abandon) race on os.replace(), raising ENOENT for whichever
        call lost the race.
        """
        try:
            # lossless: the stdlib encoding (NaN tokens, ASCII escapes) one top-level entry per line (Issue #1730)
            serialized = store_json.dumps(asdict(self._state), lossless=True)
        except (TypeError, ValueError) as err:
            _LOGGER.error("Failed to serialize learning state: %s", err)
            return

        tmp_fd, tmp_path_str = tempfile.mkstemp(
            dir=self._db_path.parent,
            prefix=f"{self._db_path.stem}_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(tmp_fd, "wb") as f:
                f.write(serialized)
            os.replace(tmp_path_str, self._db_path)
            if sys.platform != "win32":
                os.chmod(self._db_path, 0o600)
            _LOGGER.debug("Saved learning state — %d records", len(self._state.records))
        except OSError as err:
            _LOGGER.error("Failed to save learning state: %s", err)
            with contextlib.suppress(OSError):
                os.unlink(tmp_path_str)

    def record_day(self, record: DailyRecord) -> None:
        """Record a day's data for learning.

        Args:
            record: The day's tracking data.
        """
        self._state.records.append(asdict(record))

        # Keep a rolling window (90 days)
        pre_trim_count = len(self._state.records)
        cutoff = (datetime.now().date() - timedelta(days=90)).isoformat()
        self._state.records = [r for r in self._state.records if r.get("date", "") >= cutoff]
        trimmed = pre_trim_count - len(self._state.records)
        if trimmed > 0:
            _LOGGER.debug("Trimmed %d records older than 90 days", trimmed)

        # Hard cap — daily records should not exceed 2 years even with dense data
        if len(self._state.records) > MAX_DAILY_RECORDS:
            self._state.records = self._state.records[-MAX_DAILY_RECORDS:]

        _LOGGER.debug(
            "Recorded day — date=%s, type=%s, records=%d",
            record.date,
            record.day_type,
            len(self._state.records),
        )

    def record_thermal_observation(self, obs: dict) -> bool:
        """Record a thermal observation and update the EWMA thermal model cache.

        obs must be a dict representation of a committed ThermalObservation (v2).
        Keeps at most this kind's share of THERMAL_OBS_CAP (``THERMAL_OBS_KIND_CAPS``; Issue #1523): when the kind
        is full, its own oldest observation leaves. Nothing leaves with time and no kind evicts another.
        Also updates thermal_model_cache via EWMA using obs.confidence_grade.

        Returns False (nothing recorded) for an invalid obs or a chart_log fit of a window that is
        already recorded (Issue #1476): the chart_log fits re-run on the newest window every time a
        passive stretch ends, so the same night used to be committed over and over.
        """
        if not isinstance(obs, dict) or "date" not in obs:
            return False
        if any(_same_chart_log_fit(obs, o) for o in self._state.thermal_observations):
            _LOGGER.debug(
                "chart_log %s fit of an already-recorded window skipped (Issue #1476): k=%s",
                obs.get("hvac_mode"),
                obs.get("k_passive"),
            )
            return False
        # Issue #1523: only this kind's own oldest observation can make room for it (one in, one out), so a kind that
        # has gone quiet (no passive window all summer) keeps its observations however long the gap.
        kind = thermal_obs_kind(obs)
        held = sum(1 for o in self._state.thermal_observations if thermal_obs_kind(o) == kind)
        self._state.thermal_observations.append(obs)
        self._state.thermal_observations = trim_thermal_observations(self._state.thermal_observations, kind, held)

        # Update EWMA cache (swing/solar/vent/counts), then re-derive the three aged rates (Issue #1512)
        self._update_thermal_model_cache(obs)
        self._recompute_aged_rates()
        return True

    # ------------------------------------------------------------------
    # Issue #1512: ageing of k_active_heat / k_active_cool / k_passive
    # ------------------------------------------------------------------
    _AGED_RATE_FIELDS = _AGED_RATE_FIELDS

    def _ensure_rate_prior(self) -> None:
        """Store the current cached rates once as the ageing prior (an upgrade never jumps or falls to defaults).

        Only when the cache has no ``rate_prior`` key yet; the prior is then one legacy-weight pseudo-observation
        per field, aged from the stamp stored here.
        """
        cache = self._state.thermal_model_cache
        if not isinstance(cache, dict) or "rate_prior" in cache:
            return
        now_iso = dt_util.now().isoformat()

        def _cnt(key: str) -> int:
            v = cache.get(key)
            return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0

        # Evidence behind each cached value: every passive, heat and cool observation fed the old k_passive EWMA.
        evidence = {
            "k_active_heat": _cnt("observation_count_heat"),
            "k_active_cool": _cnt("observation_count_cool"),
            "k_passive": _cnt("observation_count_passive")
            + _cnt("observation_count_heat")
            + _cnt("observation_count_cool"),
        }
        cache["rate_prior"] = {
            f: {"value": cache[f], "ts": now_iso, "n": max(1, evidence[f])}
            for f in self._AGED_RATE_FIELDS
            if isinstance(cache.get(f), (int, float)) and not isinstance(cache.get(f), bool)
        }
        _LOGGER.info(
            "Thermal rate prior stored (Issue #1512): %s",
            ", ".join(f"{f}={r['value']} (n={r['n']})" for f, r in cache["rate_prior"].items()) or "no cached rates",
        )

    def _recompute_aged_rates(self) -> None:
        """Recompute the three rates as weighted medians of the retained observations (Issues #1512, #1523).

        weight = grade_w x method_w x 0.5 ** (newer observations of the same rate / THERMAL_EVIDENCE_HALF_N)
        (``aged_rates``; no clock); legacy heat/cool commits (no ``method`` key) weigh THERMAL_LEGACY_OBS_WEIGHT.
        The ``rate_prior`` pseudo-observations take part, so a field with no usable observation keeps its value
        (never falls to None through ageing). vent_window/vent_fan observations never feed ``k_passive``; run-edge
        HVAC runs carry no ``k_passive`` so they never do either.
        """
        cache = self._state.thermal_model_cache
        if not isinstance(cache, dict):
            if not self._state.thermal_observations:
                return
            cache = _new_thermal_cache()
            self._state.thermal_model_cache = cache
        self._ensure_rate_prior()
        before = {f: cache.get(f) for f in self._AGED_RATE_FIELDS}
        rates = aged_rates(self._state.thermal_observations, cache.get("rate_prior"))
        # Issue #1512: a rate the pooled cycle model applied (v3-primary zone) is that fit's own q, not an aged median
        # of the retired run-edge observations: ageing must not pull it back to them. A fit held after its cycles
        # left the pool (sensor swap; verifier finding 4) stays the rate until new cycles displace it.
        for _mode, _field in (("heat", "k_active_heat"), ("cool", "k_active_cool")):
            _fit = cache.get(f"cycle_fit_{_mode}")
            if isinstance(_fit, dict) and _fit.get("applied"):
                rates.pop(_field, None)
            else:
                held_rate = self._held_rate(cache, _mode, rates.get(_field))
                if held_rate is not None:
                    rates[_field] = held_rate
        cache.update(rates)
        for f, new in rates.items():
            old = before.get(f)
            moved = (
                isinstance(old, (int, float))
                and not isinstance(old, bool)
                and old != 0
                and abs(new - old) / abs(old) > 0.05
            )
            if moved:
                _LOGGER.info("Thermal rate %s aged: %.4f -> %.4f (more than 5%% change)", f, old, new)
            elif old != new:
                _LOGGER.debug("Thermal rate %s aged: %s -> %.4f", f, old, new)

    def apply_cycle_fit(self, mode: str, result: dict, primary_is_v3: bool) -> bool:
        """Store one pooled cycle-model fit (``cycle_model.fit_cycles``) and, on a v3-primary zone, apply it (#1512).

        Always: ``thermal_model_cache["cycle_fit_heat"|"cycle_fit_cool"]`` = the fit's outputs + ``fitted_at`` +
        ``applied`` + ``t_seen`` (+ ``held``, below). ``observation_count_heat|cool`` is NOT touched (Issue #1512
        verifier finding 2: it was overwritten with ``ne``, so a home with high confidence fell to none/low on its
        first post-upgrade cycles); the confidence and the reported counts read the evidence the rate carries instead
        (``thermal_confidence.hvac_evidence_count``: the legacy count carried at upgrade times its ``keep`` share,
        plus the cycles).

        v3 primary and at least one eligible cycle (grade above ``none``): also ``k_active_heat|cool`` := the cycle
        model's ``q`` (``heating_rate_f_per_hour`` / ``cooling_rate_f_per_hour`` derive from it in
        ``get_thermal_model``). On a v4 zone ``k_active_*`` keep their aged values (v4 drives the decisions; the fit
        is shown beside it). The HVAC confidence reads the fit's grade on both (``grade_hvac_confidence``).
        ``k_passive`` is never touched: the decisions' leak rate stays the closed-house fit, the model's own ``k`` is
        stored as ``k_p_cycle`` for display only. Returns True when ``k_active_*`` was written.

        Evidence displacement (owner decision 2026-11-11, "Fade only on new evidence"): the eligible cycles newer
        than ``t_seen`` (the newest eligible cycle any earlier fit saw) are the new evidence. Each of them lowers the
        ``keep`` share of the evidence carried into this fit's prior: the legacy ``rate_prior`` entry of the mode and
        a held fit, halved every THERMAL_EVIDENCE_HALF_N new cycles, or every THERMAL_EVIDENCE_HALF_N_CONTRADICT when
        the fit contradicts the prior it was weighed against (``fit_agrees_with_prior``; only the record that WAS
        that prior is judged contradicted). No new eligible cycle changes no share, however much time passed.

        Held fit (verifier finding 4): when the previous fit had eligible cycles and this one has none, or this one
        is on another sensor (the pool is the newest sensor's cycles), or its newest eligible cycle is not in this
        pool any more (the first cycle after a season longer than the store's retention, which counts back from the
        newest cycle, so the old ones left with it), the previous fit is kept as ``held`` with
        ``keep`` 1.0: it is the prior of the new sensor's fits (``cycle_model.prior_from_cache``) and, on a v3 zone
        while no new fit is usable, the rate stays at its q (``_held_rate``), never snapping back to the legacy
        value. It is dropped only when new cycles have displaced it below THERMAL_EVIDENCE_MIN_KEEP.
        """
        if mode not in ("heat", "cool") or not isinstance(result, dict):
            return False
        cache = self._state.thermal_model_cache
        if not isinstance(cache, dict):
            cache = _new_thermal_cache()
            self._state.thermal_model_cache = cache
        self._ensure_rate_prior()  # the evidence carried at upgrade must exist before the counts are rewritten

        def _num(v: Any) -> TypeGuard[float]:
            return isinstance(v, (int, float)) and not isinstance(v, bool)

        q = result.get("q")
        ne = result.get("ne")
        usable = _num(q) and _num(ne) and ne > 0 and result.get("grade", "none") != "none"
        applied = bool(primary_is_v3 and usable)
        now = dt_util.now()
        field_name = "k_active_heat" if mode == "heat" else "k_active_cool"
        prev = cache.get(f"cycle_fit_{mode}")
        if not isinstance(prev, dict):
            prev = {}
        held = prev.get("held") if isinstance(prev.get("held"), dict) else None
        prev_usable = _num(prev.get("ne")) and prev["ne"] > 0 and _num(prev.get("q"))
        t_elig = [t for t in (result.get("t_eligible") or []) if _num(t)]
        # Upgrade continuity (Issue #1512 reopened): a fit stored by an older cycle model stays exactly as it is
        # until a NEW eligible cycle arrives. The startup refit after an upgrade re-reads the same stored cycles with
        # the new model; that is not new evidence, so nothing the decisions use (rate, grade, confidence) moves on
        # day one. The first new cycle brings the new model's fit, as any new evidence does.
        _t_seen0 = prev.get("t_seen", prev.get("t_last"))
        _has_new = any(not _num(_t_seen0) or t > _t_seen0 for t in t_elig)
        _prev_v = prev.get("model_version")
        if (
            prev_usable
            and not _has_new
            and (not _num(_prev_v) or _prev_v < CYCLE_MODEL_VERSION)
            and result.get("entity") == prev.get("entity")
        ):
            _LOGGER.debug(
                "Cycle model %s: fit of an older model kept until a new eligible cycle arrives (v%s -> v%s)",
                mode,
                _prev_v,
                CYCLE_MODEL_VERSION,
            )
            return False
        # The previous fit's cycles are gone from this pool: a sensor swap, or the first cycle after a season so long
        # that the store let the old ones go (it keeps CYCLE_RETENTION_DAYS back from the newest cycle). The prior
        # of this fit was then the previous fit itself (``cycle_model.held_candidate``); keep it as held.
        # (Not when a full pool of newer cycles pushed them out: newer evidence then replaced them outright.)
        # Issue #1512 final verification: "gone" means none of the cycles it was fitted on (t_first .. t_last) is in
        # this fit. A crash loses at most the newest few cycles (the learning file is saved after every refit, the
        # cycle file periodically); the survivors are in this fit, so this is a normal refit: no hold, nothing counted
        # twice (the lost cycles' share of the evidence went with them, t_seen keeps the survivors from counting
        # as new). It used to test the newest cycle only, so a crash held the fit and double-counted the survivors.
        prev_lo = float(prev["t_first"]) if _num(prev.get("t_first")) else -math.inf
        prev_gone = not _num(prev.get("t_last")) or (
            not any(prev_lo - 1.0 <= t <= prev["t_last"] + 1.0 for t in t_elig)
            and not (len(t_elig) >= CYCLE_MAX_CYCLES and min(t_elig) > prev["t_last"])
        )
        if prev_usable and (not usable or result.get("entity") != prev.get("entity") or prev_gone):
            held = {k: prev.get(k) for k in _HELD_KEYS}
            held["at"] = prev.get("fitted_at")
            held["keep"] = 1.0
            _LOGGER.info(
                "Cycle model %s: the cycles behind the last fit are not in the pool any more (sensor %s -> %s); "
                "its q=%s is held and yields only as new cycles arrive",
                mode,
                prev.get("entity"),
                result.get("entity"),
                prev.get("q"),
            )
        # The new evidence: eligible cycles newer than any an earlier fit saw.
        t_seen = prev.get("t_seen", prev.get("t_last"))
        t_new = [t for t in t_elig if not _num(t_seen) or t > t_seen]
        if t_new:
            contradicts = usable and not _fit_agrees_with_prior(result)
            from_held = result.get("prior_source") == "held"
            rp = cache.get("rate_prior")
            legacy = rp.get(field_name) if isinstance(rp, dict) else None
            # Issue #1512 reopened (owner 2026-11-12): new evidence is counted by its INFORMATION, in reference
            # cycles (a 10-minute run counts about 1, a long accurate run more but at most CYCLE_INFO_MAX, a short
            # pulse a fraction); a fixed unit, the same for the legacy record and a held fit. Without information
            # (an older result) each new cycle counts 1.
            n_new_legacy = _new_information(result, t_new)
            if isinstance(legacy, dict):
                legacy["keep"] = round(
                    _displaced_keep(_evidence_keep(legacy), n_new_legacy, contradicts and not from_held), 6
                )
            if held is not None:
                held = dict(held)
                n_new_held = _new_information(result, t_new)
                held["keep"] = round(_displaced_keep(_evidence_keep(held), n_new_held, contradicts and from_held), 6)
                if held["keep"] < HELD_MIN_KEEP:
                    held = None  # displaced by the new sensor's cycles
            t_seen = max([t for t in (t_seen, *t_new) if _num(t)])
        rec = {k: result.get(k) for k in CYCLE_FIT_KEYS}
        rec["fitted_at"] = now.isoformat()
        rec["applied"] = applied
        rec["t_seen"] = t_seen if _num(t_seen) else None
        if held is not None:
            rec["held"] = held
        cache[f"cycle_fit_{mode}"] = rec
        if applied:
            cache[field_name] = round(float(cast("float", q)), 4)  # narrowing: applied => usable => q is a number
        elif primary_is_v3:
            held_rate = self._held_rate(cache, mode, None)
            if held_rate is not None:
                cache[field_name] = held_rate
        return applied

    @staticmethod
    def _held_rate(cache: dict, mode: str, aged: float | None) -> float | None:
        """The rate of a held applied fit while no new fit is usable: ``keep * held_q + (1 - keep) * aged``.

        ``keep`` is the share of its evidence newer cycles left it (1.0 when it was held), so the rate equals the held
        q the moment it is held and stays there through any quiet period (nothing snaps, nothing fades with time);
        ``aged`` (or the legacy value) takes over only as far as new cycles displaced it. None when there is no
        held applied fit."""
        fit = cache.get(f"cycle_fit_{mode}")
        held = fit.get("held") if isinstance(fit, dict) else None
        if not isinstance(held, dict) or not held.get("applied"):
            return None
        keep = _evidence_keep(held)
        q = held.get("q")
        if keep < HELD_MIN_KEEP or not isinstance(q, (int, float)) or isinstance(q, bool):
            return None
        field_name = "k_active_heat" if mode == "heat" else "k_active_cool"
        base = aged
        if not isinstance(base, (int, float)) or isinstance(base, bool):
            rp = cache.get("rate_prior")
            rec = rp.get(field_name) if isinstance(rp, dict) else None
            base = rec.get("value") if isinstance(rec, dict) else None
        if not isinstance(base, (int, float)) or isinstance(base, bool):
            return round(float(q), 4)
        return round(keep * float(q) + (1.0 - keep) * float(base), 4)

    def reset_vent_rates(self) -> int:
        """Forget the windows-only and fan rates and the fits behind them, for a one-time re-learn (Issue #1505).

        Returns how many vent fits were dropped. ``k_solar`` keeps any two-param update those fits made: it is
        learned from every regime and the re-learn's own fits update it again.
        """
        before = len(self._state.thermal_observations)
        self._state.thermal_observations = [
            o for o in self._state.thermal_observations if o.get("hvac_mode") not in ("vent_window", "vent_fan")
        ]
        cache = self._state.thermal_model_cache
        if isinstance(cache, dict):
            for key in ("k_vent_window", "k_vent_fan"):
                cache[key] = None
            for key in ("observation_count_vent_window", "observation_count_vent_fan"):
                cache[key] = 0
        return before - len(self._state.thermal_observations)

    def seed_vent_rates_from_fits(self) -> None:
        """After the Issue #1505 re-learn: each vent rate = the median of its fits, count = how many.

        The EWMA initialises on its FIRST fit and moves 5-15 % a fit after that, so a batch replayed from empty is
        mostly its first window (Zone 1: EWMA -0.147/h from a -0.167 first fit, median of the 30 fits -0.108/h). The
        median is the batch's own central value; later fits update it through the normal EWMA.
        """
        cache = self._state.thermal_model_cache
        if not isinstance(cache, dict):
            return
        for mode, field_name, count_field in (
            ("vent_window", "k_vent_window", "observation_count_vent_window"),
            ("vent_fan", "k_vent_fan", "observation_count_vent_fan"),
        ):
            ks = sorted(
                float(o["k_passive"])
                for o in self._state.thermal_observations
                if o.get("hvac_mode") == mode and isinstance(o.get("k_passive"), (int, float))
            )
            if ks:
                mid = len(ks) // 2
                cache[field_name] = ks[mid] if len(ks) % 2 else (ks[mid - 1] + ks[mid]) / 2.0
                cache[count_field] = len(ks)

    def _drop_duplicate_chart_log_fits(self) -> None:
        """Remove repeated chart_log fits of one window and undo their pull on the cache (Issue #1476).

        Before #1476 the newest passive window was re-committed every time a passive stretch ended
        (and at every restart), so one night could sit in the observation list 20+ times. That dragged
        the EWMA ``k_passive`` onto that night, inflated the observation counts, and pushed real
        observations out of the 200-entry cap. Idempotent: a list with no repeats is left untouched.

        ``k_passive`` is rebuilt by replaying the de-duplicated envelope observations only when replaying
        the list as stored reproduces the stored value (the list then explains the cache, so the
        de-duplicated replay is what the cache would hold without the repeats). Otherwise it is left
        alone. Vent rates keep their stored values (older history outside the list still weighs on them);
        only their counts are corrected.
        """
        obs_list = self._state.thermal_observations
        kept: list[dict] = []
        dropped: dict[str, int] = {}
        for o in obs_list:
            if any(_same_chart_log_fit(o, k) for k in kept):
                mode = str(o.get("hvac_mode"))
                dropped[mode] = dropped.get(mode, 0) + 1
                continue
            kept.append(o)
        if not dropped:
            return
        self._state.thermal_observations = kept
        cache = self._state.thermal_model_cache
        if not isinstance(cache, dict):
            return
        for mode, count_field in (
            ("passive", "observation_count_passive"),
            ("vent_window", "observation_count_vent_window"),
            ("vent_fan", "observation_count_vent_fan"),
        ):
            n = dropped.get(mode, 0)
            if n and isinstance(cache.get(count_field), int):
                cache[count_field] = max(0, cache[count_field] - n)
        old_k = cache.get("k_passive")
        rebuilt = None
        if any(m not in _VENTILATED_MODES for m in dropped) and isinstance(old_k, (int, float)):
            as_stored = _replay_envelope_k_passive(obs_list)
            if as_stored is not None and abs(as_stored - old_k) <= 0.02 * abs(old_k):
                rebuilt = _replay_envelope_k_passive(kept)
                if rebuilt is not None:
                    cache["k_passive"] = rebuilt
        _LOGGER.info(
            "Thermal observations: removed %d repeated chart_log fits %s (Issue #1476); k_passive %s",
            sum(dropped.values()),
            dropped,
            f"{old_k:.4f} -> {rebuilt:.4f}" if rebuilt is not None else "kept",
        )

    def _update_thermal_model_cache(self, obs: dict) -> None:
        """Apply one observation to the EWMA thermal model cache."""
        grade = obs.get("confidence_grade", "low")
        alpha_map = {"high": 0.3, "medium": 0.15, "low": 0.05}
        alpha = alpha_map.get(grade, 0.05)

        cache = self._state.thermal_model_cache
        if cache is None:
            cache = _new_thermal_cache()
        elif ("k_vent" in cache or "observation_count_fan_only" in cache) and not getattr(
            self, "_logged_legacy_k_vent_present", False
        ):
            # Issue #587: old-format persisted cache (pre-retirement) — present but
            # ignored going forward (k_vent's sole ODE consumer was always called with
            # ventilation_active=False, so it never affected a live prediction). Logged
            # once per process so the upgrade is visible in logs rather than silently
            # invisible via tolerant .get() calls elsewhere.
            _LOGGER.info(
                "Thermal model cache: legacy k_vent/observation_count_fan_only key(s) "
                "found on state load — present but ignored (Issue #587)"
            )
            self._logged_legacy_k_vent_present = True

        k_p = obs.get("k_passive")
        mode = obs.get("hvac_mode")

        # k_passive tracks envelope-only decay — vent_window/vent_fan observations must
        # NOT write here. vent_window k_p reflects window-open heat transfer (→
        # k_vent_window); vent_fan k_p reflects window-open+fan-driven heat transfer (→
        # k_vent_fan). Mixing either into k_passive would bias the envelope rate used for
        # bedtime-setback predictions. (Issue #587: fan_only_decay/"fan_only" retired —
        # it used to write k_vent, a separate now-removed cache field.)
        _envelope_modes = mode not in _VENTILATED_MODES  # Issue #1914: the ventilator's modes too
        # Issue #1512: k_passive / k_active_heat / k_active_cool are no longer EWMA-blended here; they are
        # recomputed as aged weighted medians of the retained observations (_recompute_aged_rates).

        # Update avg_r_squared_passive (simple EWMA) — same guard as k_passive.
        # Vent-split R² reflects fit quality of a different physical regime and must
        # not contaminate the envelope-fit confidence metric.
        r2_p = obs.get("r_squared_passive")
        if r2_p is not None and _envelope_modes:
            _ewma_update_field(cache, "avg_r_squared_passive", r2_p, alpha)
        k_a = obs.get("k_active")
        if mode == "heat" and k_a is not None:
            cache["observation_count_heat"] = cache.get("observation_count_heat", 0) + 1
        elif mode == "cool" and k_a is not None:
            cache["observation_count_cool"] = cache.get("observation_count_cool", 0) + 1
        elif mode == "passive":
            cache["observation_count_passive"] = cache.get("observation_count_passive", 0) + 1
            # Owner decision 2026-11-11: the pre-upgrade evidence behind k_passive yields to each new passive
            # observation (a single noisy fit: always the agreeing rate), never to time alone.
            _rp = cache.get("rate_prior")
            _prior = _rp.get("k_passive") if isinstance(_rp, dict) else None
            if isinstance(_prior, dict):
                _prior["keep"] = round(_displaced_keep(_evidence_keep(_prior), 1, False), 6)
        elif mode in ("vent_window", "vent_fan"):
            # Issue #587: one DRY'd branch resolving the target field/count names once,
            # rather than two near-duplicate branches (the same drift risk 2.2/2.3's
            # trigger/abort split avoids) — see _VENT_SPLIT_TYPES' rationale.
            _field = "k_vent_window" if mode == "vent_window" else "k_vent_fan"
            _count_field = "observation_count_vent_window" if mode == "vent_window" else "observation_count_vent_fan"
            _was_unset = cache.get(_field) is None
            if k_p is not None:
                _ewma_update_field(cache, _field, k_p, alpha)
                if _was_unset:
                    _LOGGER.info(
                        "%s: first observation committed (Issue #587) k=%.4f",
                        _field,
                        k_p,
                    )
            _apply_two_param_solar_update(cache, obs, grade)
            cache[_count_field] = cache.get(_count_field, 0) + 1
        elif mode in _MECH_VENT_FIELD:
            # Issue #1914: the ventilator's own rate, EWMA like the window rate (its count is the retained observations)
            _field = _MECH_VENT_FIELD[mode]
            if k_p is not None:
                _was_unset = cache.get(_field) is None
                _ewma_update_field(cache, _field, k_p, alpha)
                if _was_unset:
                    _LOGGER.info("%s: first observation committed (Issue #1914) k=%.4f", _field, k_p)
            _apply_two_param_solar_update(cache, obs, grade)
        elif mode == "solar":
            k_solar = obs.get("k_solar")
            if k_solar is not None:
                if cache.get("k_solar") is None:
                    cache["k_solar"] = k_solar
                else:
                    cache["k_solar"] = (1.0 - alpha) * cache["k_solar"] + alpha * k_solar
            cache["observation_count_solar"] = cache.get("observation_count_solar", 0) + 1

        # Issue #1234: swing is NOT derived from k-fit observations any more. It is the thermostat's
        # own hysteresis, sampled at each real on-transition (record_swing_sample), so a rejected
        # k fit no longer drops it and a legacy ``swing_f`` on an old observation is ignored.

        cache["last_observation_date"] = obs.get("date")
        self._state.thermal_model_cache = cache

    def record_swing_sample(self, mode: str, sample: dict) -> None:
        """Fold one accepted swing sample (``swing.evaluate_swing_cycle``) into the cache.

        The thermostat's own hysteresis is sampled at the real on-transition, independent of
        whether the cycle's k_active fit later commits (Issue #1234). In-memory only; the caller
        persists via ``save_state``.
        """
        if mode not in ("heat", "cool") or not isinstance(sample, dict) or "ts" not in sample:
            return
        cache = self._state.thermal_model_cache
        if cache is None:
            cache = _new_thermal_cache()
            self._state.thermal_model_cache = cache
        apply_swing_samples(cache, mode, [sample])

    def _swing_cache(self) -> dict:
        cache = self._state.thermal_model_cache
        if cache is None:
            cache = _new_thermal_cache()
            self._state.thermal_model_cache = cache
        return cache

    def record_swing_audit(self, mode: str, record: dict) -> None:
        """Keep the inputs and verdict of one judged cycle, accepted or rejected (Issue #1233).

        Bounded per mode (``THERMAL_SWING_AUDIT_CAP``); the per-reason reject counters are
        cumulative. In-memory only - the caller persists via ``save_state``.
        """
        if mode not in ("heat", "cool") or not isinstance(record, dict):
            return
        record_swing_audit(self._swing_cache(), mode, record)

    def record_coast_sample(self, mode: str, sample: dict) -> None:
        """Fold one closed coast window (peak after heat-off / trough after cool-off) into the cache.

        Stored apart from the swing (``coast_{mode}_*``): the swing is the on-point hysteresis and
        must never absorb what happens after the equipment stops (Issue #1233).
        """
        if mode not in ("heat", "cool") or not isinstance(sample, dict) or "ts" not in sample:
            return
        apply_coast_samples(self._swing_cache(), mode, [sample])

    def update_solar_phase_offset(self, observed_h: float, alpha: float, window_end: str | None = None) -> bool:
        """EWMA update for solar_phase_offset_h from a phase observation.

        Args:
            observed_h: Observed solar peak offset in hours (raw, will be clamped).
            alpha: EWMA smoothing factor (use THERMAL_SOLAR_PHASE_ALPHA = 0.10).
            window_end: ISO timestamp of the window's last row. A window ending no later than the last one applied
                is already counted (the daily re-fit scans the last two days) and is skipped (Issue #1524).

        A new primary observation is new evidence for the primary: its share against the AC-duty secondary
        (``solar_phase_offset_keep``) moves back toward 1.0 the same way the AC-duty days moved it away (symmetric,
        Issue #1512 final verification): the secondary's share ``1 - keep`` halves per THERMAL_EVIDENCE_HALF_N
        windows, or per THERMAL_EVIDENCE_HALF_N_CONTRADICT when the window is THERMAL_SOLAR_PHASE_CONTRADICT_H or more
        from the secondary. (It used to return to 1.0 at once, so the expected solar peak could jump back by up to
        about 1.5 h in a day.) Returns False when the window was already counted.
        """
        from datetime import date as _date

        from .const import (
            THERMAL_SOLAR_PHASE_CONTRADICT_H,
            THERMAL_SOLAR_PHASE_OFFSET_MAX,
            THERMAL_SOLAR_PHASE_OFFSET_MIN,
        )

        cache = self._state.thermal_model_cache
        if cache is None:
            cache = _new_thermal_cache()
        last_end = cache.get("solar_phase_offset_last_window_end")
        if window_end and isinstance(last_end, str) and str(window_end) <= last_end:
            return False

        obs_clamped = max(
            float(THERMAL_SOLAR_PHASE_OFFSET_MIN),
            min(float(THERMAL_SOLAR_PHASE_OFFSET_MAX), float(observed_h)),
        )

        current = cache.get("solar_phase_offset_h")
        new_val = obs_clamped if current is None else (1.0 - alpha) * float(current) + alpha * obs_clamped

        cache["solar_phase_offset_h"] = new_val
        cache["solar_phase_offset_last_obs_date"] = _date.today().isoformat()
        secondary = cache.get("solar_phase_offset_ac_h")
        keep = _evidence_keep({"keep": cache.get("solar_phase_offset_keep")})
        if keep < 1.0:
            contradicts = (
                isinstance(secondary, (int, float))
                and not isinstance(secondary, bool)
                and abs(obs_clamped - float(secondary)) >= THERMAL_SOLAR_PHASE_CONTRADICT_H
            )
            cache["solar_phase_offset_keep"] = round(1.0 - _displaced_keep(1.0 - keep, 1, bool(contradicts)), 6)
        if window_end:
            cache["solar_phase_offset_last_window_end"] = str(window_end)
        self._state.thermal_model_cache = cache
        return True

    def update_ac_duty_solar_phase_offset(self, observed_offset_h: float, today_str: str) -> bool:
        """Update the secondary (AC duty cycle) solar phase EWMA.

        Never called by the primary passive-decay path. Called by the coordinator's
        AC duty cycle estimator (HistoryFitsLive.fit_solar_phase_ac) after Phase 2.

        Args:
            observed_offset_h: Estimated offset from AC duty peak (peak_hour - 13).
            today_str: ISO date string (YYYY-MM-DD) for the observation date.

        Issue #1524: a day is counted once. The estimator re-scans the whole chart log every day, so a day no later
        than the last one counted is skipped (it used to be folded in again every day, inflating the count and
        pulling the EWMA toward the oldest days). Each new day is new evidence against the primary offset: its share
        ``solar_phase_offset_keep`` halves every THERMAL_EVIDENCE_HALF_N agreeing days, or every
        THERMAL_EVIDENCE_HALF_N_CONTRADICT days that are THERMAL_SOLAR_PHASE_CONTRADICT_H or more from it.
        Returns False when the day was already counted.
        """
        from .const import THERMAL_SOLAR_PHASE_AC_ALPHA, THERMAL_SOLAR_PHASE_CONTRADICT_H

        cache = self._state.thermal_model_cache or {}
        last = cache.get("solar_phase_offset_ac_last_obs_date")
        if isinstance(last, str) and last and str(today_str) <= last:
            return False
        current = cache.get("solar_phase_offset_ac_h")
        if current is None:
            cache["solar_phase_offset_ac_h"] = observed_offset_h
        else:
            cache["solar_phase_offset_ac_h"] = (
                THERMAL_SOLAR_PHASE_AC_ALPHA * observed_offset_h + (1.0 - THERMAL_SOLAR_PHASE_AC_ALPHA) * current
            )
        cache["solar_phase_offset_ac_obs_count"] = cache.get("solar_phase_offset_ac_obs_count", 0) + 1
        cache["solar_phase_offset_ac_last_obs_date"] = today_str
        primary = cache.get("solar_phase_offset_h")
        if isinstance(primary, (int, float)) and not isinstance(primary, bool):
            contradicts = abs(float(observed_offset_h) - float(primary)) >= THERMAL_SOLAR_PHASE_CONTRADICT_H
            keep = _evidence_keep({"keep": cache.get("solar_phase_offset_keep")})
            cache["solar_phase_offset_keep"] = round(_displaced_keep(keep, 1, contradicts), 6)
        self._state.thermal_model_cache = cache
        return True

    def get_engine_status(self) -> dict:
        """Return structured engine status for each thermal parameter.

        Returns a dict with one entry per learnable parameter plus meta keys.
        Each parameter entry has at minimum: active (bool), confidence (str|None).
        """
        cache = self._state.thermal_model_cache or {}

        k_passive_val = cache.get("k_passive")
        k_solar_val = cache.get("k_solar")
        k_vent_window_val = cache.get("k_vent_window")
        k_vent_fan_val = cache.get("k_vent_fan")
        k_active_heat = cache.get("k_active_heat")
        k_active_cool = cache.get("k_active_cool")
        phase_offset_val = cache.get("solar_phase_offset_h")
        conf_k_passive = _grade_passive_confidence(cache)

        _solar_obs = cache.get("observation_count_solar", 0)
        _conf_solar = grade_solar_confidence(_solar_obs)

        _conf_hvac = grade_hvac_confidence(cache)

        status: dict = {
            "k_passive": {
                "active": k_passive_val is not None,
                "value": k_passive_val,
                "confidence": conf_k_passive,
            },
            "k_solar": {
                "active": k_solar_val is not None,
                "value": k_solar_val,
                "confidence": _conf_solar,
            },
            "solar_phase_offset_h": {
                "active": phase_offset_val is not None,
                "value": phase_offset_val,
            },
            "k_vent_window": {
                "active": k_vent_window_val is not None,
                "value": k_vent_window_val,
            },
            # Keep in sync with tools/engine_status.py::build_engine_status() — that CLI
            # tool independently reimplements this shape (it can't import this module, which
            # pulls in homeassistant.util) and previously missed this same key (Issue #929).
            "k_vent_fan": {
                "active": k_vent_fan_val is not None,
                "value": k_vent_fan_val,
            },
            # Issue #1914: the mechanical ventilator's rates (windows closed): heat recovery and outdoor-air mode
            "k_vent_mech": {
                "active": cache.get("k_vent_mech") is not None,
                "value": cache.get("k_vent_mech"),
            },
            "k_vent_bypass": {
                "active": cache.get("k_vent_bypass") is not None,
                "value": cache.get("k_vent_bypass"),
            },
            "k_active_hvac": {
                "active": k_active_heat is not None or k_active_cool is not None,
                "value": {"heat": k_active_heat, "cool": k_active_cool},
                "confidence": _conf_hvac,
            },
        }

        has_solar = k_solar_val is not None or k_vent_window_val is not None or k_vent_fan_val is not None
        status["ode_version"] = "v3" if has_solar else "basic"

        # Issue #1277: the same rule _build_predicted_indoor_future applies (grade plus a closed-house k_passive).
        physics_eligible, eligible_reason = explain_physics_eligibility(
            _conf_hvac, conf_k_passive, k_passive_val, k_vent_window_val
        )
        status["physics_eligible"] = physics_eligible
        status["physics_eligible_reason"] = eligible_reason

        return status

    def get_thermal_model(
        self,
        learning_health: dict | None = None,
        outdoor_temp_f: float | None = None,
        solar_factor: float = 0.0,
    ) -> dict:
        """Return the current thermal model from the EWMA cache.

        Returns v2 model fields (k_active_heat, k_active_cool, k_passive) plus
        legacy compat fields (heating_rate_f_per_hour, cooling_rate_f_per_hour).
        Returns "none" confidence when insufficient data.
        Pure computation — no I/O.

        Args:
            learning_health: Optional pre-aggregated health dict (built by the coordinator
                from its _rejection_log). Included verbatim in the returned dict under the
                "learning_health" key. Pass None or omit to get an empty dict.
            outdoor_temp_f: Current outdoor temperature (°F). When provided, enables
                computation of thermal_equilibrium_f — the indoor temperature the house
                will naturally reach with HVAC off.
            solar_factor: Normalized solar intensity [0.0–1.0] for equilibrium computation.
                Defaults to 0.0 (night or no solar data).
        """
        cache = self._state.thermal_model_cache or {}
        # Issue #1914: the ventilator counts come from the retained observations (no stored count).
        _obs_all = getattr(self._state, "thermal_observations", None) or []
        # Issue #1512: the evidence the rates carry now, displaced only by newer cycles (owner decision 2026-11-11; a
        # pre-upgrade cache, with no rate_prior yet, reads its stored counts unchanged).
        count_heat = int(round(hvac_evidence_count(cache, "heat")))
        count_cool = int(round(hvac_evidence_count(cache, "cool")))
        total = count_heat + count_cool

        confidence = grade_hvac_confidence(cache)

        cache["confidence"] = confidence

        k_active_heat = cache.get("k_active_heat")
        k_active_cool = cache.get("k_active_cool")
        k_passive = cache.get("k_passive")
        k_solar = cache.get("k_solar")

        # Thermal equilibrium: the indoor temp the house converges to with HVAC off.
        # ODE steady-state: T_eq = T_outdoor + (k_solar / |k_passive|) * solar_factor
        # Requires outdoor_temp_f and k_passive; solar term added when k_solar is known.
        thermal_equilibrium_f: float | None = None
        if outdoor_temp_f is not None and k_passive is not None and k_passive < 0:
            thermal_equilibrium_f = outdoor_temp_f
            if k_solar is not None and solar_factor > 0:
                thermal_equilibrium_f += (k_solar / abs(k_passive)) * solar_factor

        _solar_obs = cache.get("observation_count_solar", 0)
        _conf_solar = grade_solar_confidence(_solar_obs)

        return {
            "k_active_heat": k_active_heat,
            "k_active_cool": k_active_cool,
            "k_passive": k_passive,
            "k_vent_window": cache.get("k_vent_window"),
            "k_vent_fan": cache.get("k_vent_fan"),
            "k_vent_mech": cache.get("k_vent_mech"),  # Issue #1914
            "k_vent_bypass": cache.get("k_vent_bypass"),
            "k_solar": k_solar,
            "solar_phase_offset_h": _resolve_solar_phase_offset(cache),
            "solar_phase_offset_ac_h": cache.get("solar_phase_offset_ac_h"),
            "solar_phase_offset_ac_obs_count": cache.get("solar_phase_offset_ac_obs_count", 0),
            "thermal_equilibrium_f": thermal_equilibrium_f,
            # Legacy compat
            "heating_rate_f_per_hour": round(k_active_heat, 2) if k_active_heat is not None else None,
            "cooling_rate_f_per_hour": round(abs(k_active_cool), 2) if k_active_cool is not None else None,
            "observation_count_heat": count_heat,
            "observation_count_cool": count_cool,
            "observation_count_total": total,
            "observation_count_passive": cache.get("observation_count_passive", 0),
            "observation_count_vent_window": cache.get("observation_count_vent_window", 0),
            "observation_count_vent_fan": cache.get("observation_count_vent_fan", 0),
            "observation_count_vent_mech": mech_vent_observation_count(_obs_all, "vent_mech"),
            "observation_count_vent_bypass": mech_vent_observation_count(_obs_all, "vent_bypass"),
            "observation_count_solar": _solar_obs,
            "confidence": confidence,
            "confidence_k_passive": _grade_passive_confidence(cache),
            "confidence_k_hvac": cache.get("confidence", "none"),
            "confidence_k_solar": _conf_solar,
            "avg_r_squared_passive": cache.get("avg_r_squared_passive"),
            "last_observation_date": cache.get("last_observation_date"),
            "swing_heat_f": cache.get("swing_heat_f"),
            "swing_cool_f": cache.get("swing_cool_f"),
            "swing_heat_f_display": (
                cache.get("swing_heat_f") if cache.get("swing_heat_f") is not None else THERMAL_SWING_DEFAULT_F
            ),
            "swing_cool_f_display": (
                cache.get("swing_cool_f") if cache.get("swing_cool_f") is not None else THERMAL_SWING_DEFAULT_F
            ),
            # Issue #1477: the median before the half-degree-up rounding (diagnostics only; never a decision input)
            "swing_heat_raw_f": cache.get("swing_heat_raw_f"),
            "swing_cool_raw_f": cache.get("swing_cool_raw_f"),
            "swing_heat_resolution_f": cache.get("swing_heat_resolution_f", 0.0),
            "swing_cool_resolution_f": cache.get("swing_cool_resolution_f", 0.0),
            "swing_heat_off_point_f": cache.get("swing_heat_off_point_f"),
            "swing_cool_off_point_f": cache.get("swing_cool_off_point_f"),
            "observation_count_swing_heat": cache.get("observation_count_swing_heat", 0),
            "observation_count_swing_cool": cache.get("observation_count_swing_cool", 0),
            "confidence_swing_heat": _grade_swing_confidence(cache.get("observation_count_swing_heat", 0)),
            "confidence_swing_cool": _grade_swing_confidence(cache.get("observation_count_swing_cool", 0)),
            # Issue #1233: how the swing was learned (recent cycles with inputs, reject counts) and
            # what it means; coast overshoot is reported SEPARATELY from the swing.
            "swing_definition": SWING_DEFINITION_TEXT,
            "swing_debug": swing_debug_summary(cache),
            "coast_heat_f": cache.get("coast_heat_f"),
            "coast_cool_f": cache.get("coast_cool_f"),
            "coast_heat_past_setpoint_f": cache.get("coast_heat_past_setpoint_f"),
            "coast_cool_past_setpoint_f": cache.get("coast_cool_past_setpoint_f"),
            "observation_count_coast_heat": cache.get("observation_count_coast_heat", 0),
            "observation_count_coast_cool": cache.get("observation_count_coast_cool", 0),
            "learning_health": learning_health or {},
        }

    def _commit_event_from_dict(
        self, event: dict, force_grade: str | None, obs_type: str = OBS_TYPE_HVAC_HEAT
    ) -> tuple[dict | None, str | None, float | None]:
        """Compute k_passive/k_active from event samples and record the observation.

        Returns a 3-tuple: (obs_dict_or_None, reject_code, r_squared).
        - obs_dict_or_None: the committed observation dict on success, else None.
        - reject_code: the REJECT_* constant string on failure, else None.
        - r_squared: the R² computed by OLS on failure (or 0.0 if OLS ran but returned 0);
          None when OLS never ran (pre-OLS rejection path).

        force_grade overrides the computed confidence grade when set.
        obs_type selects the commit path: passive_decay/vent_window_decay/vent_fan_decay
        use k_passive only; solar_gain subtracts cached k_passive's conductive
        contribution before attributing the remainder to k_solar (Issue #587,
        Defect B — see compute_k_solar); hvac_heat/hvac_cool use
        the existing two-parameter path. (Issue #587: fan_only_decay retired; the
        vent-split's shared solar-separation logic is regime-agnostic physics —
        separating conduction/ventilation from solar gain works identically whether
        the channel is window-only or window+fan — so it applies to both new types
        unchanged, just widening this guard.)
        """
        _decay_tag_map = _DECAY_TAG_MAP  # Issue #1914: the ventilator's two modes commit the same way
        if obs_type in _decay_tag_map:
            samples = event.get("samples", event.get("active_samples", []))
            hvac_mode_tag_2p = _decay_tag_map[obs_type]

            # For vent_window_decay/vent_fan_decay: attempt 2-param OLS as PRIMARY path
            # when solar_factor variation is sufficient.  This handles the warm-sunny-day
            # case where solar gain drives a positive net dT/dt (indoor rising) even
            # though outdoor is cooler than indoor.  1-param OLS sees a positive k and
            # raises ols_wrong_sign — so 2-param must be tried FIRST to separate k_env
            # (ventilation) from k_solar.
            if obs_type in _VENT_DECAY_TYPES:
                _sf_vals = [s.get("solar_factor", 0.0) for s in samples]
                _sf_range = max(_sf_vals) - min(_sf_vals) if len(_sf_vals) >= 2 else 0.0
                if _sf_range >= THERMAL_SOLAR_FACTOR_MIN_RANGE:
                    _k_env_2p, _k_solar_2p, _r2_2p = compute_k_env_solar(samples)
                    if (
                        _k_env_2p is not None
                        and _k_solar_2p is not None
                        and _r2_2p is not None
                        and THERMAL_K_PASSIVE_MIN <= _k_env_2p <= 0.001
                        and 0.0 <= _k_solar_2p <= THERMAL_K_SOLAR_MAX_F_PER_HR
                        and _r2_2p >= THERMAL_MIN_R_SQUARED
                    ):
                        # 2-param PRIMARY commit — bypass 1-param entirely.
                        now_str = dt_util.now().isoformat()
                        date_str = dt_util.now().date().isoformat()
                        obs = {
                            "event_id": event.get("obs_id", event.get("event_id", str(uuid.uuid4()))),
                            "timestamp": now_str,
                            "date": date_str,
                            "hvac_mode": hvac_mode_tag_2p,
                            "k_passive": round(_k_env_2p, 5),
                            "k_solar": round(_k_solar_2p, 3),
                            "k_active": None,
                            "r_squared_passive": round(_r2_2p, 3),
                            "r_squared_active": None,
                            "sample_count_post": len(samples),
                            "confidence_grade": force_grade or "low",
                            "schema_version": 2,
                            "two_param": True,
                        }
                        _LOGGER.info(
                            "Thermal obs 2-param PRIMARY commit: zone=%s mode=%s "
                            "k_env=%.4f k_solar=%.3f R²=%.3f sf_range=%.2f n=%d",
                            self._zone_log_id(),
                            hvac_mode_tag_2p,
                            _k_env_2p,
                            _k_solar_2p,
                            _r2_2p,
                            _sf_range,
                            len(samples),
                        )
                        self.record_thermal_observation(obs)
                        return obs, None, None
                    # 2-param attempted but failed bounds/R²; fall through to 1-param.

            k_p, r2_p, _reject_code = compute_k_passive(samples, min_samples=THERMAL_MIN_DECAY_SAMPLES)
            if k_p is None:
                _temps = [s["indoor_temp_f"] for s in samples if "indoor_temp_f" in s]
                _indoor_dt = round(max(_temps) - min(_temps), 2) if len(_temps) >= 2 else 0.0
                _sf_vals = [s.get("solar_factor", 0.0) for s in samples if "solar_factor" in s]
                _sf_range_diag = round(max(_sf_vals) - min(_sf_vals), 2) if len(_sf_vals) >= 2 else 0.0
                _indoor_direction = (
                    "rising"
                    if len(_temps) >= 2 and _temps[-1] > _temps[0] + 0.1
                    else "falling"
                    if len(_temps) >= 2 and _temps[-1] < _temps[0] - 0.1
                    else "flat"
                )
                _LOGGER.info(
                    "Thermal event commit failed (%s): k_passive rejected (R²=%.3f, n=%d, "
                    "indoor_ΔT=%.2f°F) code=%s sf_range=%.2f indoor=%s",
                    obs_type,
                    r2_p,
                    len(samples),
                    _indoor_dt,
                    _reject_code or "unknown",
                    _sf_range_diag,
                    _indoor_direction,
                )
                return None, _reject_code, r2_p
            now_str = dt_util.now().isoformat()
            date_str = dt_util.now().date().isoformat()
            hvac_mode_tag = _decay_tag_map[obs_type]
            obs = {
                "event_id": event.get("obs_id", event.get("event_id", str(uuid.uuid4()))),
                "timestamp": now_str,
                "date": date_str,
                "hvac_mode": hvac_mode_tag,
                "k_passive": round(k_p, 5),
                "k_active": None,
                "r_squared_passive": round(r2_p, 3),
                "r_squared_active": None,
                "sample_count_post": len(samples),
                "confidence_grade": force_grade or "low",
                "schema_version": 2,
            }
            # For vent_window_decay/vent_fan_decay: attempt adaptive 2-param OLS upgrade
            # when sf_range is below the primary-path threshold (< 0.30) but 1-param
            # succeeded. Falls back silently to 1-param result if bounds checks fail.
            if obs_type in _VENT_DECAY_TYPES:
                _k_env_2p, _k_solar_2p, _r2_2p = compute_k_env_solar(samples)
                if _k_env_2p is not None and _k_solar_2p is not None and _r2_2p is not None:
                    _k_env_in_bounds = THERMAL_K_PASSIVE_MIN <= _k_env_2p <= 0.001
                    _k_solar_in_bounds = 0.0 <= _k_solar_2p <= THERMAL_K_SOLAR_MAX_F_PER_HR
                    if _k_env_in_bounds and _k_solar_in_bounds and _r2_2p >= THERMAL_MIN_R_SQUARED:
                        obs["k_passive"] = round(_k_env_2p, 5)
                        obs["k_solar"] = round(_k_solar_2p, 3)
                        obs["r_squared_passive"] = round(_r2_2p, 3)
                        obs["two_param"] = True
                        _LOGGER.info(
                            "Thermal observation 2-param upgrade: mode=%s k_env=%.4f k_solar=%.3f R²=%.3f",
                            hvac_mode_tag,
                            _k_env_2p,
                            _k_solar_2p,
                            _r2_2p,
                        )

            _LOGGER.info(
                "Thermal observation committed: zone=%s mode=%s grade=%s k_passive=%.4f R²_p=%.3f",
                self._zone_log_id(),
                hvac_mode_tag,
                obs["confidence_grade"],
                obs["k_passive"],
                obs["r_squared_passive"],
            )
            self.record_thermal_observation(obs)
            return obs, None, None

        if obs_type == "solar_gain":
            samples = event.get("samples", event.get("active_samples", []))
            if len(samples) < 2:
                return None, REJECT_TOO_FEW_SAMPLES, None
            indoor_temps = [s["indoor_temp_f"] for s in samples]
            elapsed = [s["elapsed_minutes"] for s in samples]
            total_dt_hours = (elapsed[-1] - elapsed[0]) / 60.0
            if total_dt_hours <= 0:
                return None, REJECT_SMALL_DELTA, None
            # Diagnostic/shadow-log only — the OLD (pre-#587-Defect-B) formula credited
            # this entire raw rate to solar gain with no subtraction of the ordinary
            # conductive contribution. Never committed; kept only to log how much the
            # fixed subtraction below diverges from it (Part 2.10 observability).
            mean_rate_old_style = (indoor_temps[-1] - indoor_temps[0]) / total_dt_hours

            cache = self._state.thermal_model_cache or {}
            k_passive = cache.get("k_passive")
            if k_passive is None:
                # Fresh install / no envelope model yet — nothing to subtract, and
                # committing the raw rate as k_solar would silently reintroduce the
                # conduction-attribution bug this reject exists to prevent.
                return None, REJECT_NO_K_PASSIVE, None

            k_solar, r2_solar = compute_k_solar(samples, k_passive)
            if k_solar is None:
                return None, REJECT_TOO_FEW_SAMPLES, None

            now_str = dt_util.now().isoformat()
            date_str = dt_util.now().date().isoformat()
            obs = {
                "event_id": event.get("obs_id", event.get("event_id", str(uuid.uuid4()))),
                "timestamp": now_str,
                "date": date_str,
                "hvac_mode": "solar",
                "k_passive": None,
                "k_active": None,
                "k_solar": round(k_solar, 3),
                "r_squared_passive": None,
                "r_squared_active": None,
                "sample_count_post": len(samples),
                "confidence_grade": force_grade or "low",
                "schema_version": 2,
            }
            _LOGGER.info(
                "Thermal observation committed: zone=%s mode=solar grade=%s k_solar=%.3f R²=%.3f",
                self._zone_log_id(),
                obs["confidence_grade"],
                k_solar,
                r2_solar,
            )
            _subtraction_pct = (
                100 * (mean_rate_old_style - k_solar) / mean_rate_old_style if mean_rate_old_style else 0.0
            )
            _LOGGER.info(
                "solar_gain commit [Issue #587]: k_solar=%.3f raw_mean_rate=%.3f k_passive_used=%.4f "
                "subtraction_pct=%.1f%% n=%d",
                k_solar,
                mean_rate_old_style,
                k_passive,
                _subtraction_pct,
                len(samples),
            )
            self.record_thermal_observation(obs)
            return obs, None, None

        # hvac_heat / hvac_cool are learned by the pooled cycle model (apply_cycle_fit, Issue #1512); the old post-run
        # fit (and its k_vent_window -> k_passive proxy) is gone, so no HVAC obs_type commits through this path.
        _LOGGER.warning("_commit_event_from_dict: obs_type %r is not committed here (use apply_cycle_fit)", obs_type)
        return None, REJECT_ABANDONED, None

    def get_weather_bias(self) -> dict:
        """Compute the weather forecast bias from recent daily records.

        Compares forecast_high_f/forecast_low_f against observed_high_f/observed_low_f
        in stored DailyRecord data. Returns "none" confidence when insufficient data.
        Pure computation — no I/O.
        """
        usable = [
            r
            for r in self._state.records
            if (
                r.get("forecast_high_f") is not None
                and r.get("observed_high_f") is not None
                and r.get("forecast_low_f") is not None
                and r.get("observed_low_f") is not None
            )
        ]
        # Use only most recent observations
        usable = usable[-WEATHER_BIAS_MAX_OBS:]

        if len(usable) < MIN_WEATHER_BIAS_OBSERVATIONS:
            return {
                "high_bias": 0.0,
                "low_bias": 0.0,
                "observation_count": len(usable),
                "confidence": "none",
            }

        high_errors = [r["observed_high_f"] - r["forecast_high_f"] for r in usable]
        low_errors = [r["observed_low_f"] - r["forecast_low_f"] for r in usable]
        high_bias = sum(high_errors) / len(high_errors)
        low_bias = sum(low_errors) / len(low_errors)

        count = len(usable)
        if count < 14:
            confidence = "low"
        elif count < 28:
            confidence = "medium"
        else:
            confidence = "high"

        return {
            "high_bias": round(high_bias, 2),
            "low_bias": round(low_bias, 2),
            "observation_count": count,
            "confidence": confidence,
        }

    def get_record_by_date(self, date_str: str) -> dict | None:
        """Return a record dict for the given date, or None."""
        for rec in reversed(self._state.records):
            if rec.get("date") == date_str:
                return cast("dict", rec)
        return None

    def generate_suggestions(self, lang: str | None = None) -> list[str]:
        """Analyze recent patterns and generate improvement suggestions.

        Args:
            lang: language to render in (an occupant surface passes ``i18n.hass_language(hass)``);
                ``None`` renders English (records, AI input, tests). ``get_last_suggestion_msgs()`` returns the
                same suggestions as ``i18n.Msg`` for callers that build an API ``text_msg`` sibling.

        Returns:
            List of human-readable suggestion strings.
        """
        msgs = self.generate_suggestion_msgs()
        if lang is None:
            return [i18n.render_en(m) for m in msgs]
        return [i18n.render(m, lang) for m in msgs]

    def generate_suggestion_msgs(self) -> list[i18n.Msg]:
        """The suggestions as catalog messages (``learning.suggestion.<key>``), keys in ``get_last_suggestion_keys``.

        Suggestion text is never persisted (only the key is: dismissed list, settings history, ``suggestion_sent``),
        so these are rebuilt each call.
        """
        records = self._state.records
        if len(records) < MIN_DATA_POINTS_FOR_SUGGESTION:
            _LOGGER.debug(
                "Not enough data for suggestions — %d records, need %d",
                len(records),
                MIN_DATA_POINTS_FOR_SUGGESTION,
            )
            self._last_suggestion_keys = []
            self._last_suggestion_msgs = []
            return []

        pairs: list[tuple[str, i18n.Msg]] = []
        recently_dismissed = set(self._state.dismissed_suggestions)

        # Build suppression set from feedback history (last 30 days)
        cutoff_30 = datetime.now() - timedelta(days=30)
        recently_accepted_or_incorrect: set[str] = set()
        for entry in reversed(self._state.settings_history):
            entry_type = entry.get("type")
            ts_str = entry.get("timestamp", "")
            try:
                ts = datetime.fromisoformat(ts_str)
            except ValueError, TypeError:
                continue
            if ts < cutoff_30:
                break  # history is chronological; once past cutoff we can stop
            suggestion = entry.get("suggestion", "")
            if entry_type == "feedback" and entry.get("verdict") == "incorrect":
                recently_accepted_or_incorrect.add(suggestion)
            elif entry_type is None and suggestion:
                # Legacy accept entries (no "type" field) — treat as accepted
                recently_accepted_or_incorrect.add(suggestion)

        # --- Pattern: Windows recommended but rarely opened ---
        window_days = [
            r for r in records if r.get("windows_recommended") and r.get("occupancy_mode", "home") != "vacation"
        ]
        if len(window_days) >= 7:
            compliance = sum(1 for r in window_days if r.get("windows_opened")) / len(window_days)
            suggestion_key = "low_window_compliance"
            if (
                compliance < COMPLIANCE_THRESHOLD_LOW
                and suggestion_key not in recently_dismissed
                and suggestion_key not in recently_accepted_or_incorrect
            ):
                pairs.append(
                    (
                        suggestion_key,
                        i18n.Msg(
                            "learning.suggestion.low_window_compliance", days=len(window_days), compliance=compliance
                        ),
                    )
                )

        # --- Pattern: Frequent manual overrides ---
        recent_14 = records[-14:] if len(records) >= 14 else records

        # Exclude vacation days from pattern analysis (abnormal runtime/compliance)
        non_vacation = [r for r in recent_14 if r.get("occupancy_mode", "home") != "vacation"]

        total_overrides = sum(r.get("manual_overrides", 0) for r in non_vacation)
        if total_overrides > 10:
            suggestion_key = "frequent_overrides"
            if suggestion_key not in recently_dismissed and suggestion_key not in recently_accepted_or_incorrect:
                # Analyze override direction and timing from granular data
                all_overrides: list[dict] = []
                for r in non_vacation:
                    all_overrides.extend(r.get("override_details", []))

                if all_overrides:
                    up_count = sum(1 for o in all_overrides if o.get("direction") == "up")
                    down_count = sum(1 for o in all_overrides if o.get("direction") == "down")
                    avg_mag = sum(o.get("magnitude", 0) for o in all_overrides) / len(all_overrides)

                    # Find peak hour by clustering override times
                    hour_counts: dict[int, int] = {}
                    for o in all_overrides:
                        try:
                            hour = int(o.get("time", "12:00").split(":")[0])
                            hour_counts[hour] = hour_counts.get(hour, 0) + 1
                        except ValueError, IndexError:
                            pass

                    # The message leads with the action: raise or lower the comfort temperature by the usual
                    # change. ``direction`` picks "raising"/"lowering"; ``has_hour`` adds the peak hour when known.
                    direction_word = "up" if up_count >= down_count else "down"
                    delta = i18n.TempDelta(avg_mag, self._temp_unit)
                    peak_hour = max(hour_counts, key=hour_counts.get) if hour_counts else None  # type: ignore[arg-type]

                    pairs.append(
                        (
                            suggestion_key,
                            i18n.Msg(
                                "learning.suggestion.frequent_overrides",
                                count=total_overrides,
                                direction=direction_word,
                                delta=delta,
                                hour="" if peak_hour is None else peak_hour,
                                has_hour="no" if peak_hour is None else "yes",
                            ),
                        )
                    )
                else:
                    pairs.append(
                        (
                            suggestion_key,
                            i18n.Msg("learning.suggestion.frequent_overrides_no_detail", count=total_overrides),
                        )
                    )

        # --- Pattern: High runtime on mild/warm days ---
        mild_warm_days = [r for r in non_vacation if r.get("day_type") in ("mild", "warm")]
        if mild_warm_days:
            avg_runtime = sum(r.get("hvac_runtime_minutes", 0) for r in mild_warm_days) / len(mild_warm_days)
            if avg_runtime > 120:  # More than 2 hours on mild/warm days
                suggestion_key = "high_runtime_mild_days"
                if suggestion_key not in recently_dismissed and suggestion_key not in recently_accepted_or_incorrect:
                    pairs.append(
                        (
                            suggestion_key,
                            i18n.Msg("learning.suggestion.high_runtime_mild_days", minutes=round(avg_runtime)),
                        )
                    )

        # --- Pattern: Leaving home frequently without setback taking effect ---
        away_days = [r for r in recent_14 if r.get("occupancy_away_minutes", 0) > 30]
        short_away = [r for r in away_days if r.get("occupancy_away_minutes", 0) < 45]
        if len(short_away) > 5:
            suggestion_key = "short_departures"
            if suggestion_key not in recently_dismissed and suggestion_key not in recently_accepted_or_incorrect:
                pairs.append(
                    (
                        suggestion_key,
                        i18n.Msg("learning.suggestion.short_departures"),
                    )
                )

        # --- Pattern: humid cooling with Humid Overcool off (Issue #1695) ---
        humid_pair = self._humid_overcool_suggestion(non_vacation, recently_dismissed | recently_accepted_or_incorrect)
        if humid_pair is not None:
            pairs.append(humid_pair)

        # Issue #1652 (owner decision): no comfort_violations or frequent_door_pauses suggestion. Learning never
        # proposes a longer door/window pause or milder away temperatures; a stored record naming either key
        # (dismissed list, settings history, suggestion_sent) is simply ignored.

        # Design note: thermal_model_ready and forecast_bias_significant are
        # informational one-time suggestions included in the daily briefing.
        # They use push_briefing / email_briefing toggles — no separate notification
        # toggles needed as they don't warrant urgent alerting.

        # --- Pattern: Thermal model first reached usable confidence ---
        thermal_model = self.get_thermal_model()
        if (
            thermal_model["confidence"] != "none"
            and "thermal_model_ready" not in recently_dismissed
            and "thermal_model_ready" not in recently_accepted_or_incorrect
            and not any(s.get("key") == "thermal_model_ready" for s in self._state.active_suggestions)
        ):
            pairs.append(
                (
                    "thermal_model_ready",
                    i18n.Msg("learning.suggestion.thermal_model_ready"),
                )
            )

        # --- Pattern: Weather forecast consistently biased ---
        weather_bias = self.get_weather_bias()
        if (
            weather_bias["confidence"] != "none"
            and abs(weather_bias["high_bias"]) >= 2.0
            and "forecast_bias_significant" not in recently_dismissed
            and "forecast_bias_significant" not in recently_accepted_or_incorrect
            and not any(s.get("key") == "forecast_bias_significant" for s in self._state.active_suggestions)
        ):
            direction = "higher" if weather_bias["high_bias"] < 0 else "lower"
            magnitude = abs(round(weather_bias["high_bias"], 1))
            pairs.append(
                (
                    "forecast_bias_significant",
                    i18n.Msg(
                        "learning.suggestion.forecast_bias_significant",
                        delta=i18n.TempDelta(magnitude, self._temp_unit, 1),
                        direction=direction,
                    ),
                )
            )

        self._last_suggestion_keys = [key for key, _ in pairs]
        msgs = [msg for _, msg in pairs]
        self._last_suggestion_msgs = msgs
        _LOGGER.debug("Generated %d learning suggestions", len(msgs))
        return msgs

    def _humid_overcool_suggestion(self, days: list[dict], held_back: set[str]) -> tuple[str, i18n.Msg] | None:
        """The "Turn on Humid Overcool" suggestion (Issue #1695): advice only (#1652), the option is never changed.

        Occupant view: on muggy days the AC ran with the house's dew point at or above the overcool trigger, and Humid
        Overcool (off by default) is off. The suggestion says what turning it on would do. Made only when the option
        is known to be off, the last 14 daily records (vacation days excluded) hold at least
        ``HUMID_OVERCOOL_SUGGEST_MINUTES`` of reported humid cooling (``hvac_cool_humid_runtime_minutes``; a record
        stored before the field reads 0) and the key is neither dismissed nor held back.
        """
        key = "humid_overcool"
        probe = self._humid_overcool_enabled
        if probe is None or key in held_back:
            return None
        try:
            if probe():
                return None
        except Exception:  # noqa: BLE001 - an unreadable option is "unknown": never suggest
            _LOGGER.debug("Humid overcool option unreadable; no humid overcool suggestion", exc_info=True)
            return None
        minutes = sum(float(r.get("hvac_cool_humid_runtime_minutes") or 0.0) for r in days)
        if minutes < HUMID_OVERCOOL_SUGGEST_MINUTES:
            return None
        _LOGGER.info(
            "Learning suggestion humid_overcool: humid_cooling_minutes=%.1f over %d days (threshold %.0f), option off",
            minutes,
            len(days),
            HUMID_OVERCOOL_SUGGEST_MINUTES,
        )
        return (
            key,
            i18n.Msg(
                "learning.suggestion.humid_overcool",
                hours=round(minutes / 60.0),
                dew_point=i18n.Temp(OVERCOOL_TRIGGER_DP_F, self._temp_unit),
                lowering=i18n.TempDelta(OVERCOOL_MAX_F, self._temp_unit),
            ),
        )

    def get_last_suggestion_msgs(self) -> list[i18n.Msg]:
        """The messages of the most recently generated suggestions (parallel to ``get_last_suggestion_keys``)."""
        return list(self._last_suggestion_msgs)

    def get_last_suggestion_keys(self) -> list[str]:
        """Return the keys of the most recently generated suggestions."""
        return list(self._last_suggestion_keys)

    def dismiss_suggestion(self, suggestion_key: str) -> None:
        """Mark a suggestion as dismissed so it won't reappear soon."""
        self._state.dismissed_suggestions.append(suggestion_key)
        # Cap to prevent unbounded growth
        if len(self._state.dismissed_suggestions) > 100:
            self._state.dismissed_suggestions = self._state.dismissed_suggestions[-100:]
        _LOGGER.info("Learning suggestion dismissed — key=%s", suggestion_key)

    def record_feedback(self, suggestion_key: str, verdict: str) -> None:
        """Record whether a suggestion diagnosis was correct or incorrect."""
        self._state.settings_history.append(
            {
                "timestamp": datetime.now().isoformat(),
                "type": "feedback",
                "suggestion": suggestion_key,
                "verdict": verdict,  # "correct" | "incorrect"
            }
        )
        if len(self._state.settings_history) > 200:
            self._state.settings_history = self._state.settings_history[-200:]
        _LOGGER.info("Suggestion feedback recorded — key=%s verdict=%s", suggestion_key, verdict)

    def accept_suggestion(self, suggestion_key: str) -> dict[str, Any]:
        """Acknowledge a suggestion: record it, so the learner holds it back for 30 days. Changes no setting.

        Issue #1652 (owner decision): every suggestion is advice. Before, each key mapped to a "setting change" that
        no code read, so Accept looked like it changed something and did not. Returns ``{}`` (kept so callers and
        automations that read the result keep working).
        """
        if suggestion_key in SUGGESTION_KEYS:
            _LOGGER.info("Learning suggestion acknowledged — key=%s (advice only, no setting changes)", suggestion_key)
        else:
            _LOGGER.warning("Suggestion key %r not recognized — nothing recorded", suggestion_key)
            return {}
        self._state.settings_history.append(
            {
                "timestamp": datetime.now().isoformat(),
                "suggestion": suggestion_key,
                "changes": {},
            }
        )
        # Cap to prevent unbounded growth
        if len(self._state.settings_history) > 200:
            self._state.settings_history = self._state.settings_history[-200:]
        return {}

    def reset(self, scope: str = "all") -> None:
        """Reset learning data for the given scope.

        Args:
            scope: What to reset — "thermal_model", "weather_bias", "suggestions", or "all".
        """
        _LOGGER.info("Learning data reset requested: scope=%s", scope)
        if scope == "all":
            self._state = LearningState()
            self.save_state()
        elif scope == "thermal_model":
            self._state.thermal_observations = []
            self._state.thermal_model_cache = None
            self.save_state()
        elif scope == "weather_bias":
            count = 0
            for record in self._state.records:
                record["forecast_high_f"] = None
                record["forecast_low_f"] = None
                record["observed_high_f"] = None
                record["observed_low_f"] = None
                count += 1
            self.save_state()
            _LOGGER.info("Weather bias reset: cleared forecast/observed fields from %d daily records", count)
        elif scope == "suggestions":
            self._state.dismissed_suggestions = []
            self._state.active_suggestions = []
            self.save_state()
        else:
            _LOGGER.warning("reset() called with unknown scope %r — no action taken", scope)
            return
        _LOGGER.info("Learning data reset complete: scope=%s", scope)

    def get_compliance_summary(self) -> dict[str, Any]:
        """Get a summary of compliance and learning metrics.

        Returns:
            Dict with compliance scores and pattern summaries.
        """
        records = self._state.records
        if not records:
            return {"status": "collecting_data", "days_recorded": 0}

        recent = records[-14:] if len(records) >= 14 else records

        # Window compliance
        window_days = [r for r in recent if r.get("windows_recommended")]
        window_compliance = (
            sum(1 for r in window_days if r.get("windows_opened")) / len(window_days) if window_days else None
        )

        # Average runtime
        avg_runtime = sum(r.get("hvac_runtime_minutes", 0) for r in recent) / len(recent)
        avg_fan_only_runtime = sum(r.get("thermostat_fan_only_runtime_minutes", 0) for r in recent) / len(recent)

        # Comfort score (% of time in comfort range)
        total_day_minutes = len(recent) * 1440  # Minutes in a day
        total_violations = sum(r.get("comfort_violations_minutes", 0) for r in recent)
        comfort_score = max(0.0, 1 - (total_violations / total_day_minutes)) if total_day_minutes else 1.0

        return {
            "status": "active",
            "days_recorded": len(records),
            # the scores below are over the most recent ``window_days`` records (14, or fewer while young)
            "window_days": len(recent),
            "window_compliance": window_compliance,
            "window_compliance_denominator": len(window_days),
            "avg_daily_hvac_runtime_minutes": avg_runtime,
            "avg_daily_thermostat_fan_only_runtime_minutes": avg_fan_only_runtime,
            "comfort_score": comfort_score,
            "total_manual_overrides": sum(r.get("manual_overrides", 0) for r in recent),
            "pending_suggestions": len(self.generate_suggestions()),
        }

    def get_recent_records(self, n: int) -> list[Any]:
        """Return the last n daily records. Returns [] if unavailable."""
        try:
            records = getattr(self._state, "records", None)
            if isinstance(records, list):
                return records[-n:]
        except Exception:
            pass
        return []
