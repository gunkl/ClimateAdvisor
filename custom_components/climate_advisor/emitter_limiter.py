"""Radiant overshoot control (alpha, Issue #1956): the pure decisions, no Home Assistant imports.

Occupant view: radiators and a heated floor keep warming the room after the boiler stops, so a thermostat that holds
68 F on a radiator home often ends each run at 68 F and then coasts up to 69 or 70 F. With the per-zone setting
``emitter_overshoot_control`` on (off by default, an early test feature), Climate Advisor watches each heating run,
asks the radiator / underfloor model how far the stored heat will carry the room after a stop, and when that would
take the room past the target by more than ``LIMITER_MARGIN_F`` it lowers the thermostat ``LIMITER_LOWER_F`` for a
short while so the heating stops now and the stored heat finishes the job. The target is put back as soon as the
room has peaked, has fallen to ``LIMITER_RELEASE_BELOW_F`` under the target, or after ``LIMITER_MAX_MIN`` minutes.

What this module decides (the engine owns the state, the gate and the writes):

* **Start** (idle): the heating has run at least the zone's minimum run (``run_minimums``), the gate is open, and
  ``reading + k * (predicted_peak - reading) >= target + LIMITER_MARGIN_F`` (``k`` is the learned overshoot
  correction, 1.0 until enough runs are seen) -> lowered, ``overshoot_limit_started``.
* **Hold** (active): until one release condition below.
* **Release**: the 10-minute mean has fallen ``LIMITER_PEAK_DROP_F`` below its highest value since the start (the
  room peaked) once the minimum off time has passed; or the room is at or under ``target - LIMITER_RELEASE_BELOW_F``
  (the comfort guard: never waits); or ``LIMITER_MAX_MIN`` minutes; or the gate closed, the setting went off or the
  target changed -> released, ``overshoot_limit_ended``.

Also here: the bedtime early stop's numbers (fraction of the coast, cap per heating system, comfort tolerance) and
the live emitter state the coast is predicted from, so the engine, the coordinator and the tests share one copy.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from .const import HEATING_SYSTEM_UNDERFLOOR
from .time_utils import seconds_since

LIMITER_MARGIN_F = 0.5  # start when the predicted peak passes the target by this much (plan v2 item 11)
LIMITER_LOWER_F = 1.0  # how far the thermostat is lowered (plan v2 item 4; simulation s1)
LIMITER_RELEASE_BELOW_F = 0.5  # comfort guard: restore once the room is this far under the target
LIMITER_PEAK_DROP_F = 0.15  # "peaked": the 10-minute mean this far under its highest value since the start
LIMITER_MAX_MIN = 240.0  # never held longer than 4 h
LIMITER_PEAK_MIN_HOLD_MIN = 15.0  # a peak is not judged in the first 15 minutes (simulation s1)
LIMITER_MEAN_SHORT_S = 300.0  # the "5-minute mean" reading the start rule uses
LIMITER_MEAN_LONG_S = 600.0  # the "10-minute mean" the peak rule uses
LIMITER_SAMPLES_KEEP_S = 900.0

#: Minimum heating run before a cut and minimum off time before a peak release, per heating system (plan v2 item 2).
_RUN_MINIMUMS: dict[str, tuple[float, float]] = {"radiators": (10.0, 10.0), HEATING_SYSTEM_UNDERFLOOR: (15.0, 20.0)}

#: Bedtime early stop: the share of the expected coast used (simulation s2), its cap per heating system and the most
#: the room may fall under the comfort floor before bedtime (min(learned swing, this)).
DEFAULT_EARLY_STOP_FRACTION = 0.75
EARLY_STOP_TOLERANCE_MAX_F = 1.0
_EARLY_STOP_CAP_MIN: dict[str, float] = {"radiators": 90.0, HEATING_SYSTEM_UNDERFLOOR: 60.0}

DEFAULT_OVERSHOOT_K = 1.0

ACTION_NONE = "none"
ACTION_START = "start"
ACTION_RELEASE = "release"

REASON_OVERSHOOT = "overshoot"
REASON_BEDTIME = "bedtime"

END_PEAKED = "peaked"
END_COMFORT = "comfort_floor"
END_MAX_TIME = "max_time"
END_GATE = "gate"
END_DISABLED = "disabled"
END_TARGET_CHANGED = "target_changed"
END_NOT_HEATING_MODE = "mode"
END_AUTOMATION_OFF = "automation_off"

EVENT_STARTED = "overshoot_limit_started"
EVENT_ENDED = "overshoot_limit_ended"


def run_minimums(heating_system: str | None) -> tuple[float, float]:
    """``(min_run_min, min_off_min)`` for the zone's heating system (radiators 10/10, underfloor 15/20)."""
    return _RUN_MINIMUMS.get(str(heating_system or ""), _RUN_MINIMUMS["radiators"])


def early_stop_cap_minutes(heating_system: str | None) -> float:
    """The longest bedtime early stop (radiators 90 min, underfloor 60 min)."""
    return _EARLY_STOP_CAP_MIN.get(str(heating_system or ""), _EARLY_STOP_CAP_MIN["radiators"])


def early_stop_tolerance_f(swing_f: object, default_f: float) -> float:
    """How far under the comfort floor the room may fall before bedtime: min(learned swing, 1.0 F)."""
    swing = float(swing_f) if isinstance(swing_f, int | float) and not isinstance(swing_f, bool) else 0.0
    base = swing if math.isfinite(swing) and swing > 0 else default_f
    return min(base, EARLY_STOP_TOLERANCE_MAX_F)


def clamp_fraction(value: object, default: float = DEFAULT_EARLY_STOP_FRACTION) -> float:
    """A usable early-stop fraction (0 < f <= 1.25), else ``default``."""
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and 0 < value <= 1.25:
        return float(value)
    return default


def clamp_k(value: object) -> float:
    """A usable overshoot correction (0.5..1.5), else 1.0."""
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return min(1.5, max(0.5, float(value)))
    return DEFAULT_OVERSHOOT_K


def live_emitter_f(
    emitter_f: float,
    *,
    q_h: float,
    tau_e_h: float,
    heating_since_state_min: float,
    off_since_state_min: float,
) -> float:
    """The emitter state (F/h) advanced from the stored filter value to now: ``off_since_state_min`` minutes with the
    heating off, then ``heating_since_state_min`` minutes with it on (the run in progress), the same first-order
    filter the fit uses (the emitter model's ``step_emitter``), in continuous time."""
    if tau_e_h <= 0:
        return q_h if heating_since_state_min > 0 else 0.0
    e = float(emitter_f)
    off = max(0.0, float(off_since_state_min))
    on = max(0.0, float(heating_since_state_min))
    e = e * math.exp(-(off / 60.0) / tau_e_h)
    return q_h + (e - q_h) * math.exp(-(on / 60.0) / tau_e_h)


def mean_since(samples: Sequence[tuple[datetime, float]], now: datetime, seconds: float) -> float | None:
    """Mean of the readings taken in ``(now - seconds, now]``; the last reading when none is that recent."""
    lo = now - timedelta(seconds=seconds)
    vals = [v for t, v in samples if lo < t <= now]
    if vals:
        return sum(vals) / len(vals)
    return samples[-1][1] if samples else None


@dataclass(frozen=True)
class CoastView:
    """What the radiator / underfloor model expects if the heating stopped now: the peak and the minutes to it."""

    peak_f: float
    coast_min: float
    confidence: str | None = None


@dataclass(frozen=True)
class EmitterAlphaHooks:
    """What the coordinator gives the engine for the alpha (it owns the emitter model and the run records).

    ``coast(reading_f, now)``: the expected coast from the live emitter state (None: no usable model or state);
    ``k()``: the learned overshoot correction; ``fraction()``: the bedtime early stop's share of the coast;
    ``record_stop(t, reason)``: Climate Advisor stopped the heating at ``t`` (``ca_limiter`` / ``ca_early_stop``);
    ``stepper()``: the emitter model's ``HouseStepper`` whatever the primary engine (None: no usable fit)."""

    coast: Callable[[float, datetime], CoastView | None]
    k: Callable[[], float]
    fraction: Callable[[], float]
    record_stop: Callable[..., None]  # (t, reason, *, drop_at=None, predicted_at_drop_f=None)
    stepper: Callable[[], Any]


@dataclass(frozen=True)
class LimiterState:
    """The limiter now (engine-owned, in memory only: a restart writes the normal target)."""

    active: bool = False
    started_at: datetime | None = None
    target_f: float | None = None  # the comfort target it was started on
    lowered_by_f: float = 0.0
    max_mean_f: float | None = None  # highest 10-minute mean since the start
    predicted_peak_f: float | None = None
    until: datetime | None = None  # when the model expects the room to peak (display)
    confidence: str | None = None


@dataclass(frozen=True)
class LimiterInputs:
    """What one decision reads (internal F, aware datetimes)."""

    now: datetime
    enabled: bool
    gate_open: bool
    gate_reason: str | None
    heat_mode: bool  # the thermostat and CA's last write are in heat
    heating: bool  # hvac_action heating
    target_f: float | None  # the comfort target in heat (the band floor)
    mean5_f: float | None
    mean10_f: float | None
    run_minutes: float | None  # minutes of the heating run in progress (None: not heating / unknown)
    min_run_min: float
    min_off_min: float
    predicted_peak_f: float | None
    coast_min: float | None
    k: float = DEFAULT_OVERSHOOT_K
    confidence: str | None = None


@dataclass(frozen=True)
class LimiterDecision:
    state: LimiterState
    action: str = ACTION_NONE
    reason: str | None = None


def would_overshoot(inp: LimiterInputs) -> bool:
    """The start rule: ``mean5 + k * (peak - mean5) >= target + margin`` (the peak from the live emitter state)."""
    if inp.mean5_f is None or inp.predicted_peak_f is None or inp.target_f is None:
        return False
    expected = inp.mean5_f + inp.k * (inp.predicted_peak_f - inp.mean5_f)
    return expected >= inp.target_f + LIMITER_MARGIN_F - 1e-9


def _release_reason(st: LimiterState, inp: LimiterInputs) -> str | None:
    if not inp.enabled:
        return END_DISABLED
    if not inp.gate_open:
        return f"{END_GATE}:{inp.gate_reason}" if inp.gate_reason else END_GATE
    if not inp.heat_mode:
        return END_NOT_HEATING_MODE
    if inp.target_f is None or st.target_f is None or abs(inp.target_f - st.target_f) > 0.05:
        return END_TARGET_CHANGED
    started = st.started_at or inp.now
    held_min = seconds_since(started, now=inp.now) / 60.0
    if inp.mean5_f is not None and inp.mean5_f <= inp.target_f - LIMITER_RELEASE_BELOW_F + 1e-9:
        return END_COMFORT
    if held_min >= LIMITER_MAX_MIN:
        return END_MAX_TIME
    peak_after = max(LIMITER_PEAK_MIN_HOLD_MIN, inp.min_off_min)
    if (
        held_min >= peak_after
        and st.max_mean_f is not None
        and inp.mean10_f is not None
        and inp.mean10_f <= st.max_mean_f - LIMITER_PEAK_DROP_F + 1e-9
    ):
        return END_PEAKED
    return None


def decide_limiter(state: LimiterState, inp: LimiterInputs) -> LimiterDecision:
    """One decision step. Pure: the engine applies the state, logs, emits and writes."""
    if state.active:
        mean10 = inp.mean10_f
        highest = state.max_mean_f
        if mean10 is not None:
            highest = mean10 if highest is None else max(highest, mean10)
        held = replace(state, max_mean_f=highest)
        why = _release_reason(held, inp)
        if why is not None:
            return LimiterDecision(LimiterState(), ACTION_RELEASE, why)
        return LimiterDecision(held)
    if not (inp.enabled and inp.gate_open and inp.heat_mode and inp.heating):
        return LimiterDecision(state)
    if inp.run_minutes is None or inp.run_minutes < inp.min_run_min:
        return LimiterDecision(state)
    if not would_overshoot(inp):
        return LimiterDecision(state)
    coast = inp.coast_min if inp.coast_min is not None and inp.coast_min > 0 else LIMITER_PEAK_MIN_HOLD_MIN
    until = inp.now + timedelta(minutes=min(LIMITER_MAX_MIN, max(coast, inp.min_off_min)))
    started = LimiterState(
        active=True,
        started_at=inp.now,
        target_f=inp.target_f,
        lowered_by_f=LIMITER_LOWER_F,
        max_mean_f=inp.mean10_f,
        predicted_peak_f=inp.predicted_peak_f,
        until=until,
        confidence=inp.confidence,
    )
    return LimiterDecision(started, ACTION_START, REASON_OVERSHOOT)


def limiter_term_f(*, target_f: float, remote_f: float, lowered_by_f: float, floor_f: float) -> float:
    """The limiter's signed adjustment (<= 0) for one heat write: the commanded setpoint becomes ``target -
    lowered_by`` (the remote loop's raise is cancelled too: the heating must stop), clamped on its own so it never
    goes under ``floor - LIMITER_LOWER_F``. Pure; ``remote_offset.combine_adjustments`` is not involved."""
    if lowered_by_f <= 0:
        return 0.0
    wanted = target_f - lowered_by_f
    lowest = floor_f - LIMITER_LOWER_F
    commanded = max(wanted, lowest)
    term = commanded - (target_f + remote_f)
    return min(0.0, term)


def coast_adjusted_attr(view: object) -> dict[str, Any] | None:
    """The ``coast_adjusted`` entity attribute (Issue #1956 v4) from ``coast_adjustment_view()``: ``{"reason":
    "overshoot" | "bedtime", "lowered_by_f", "until"}``, or None while nothing is acting."""
    if not isinstance(view, dict):
        return None
    return {"reason": view.get("reason"), "lowered_by_f": view.get("lowered_by_f"), "until": view.get("until")}


def coast_view_of(coordinator: object) -> dict[str, Any] | None:
    """``coordinator.automation_engine.coast_adjustment_view()``, or None (alpha off, nothing acting, no engine, or
    the read failed). The one reader the sensors and the coordinator share."""
    fn = getattr(getattr(coordinator, "automation_engine", None), "coast_adjustment_view", None)
    if not callable(fn):
        return None
    try:
        view = fn()
    except Exception:  # noqa: BLE001 - a display read never breaks a state write
        return None
    return view if isinstance(view, dict) else None
