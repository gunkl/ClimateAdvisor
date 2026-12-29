"""Radiator / underfloor heating runs: observe each stop's coast and learn the overshoot (Issue #1956, parts 1-2).

Occupant view: a radiator or underfloor home keeps warming after the heating stops. Climate Advisor now watches every
heating run end to see how far and how long the room kept rising, compares that with what the radiator / underfloor
model expected, and learns how much to trust that expectation. This module changes nothing in the house: it builds
records and learned numbers. The alpha actions (overshoot limiter, bedtime early stop) read the two learned numbers
through ``EmitterLive`` (``overshoot_k`` / ``early_stop_fraction``).

Pure: no Home Assistant import, no I/O. The coordinator feeds a second ``CycleRecorder`` (heat runs with a two-hour
coast, ``keep_coast_after_setpoint``) and hands each closed heat cycle with an off edge to :func:`build_run`, with the
context it noted at the stop (:func:`predict_coast`, the stop reason, what happened during the coast). Spec:
``docs/predictor-emitter-spec.md`` ("Observed runs and the learned overshoot").

The observer is the smoothed one the simulations settled on (scratch ``emsim.py``, observer v2), so one noisy reading
neither ends the window nor sets the peak: the readings are a step series (a reading holds until the next one) and

* the stop level is the 5-minute mean ending at the stop;
* the peak is the highest 10-minute mean after the stop (its time, less 5 minutes for the mean's lag, is the time to
  peak);
* the window ends when the 10-minute mean has fallen 0.25 F below that peak (at least 15 minutes after the stop), when
  heating restarts, at the predicted coast plus 60 minutes, or at the end of the recorded coast (two hours).

Learning (both only from clean runs):

* overshoot correction ``k``: an EWMA (rate 0.2; 0.15 underfloor) of observed rise / predicted rise, each ratio clamped
  to 0.25-3; runs whose predicted rise is under 0.2 F are skipped; ``k`` is 1.0 until 5 runs were used, then the EWMA
  clamped to 0.5-1.5. The ratios belong to the model they were measured against: when a refit changes the emitter time
  constant by more than 10 % or the thermostat's heating stop offset at all, ``k`` starts again from 1.0;
* bedtime early stop: an EWMA (rate 0.2) of the absolute drop residual (the room at the scheduled drop minus what the
  model expected when Climate Advisor stopped early). The fraction of the expected coast an early stop uses is 0.75,
  falling back to 0.5 once 5 events were seen and the EWMA is above 0.25 F.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from typing import Any

from . import predictor_emitter, real_sun
from .const import (
    CYCLE_FLAG_EXCLUDED,
    CYCLE_FLAG_FAN,
    CYCLE_FLAG_GAP_BEFORE,
    CYCLE_FLAG_NAT_VENT,
    CYCLE_FLAG_WINDOWS,
)
from .predictor_emitter import first_peak

# ------------------------------------------------------------------------------------------------ the observation
#: Coast the second recorder keeps after a heating stop (seconds): long enough for a slow floor's first peak.
EMITTER_OBS_WINDOW_S: float = 7200.0
STOP_LEVEL_S = 300.0  # the stop level: the 5-minute mean ending at the stop
PEAK_MEAN_S = 600.0  # the peak: the highest 10-minute mean after the stop
PEAK_LAG_S = 300.0  # the 10-minute mean lags its middle by 5 minutes: subtracted from the time to peak
FALL_END_F = 0.25  # the window ends when the 10-minute mean has fallen this far below its peak ...
FALL_MIN_S = 900.0  # ... no sooner than 15 minutes after the stop
COAST_EXTRA_S = 3600.0  # or at the predicted coast plus 60 minutes
GRID_S = 60.0  # the observer steps the series a minute at a time
ABOVE_BAND_F = 0.5  # "minutes above the band": the reading above the setpoint by more than this
SHORT_RUN_S = 300.0  # a run under 5 minutes is too short to say anything about its coast
OUTDOOR_SWING_F = 5.4  # 3 C: an outdoor change this large over the coast makes the run disturbed
CA_STOP_MATCH_S = 900.0  # an off edge within 15 minutes of Climate Advisor's own stop is that stop
SETPOINT_STOP_MATCH_S = 300.0  # an off edge within 5 minutes of a setpoint change is that change's stop
AT_OFFSETS_MIN = (30, 60, 120)  # the room this many minutes after the stop

STOP_THERMOSTAT = "thermostat"
STOP_SETPOINT_CHANGE = "setpoint_change"
STOP_MODE_CHANGE = "mode_change"
STOP_CA_EARLY = "ca_early_stop"
STOP_CA_LIMITER = "ca_limiter"
CA_STOP_REASONS = (STOP_CA_EARLY, STOP_CA_LIMITER)
STOP_REASONS = (STOP_THERMOSTAT, STOP_SETPOINT_CHANGE, STOP_MODE_CHANGE, *CA_STOP_REASONS)

LABEL_CLEAN = "clean"
LABEL_DISTURBED = "disturbed"
DISTURB_WINDOW_DOOR = "window_door"
DISTURB_FAN = "fan"
DISTURB_FIREPLACE = "fireplace"
DISTURB_OUTDOOR_SWING = "outdoor_swing"
DISTURB_OCCUPANCY = "occupancy_change"
DISTURB_MANUAL = "manual_change"
DISTURB_GAP = "gap"
DISTURB_SHORT_RUN = "short_run"
DISTURB_REHEAT = "reheat_in_coast"
DISTURB_COOLING = "cooling"
DISTURB_DEFROST = "defrost"
DISTURB_REASONS = (
    DISTURB_WINDOW_DOOR,
    DISTURB_FAN,
    DISTURB_FIREPLACE,
    DISTURB_OUTDOOR_SWING,
    DISTURB_OCCUPANCY,
    DISTURB_MANUAL,
    DISTURB_GAP,
    DISTURB_SHORT_RUN,
    DISTURB_REHEAT,
    DISTURB_COOLING,
    DISTURB_DEFROST,
)

END_FALL = "fall"
END_RESTART = "restart"
END_COAST_LIMIT = "coast_limit"
END_DATA = "data_end"
END_CUT = "cut"

# ------------------------------------------------------------------------------------------------ storage caps
RUNS_MAX = 300
RUNS_MAX_DAYS = 60

# ------------------------------------------------------------------------------------------------ learning
K_RATE = 0.2
K_RATE_UNDERFLOOR = 0.15
K_MIN_RUNS = 5
K_MIN_PRED_RISE_F = 0.2
K_RATIO_MIN, K_RATIO_MAX = 0.25, 3.0
K_MIN, K_MAX = 0.5, 1.5
K_TAU_RESET_REL = 0.10  # a refit that moves tau_e by more than 10 % starts k again
K_OFFSET_RESET_F = 1e-6  # any change of the heating stop offset starts k again
EARLY_RATE = 0.2
EARLY_MIN_EVENTS = 5
EARLY_RESID_LIMIT_F = 0.25
EARLY_FRACTION = 0.75
EARLY_FRACTION_FALLBACK = 0.5

_EPS = 1e-9


def _num(v: Any) -> float | None:
    """A finite float, or None (bool, None, NaN and strings are not numbers)."""
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        return None
    return float(v)


def _r(v: float | None, nd: int = 2) -> float | None:
    return None if v is None else round(v, nd)


class StepSeries:
    """Readings as a step function (a reading holds until the next), with time-weighted means in O(log n)."""

    def __init__(self, points: Sequence[Sequence[float]]) -> None:
        ts: list[float] = []
        vs: list[float] = []
        for p in points:
            t, v = _num(p[0]), _num(p[1])
            if t is None or v is None or (ts and t < ts[-1]):
                continue
            if ts and t == ts[-1]:
                vs[-1] = v
                continue
            ts.append(t)
            vs.append(v)
        self.ts = ts
        self.vs = vs
        cum = [0.0] * len(ts)
        for i in range(1, len(ts)):
            cum[i] = cum[i - 1] + vs[i - 1] * (ts[i] - ts[i - 1])
        self._cum = cum

    def __bool__(self) -> bool:
        return bool(self.ts)

    def value_at(self, t: float) -> float | None:
        """The reading in force at ``t`` (None before the first)."""
        i = bisect_right(self.ts, t) - 1
        return None if i < 0 else self.vs[i]

    def _integral(self, t: float) -> float:
        i = bisect_right(self.ts, t) - 1
        return 0.0 if i < 0 else self._cum[i] + self.vs[i] * (t - self.ts[i])

    def mean(self, t0: float, t1: float) -> float | None:
        """Time-weighted mean over ``[t0, t1]`` (clipped to start at the first reading); None before any reading."""
        if not self.ts or t1 < self.ts[0]:
            return None
        t0 = max(t0, self.ts[0])
        if t1 - t0 <= _EPS:
            return self.value_at(t1)
        return (self._integral(t1) - self._integral(t0)) / (t1 - t0)


# ------------------------------------------------------------------------------------------------ the prediction
def model_tag(model_dict: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What a learned ratio belongs to: ``{"fitted_at", "tau_e_h", "off_above_f"}`` of a stored model, or None."""
    if not isinstance(model_dict, Mapping):
        return None
    house = model_dict.get("house")
    th = model_dict.get("thermostat")
    tau = _num(house.get("tau_e")) if isinstance(house, Mapping) else None
    if tau is None:
        return None
    off = _num(th.get("off_above_f", 0.0)) if isinstance(th, Mapping) else 0.0
    fitted = model_dict.get("fitted_at")
    return {
        "fitted_at": fitted if isinstance(fitted, str) else None,
        "tau_e_h": round(tau, 4),
        "off_above_f": round(off if off is not None else 0.0, 3),
    }


def _same_model(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> bool:
    """True when two model tags carry the same emitter time constant (within 10 %) and heating stop offset."""
    if not isinstance(a, Mapping) or not isinstance(b, Mapping):
        return False
    ta, tb = _num(a.get("tau_e_h")), _num(b.get("tau_e_h"))
    oa, ob = _num(a.get("off_above_f")), _num(b.get("off_above_f"))
    if ta is None or tb is None or oa is None or ob is None:
        return False
    return abs(ta - tb) <= K_TAU_RESET_REL * max(ta, tb, _EPS) and abs(oa - ob) <= K_OFFSET_RESET_F


def _advance_emitter(e: float, q_h: float, tau_h: float, seconds: float, duty: float) -> float:
    """The emitter state after ``seconds`` at ``duty``: the exact solution of the model's first-order emitter."""
    if seconds <= 0:
        return e
    if tau_h <= 0:
        return q_h * duty
    a = math.exp(-(seconds / 3600.0) / tau_h)
    return a * e + (1.0 - a) * q_h * duty


def predict_coast(
    model_dict: Mapping[str, Any] | None,
    *,
    emitter_f: float | None,
    mass_f: float | None,
    state_at_ts: float | None,
    t_on: float,
    t_off: float,
    level: float,
    outdoor_f: float | None,
    hour: float,
    max_state_age_s: float = 6 * 3600.0,
) -> dict[str, Any] | None:
    """What the radiator / underfloor model expected at this stop: ``{"peak_f", "rise_f", "coast_min", "state",
    **model_tag}``, or None without a usable model or outdoor reading. Never raises.

    The emitter state is the stored filter state (``EmitterModelStore.emitter_f`` at ``state_at``) carried to the stop
    with the run's duty (on from ``t_on``); ``state`` is ``"filter"`` then. Without a recent filter state (after a
    refit, or more than 6 h old) it starts cold at ``t_on`` (``state`` ``"cold"``, an underestimate: the learner skips
    those). The hidden mass is the stored one, or the stop level. The room starts at ``level`` (the stop level)."""
    try:
        tag = model_tag(model_dict)
        out = _num(outdoor_f)
        if tag is None or out is None or not isinstance(model_dict, Mapping):
            return None
        if model_dict.get("confidence", "none") == "none":
            return None
        model = predictor_emitter.from_dict(dict(model_dict))
        if model is None:
            return None
        tau = float(model.house["tau_e"])
        q_h = float(model.house["q_h"])
        e0 = _num(emitter_f)
        at = _num(state_at_ts)
        state = "filter"
        if e0 is None or at is None or at > t_off + 60.0 or t_off - at > max_state_age_s:
            e0, at, state = 0.0, t_on, "cold"
        on_from = max(at, t_on)
        e = _advance_emitter(e0, q_h, tau, min(on_from, t_off) - at, 0.0)
        e = _advance_emitter(e, q_h, tau, t_off - on_from, 1.0)
        m = _num(mass_f)
        house = tuple(float(model.house[k]) for k in predictor_emitter.EMITTER_KEYS if k != "tau_e")  # v4's nine
        at_stop = real_sun.for_model(hour, model.fit)
        minutes, peak = predictor_emitter.coast(
            house,
            tau,
            level,
            m if m is not None else level,
            e,
            out=out,
            win=0.0,
            fan=0.0,
            hour=at_stop,
        )
        return {
            "peak_f": round(peak, 3),
            "rise_f": round(peak - level, 3),
            "coast_min": round(minutes, 1),
            "state": state,
            "confidence": str(model.confidence),
            **tag,
        }
    except Exception:  # noqa: BLE001 - a prediction for a record must never break the listener
        return None


def stop_level(samples: Sequence[Sequence[float]], t_off: float) -> float | None:
    """The 5-minute mean of the readings ending at ``t_off`` (the stop level)."""
    series = StepSeries([s for s in samples if _num(s[0]) is not None and s[0] <= t_off])
    return series.mean(t_off - STOP_LEVEL_S, t_off) if series else None


def classify_stop(
    *,
    t_off: float,
    ca_mark: Mapping[str, Any] | None,
    mode_changed: bool,
    last_setpoint_ts: float | None,
) -> str:
    """Why the heating stopped: Climate Advisor's own stop (its mark within 15 minutes before the edge), a hvac mode
    change, a setpoint change within 5 minutes, else the thermostat reaching its setpoint."""
    if isinstance(ca_mark, Mapping):
        t = _num(ca_mark.get("t"))
        reason = ca_mark.get("reason")
        if t is not None and reason in CA_STOP_REASONS and -60.0 <= t_off - t <= CA_STOP_MATCH_S:
            return str(reason)
    if mode_changed:
        return STOP_MODE_CHANGE
    sp = _num(last_setpoint_ts)
    if sp is not None and 0.0 <= t_off - sp <= SETPOINT_STOP_MATCH_S:
        return STOP_SETPOINT_CHANGE
    return STOP_THERMOSTAT


# ------------------------------------------------------------------------------------------------ one run
def _flags_in(samples: Sequence[Sequence[Any]], t0: float, t1: float) -> int:
    bits = 0
    last_before = 0
    for s in samples:
        t = _num(s[0])
        if t is None or len(s) < 3:
            continue
        if t <= t0:
            last_before = int(s[2])
        elif t <= t1:
            bits |= int(s[2])
    return bits | (last_before & ~CYCLE_FLAG_GAP_BEFORE)


def build_run(
    cycle: Mapping[str, Any], ctx: Mapping[str, Any] | None = None, *, prev_t_stop: float | None = None
) -> dict[str, Any] | None:
    """One heating run's record from a closed cycle of the emitter recorder and the context noted at its stop, or None
    (not a heat run with an off edge, or no readings). Never raises on odd input (returns None).

    ``ctx`` (all optional): ``stop_reason``, ``sp_after``, ``pred`` (:func:`predict_coast`), ``outdoor_f``,
    ``fireplace``, ``occupancy_changed``, ``manual``, ``defrost``, ``cooling``, ``drop`` (``{"at", "pred_f"}``: a
    scheduled drop the early stop was planned for), ``ca`` (Climate Advisor's stop mark)."""
    try:
        return _build_run(cycle, ctx or {}, prev_t_stop)
    except Exception:  # noqa: BLE001 - a malformed cycle is no record
        return None


def _build_run(cycle: Mapping[str, Any], ctx: Mapping[str, Any], prev_t_stop: float | None) -> dict[str, Any] | None:
    if cycle.get("mode") != "heat":
        return None
    t_on, t_off = _num(cycle.get("t_on")), _num(cycle.get("t_off"))
    samples = [s for s in cycle.get("samples") or [] if isinstance(s, list | tuple) and len(s) >= 2]
    if t_on is None or t_off is None or t_off < t_on or not samples:
        return None
    series = StepSeries(samples)
    level = series.mean(t_off - STOP_LEVEL_S, t_off) if series else None
    if level is None:
        return None
    cut = cycle.get("cut")
    t_close = _num(cycle.get("t_close"))
    last_t = series.ts[-1]
    data_end = min(t_close if t_close is not None else max(last_t, t_off), t_off + EMITTER_OBS_WINDOW_S)
    pred = ctx.get("pred") if isinstance(ctx.get("pred"), Mapping) else None
    pred_coast = _num(pred.get("coast_min")) if pred else None
    coast_limit = t_off + pred_coast * 60.0 + COAST_EXTRA_S if pred_coast is not None else data_end

    grid: list[float] = [t_off]
    means: list[float] = [level]
    peak = level
    end_t, end_why = data_end, END_DATA
    t = t_off
    while True:
        t += GRID_S
        if t > data_end + _EPS:
            if cut is None and t_close is not None and t_close < t_off + EMITTER_OBS_WINDOW_S - GRID_S:
                end_why = END_RESTART  # the next run started before the window could end
            elif cut is not None:
                end_why = END_CUT
            break
        if t > coast_limit + _EPS:
            end_t, end_why = coast_limit, END_COAST_LIMIT
            break
        sm = series.mean(t - PEAK_MEAN_S, t)
        if sm is None:
            continue
        grid.append(t)
        means.append(sm)
        peak = max(peak, sm)
        if t - t_off >= FALL_MIN_S - _EPS and sm < peak - FALL_END_F:
            end_t, end_why = t, END_FALL
            break

    peak_t, peak = first_peak(grid, means, 0.0) or (t_off, level)
    sp_before = _num(cycle.get("setpoint_f"))
    sp_after = _num(ctx.get("sp_after"))
    above_min = 0
    if sp_before is not None:
        g = t_off + GRID_S
        while g <= end_t + _EPS:
            v = series.value_at(g)
            if v is not None and v > sp_before + ABOVE_BAND_F:
                above_min += 1
            g += GRID_S
    at: dict[str, float | None] = {}
    for m in AT_OFFSETS_MIN:
        tt = t_off + m * 60.0
        at[f"at_{m}"] = _r(series.value_at(tt)) if tt <= data_end + _EPS else None

    outdoor = [o for o in cycle.get("outdoor") or [] if isinstance(o, list | tuple) and len(o) >= 2]
    out_series = StepSeries(outdoor)
    out_stop = _num(ctx.get("outdoor_f"))
    if out_stop is None and out_series:
        out_stop = out_series.value_at(t_off)
    out_vals = [v for tt, v in zip(out_series.ts, out_series.vs, strict=True) if t_off <= tt <= end_t]
    out_at_stop = out_series.value_at(t_off) if out_series else None
    if out_at_stop is not None:
        out_vals.append(out_at_stop)
    out_end = out_series.value_at(end_t) if out_series else None
    out_delta = out_end - out_at_stop if out_end is not None and out_at_stop is not None else None
    swing = (max(out_vals) - min(out_vals)) if out_vals else 0.0

    reasons: list[str] = []
    bits = _flags_in(samples, t_off, end_t)
    if bits & CYCLE_FLAG_WINDOWS:
        reasons.append(DISTURB_WINDOW_DOOR)
    if bits & (CYCLE_FLAG_FAN | CYCLE_FLAG_NAT_VENT):
        reasons.append(DISTURB_FAN)
    if ctx.get("fireplace"):
        reasons.append(DISTURB_FIREPLACE)
    if swing > OUTDOOR_SWING_F:
        reasons.append(DISTURB_OUTDOOR_SWING)
    if ctx.get("occupancy_changed"):
        reasons.append(DISTURB_OCCUPANCY)
    if ctx.get("manual"):
        reasons.append(DISTURB_MANUAL)
    if cut in ("restart", "unavailable", "learning_excluded") or bits & (CYCLE_FLAG_GAP_BEFORE | CYCLE_FLAG_EXCLUDED):
        reasons.append(DISTURB_GAP)
    if t_off - t_on < SHORT_RUN_S:
        reasons.append(DISTURB_SHORT_RUN)
    if end_why == END_RESTART:
        reasons.append(DISTURB_REHEAT)
    if cut == "mode_switch" or ctx.get("cooling"):
        reasons.append(DISTURB_COOLING)
    if ctx.get("defrost"):
        reasons.append(DISTURB_DEFROST)

    stop_reason = ctx.get("stop_reason")
    if stop_reason not in STOP_REASONS:
        stop_reason = STOP_SETPOINT_CHANGE if cycle.get("stop_sp") is not None else STOP_THERMOSTAT
    rise = peak - level
    pred_rise = _num(pred.get("rise_f")) if pred else None
    prev = _num(prev_t_stop)
    rec: dict[str, Any] = {
        "t_start": round(t_on),
        "t_stop": round(t_off),
        "run_min": round((t_off - t_on) / 60.0, 1),
        "prev_off_min": _r((t_on - prev) / 60.0, 1) if prev is not None else None,
        "sp_before": _r(sp_before),
        "sp_after": _r(sp_after),
        "stop_reason": stop_reason,
        "stop_f": round(level, 2),
        "peak_f": round(peak, 2),
        "rise_f": round(rise, 2),
        "time_to_peak_min": round(max(0.0, peak_t - t_off - PEAK_LAG_S) / 60.0, 1) if rise > _EPS else 0.0,
        "overshoot_f": _r(peak - sp_before) if sp_before is not None else None,
        "above_band_min": above_min,
        **at,
        "window_end": end_why,
        "window_min": round((end_t - t_off) / 60.0, 1),
        "outdoor_f": _r(out_stop, 1),
        "outdoor_delta_f": _r(out_delta, 1),
        "label": LABEL_DISTURBED if reasons else LABEL_CLEAN,
        "reasons": reasons,
        "pred": dict(pred) if pred else None,
        "ratio": round(rise / pred_rise, 3) if pred_rise is not None and pred_rise >= K_MIN_PRED_RISE_F else None,
        "drop": None,
    }
    drop = ctx.get("drop")
    if isinstance(drop, Mapping):
        d_at, d_pred = _num(drop.get("at")), _num(drop.get("pred_f"))
        if d_at is not None and d_pred is not None and t_off <= d_at <= data_end + _EPS:
            room = series.mean(d_at - STOP_LEVEL_S, d_at)
            if room is not None:
                rec["drop"] = {
                    "at": round(d_at),
                    "room_f": round(room, 2),
                    "pred_f": round(d_pred, 2),
                    "residual_f": round(room - d_pred, 3),
                }
    clean: dict[str, Any] = _finite_only(rec)
    return clean


def _finite_only(v: Any) -> Any:
    """``v`` with every non-finite float replaced by None (the model file is written with ``allow_nan=False``)."""
    if isinstance(v, dict):
        return {k: _finite_only(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_finite_only(x) for x in v]
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def prune_runs(runs: Sequence[Mapping[str, Any]], now_ts: float) -> list[dict[str, Any]]:
    """The last ``RUNS_MAX`` records of the last ``RUNS_MAX_DAYS`` days (older and malformed ones dropped)."""
    cutoff = now_ts - RUNS_MAX_DAYS * 86400.0
    kept = [dict(r) for r in runs if isinstance(r, Mapping) and (_num(r.get("t_stop")) or -math.inf) >= cutoff]
    return kept[-RUNS_MAX:]


# ------------------------------------------------------------------------------------------------ learning
def new_overshoot_state() -> dict[str, Any]:
    return {"k_raw": 1.0, "n": 0, "model": None}


def overshoot_state_ok(raw: Any) -> dict[str, Any] | None:
    """A stored overshoot block, validated (None when malformed: learning starts again)."""
    if not isinstance(raw, Mapping):
        return None
    k_raw, n = _num(raw.get("k_raw")), raw.get("n")
    if k_raw is None or not isinstance(n, int) or isinstance(n, bool) or n < 0:
        return None
    model = raw.get("model")
    return {"k_raw": k_raw, "n": n, "model": dict(model) if isinstance(model, Mapping) else None}


def learn_overshoot(state: Mapping[str, Any] | None, run: Mapping[str, Any], *, underfloor: bool) -> dict[str, Any]:
    """The overshoot block after one run: unchanged unless the run is clean with a filter-based prediction whose rise
    is at least 0.2 F; restarted from 1.0 when the run's model differs from the one the ratios were measured against."""
    st = overshoot_state_ok(state) or new_overshoot_state()
    pred = run.get("pred")
    if run.get("label") != LABEL_CLEAN or not isinstance(pred, Mapping) or pred.get("state") != "filter":
        return st
    pred_rise, rise = _num(pred.get("rise_f")), _num(run.get("rise_f"))
    if pred_rise is None or rise is None or pred_rise < K_MIN_PRED_RISE_F:
        return st
    tag = {k: pred.get(k) for k in ("fitted_at", "tau_e_h", "off_above_f")}
    if st["model"] is None or not _same_model(st["model"], tag):
        st = new_overshoot_state()
    ratio = min(K_RATIO_MAX, max(K_RATIO_MIN, rise / pred_rise))
    rate = K_RATE_UNDERFLOOR if underfloor else K_RATE
    st["k_raw"] = st["k_raw"] + rate * (ratio - st["k_raw"])
    st["n"] += 1
    st["model"] = tag
    return st


def overshoot_k(state: Mapping[str, Any] | None, model_dict: Mapping[str, Any] | None) -> float:
    """The overshoot correction to apply now: 1.0 until 5 clean runs were learned against a model like the current one
    (same tau_e within 10 %, same heating stop offset), then the EWMA clamped to 0.5-1.5."""
    st = overshoot_state_ok(state)
    if st is None or st["n"] < K_MIN_RUNS or not _same_model(st["model"], model_tag(model_dict)):
        return 1.0
    return float(min(K_MAX, max(K_MIN, st["k_raw"])))


def new_early_state() -> dict[str, Any]:
    return {"ewma_abs_f": None, "n": 0, "last_f": None}


def early_state_ok(raw: Any) -> dict[str, Any] | None:
    """A stored early-stop block, validated (None when malformed)."""
    if not isinstance(raw, Mapping):
        return None
    n = raw.get("n")
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        return None
    ewma = raw.get("ewma_abs_f")
    if ewma is not None and _num(ewma) is None:
        return None
    return {"ewma_abs_f": _num(ewma), "n": n, "last_f": _num(raw.get("last_f"))}


def learn_early_stop(state: Mapping[str, Any] | None, run: Mapping[str, Any]) -> dict[str, Any]:
    """The early-stop block after one run: updated only by a clean run of Climate Advisor's bedtime early stop with a
    measured drop residual."""
    st = early_state_ok(state) or new_early_state()
    drop = run.get("drop")
    if run.get("label") != LABEL_CLEAN or run.get("stop_reason") != STOP_CA_EARLY or not isinstance(drop, Mapping):
        return st
    resid = _num(drop.get("residual_f"))
    if resid is None:
        return st
    a = abs(resid)
    prev = st["ewma_abs_f"]
    st["ewma_abs_f"] = round(a if prev is None else prev + EARLY_RATE * (a - prev), 4)
    st["n"] += 1
    st["last_f"] = round(resid, 3)
    return st


def early_stop_fraction(state: Mapping[str, Any] | None) -> float:
    """The share of the expected coast a bedtime early stop uses: 0.75, or 0.5 once 5 events were seen and the
    EWMA of the absolute drop residual is above 0.25 F."""
    st = early_state_ok(state)
    if st is not None and st["n"] >= EARLY_MIN_EVENTS and (st["ewma_abs_f"] or 0.0) > EARLY_RESID_LIMIT_F:
        return EARLY_FRACTION_FALLBACK
    return EARLY_FRACTION


def summary(
    runs: Sequence[Mapping[str, Any]],
    overshoot: Mapping[str, Any] | None,
    early: Mapping[str, Any] | None,
    model_dict: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Plain numbers for the Debug tab, diagnostics and the assistant (degrees F; the caller converts). Never raises."""
    try:
        clean = [r for r in runs if isinstance(r, Mapping) and r.get("label") == LABEL_CLEAN]
        recent = clean[-20:]

        def _mean(key: str) -> float | None:
            vals = [v for r in recent if (v := _num(r.get(key))) is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        st = overshoot_state_ok(overshoot) or new_overshoot_state()
        es = early_state_ok(early) or new_early_state()
        k = overshoot_k(st, model_dict)
        last = runs[-1] if runs and isinstance(runs[-1], Mapping) else None
        return {
            "runs": len(runs),
            "clean_runs": len(clean),
            "mean_overshoot_f": _mean("overshoot_f"),
            "mean_rise_f": _mean("rise_f"),
            "mean_time_to_peak_min": _mean("time_to_peak_min"),
            "overshoot_k": round(k, 3),
            "overshoot_k_learned": st["n"] >= K_MIN_RUNS and _same_model(st["model"], model_tag(model_dict)),
            "overshoot_runs_used": st["n"],
            "early_stop_fraction": early_stop_fraction(es),
            "early_stop_events": es["n"],
            "early_stop_resid_f": es["ewma_abs_f"],
            "last_run": dict(last) if last else None,
        }
    except Exception:  # noqa: BLE001 - a summary must never raise
        return {"runs": 0, "clean_runs": 0, "overshoot_k": 1.0, "early_stop_fraction": EARLY_FRACTION}
