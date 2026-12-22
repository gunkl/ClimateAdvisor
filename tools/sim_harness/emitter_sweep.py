"""emitter_sweep - minute-step radiator / underfloor plant for the Issue #1956 defaults (test infrastructure).

Occupant outcome: a radiator or underfloor home keeps warming after the boiler stops, so a thermostat that stops at
its setpoint overshoots. Issue #1956 adds two remedies (an overshoot limiter that lowers the target for one coast,
and the bedtime early stop at a fraction of the coast) and a learned correction ``k`` (observed rise / predicted
rise). This module plays those rules against a physical plant so their defaults can be pinned
(``tests/test_emitter_defaults_1956.py``) and swept (the CLI below, full grid).

The plant is physics, not Climate Advisor logic: one-minute room / hidden mass / emitter (the same equations as
``tests/test_predictor_emitter.simulate``), a thermostat reading rounded to 0.1 C, with optional sensor noise and
door openings, and a hysteretic thermostat whose band is an explicit parameter (``Thermostat``). The controller side
calls the production functions through a production ``prediction_engines.HouseStepper``:
``predictor_emitter.coast`` / ``step_heat`` and ``thermal_lead_time.emitter_stop_early_minutes``. Nothing of them
is copied here.

The limiter, the early-stop fraction and the learner are parameters of the harness (``LimiterRule``,
``EarlyStopRule``, ``Learner``): they model the plan's rules so a test can pin the defaults while the production
limiter is built separately. The early-stop fraction is applied by scaling the coast minutes the stepper hands the
production function (so its cap and its comfort walk see the scaled stop), never by re-implementing it.

Serial and deterministic: every random draw comes from a ``random.Random`` seeded by the caller.

CLI (full grid, report only unless ``--check``)::

    python -m tools.sim_harness.emitter_sweep [--quick] [--json FILE] [--check]
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import cache
from types import ModuleType
from typing import Any

# --------------------------------------------------------------------------------------------- the plant


@dataclass(frozen=True)
class House:
    """The envelope: outdoor loss ``a_o`` (/h), air-mass coupling ``c_hm`` / ``c_mh`` (/h), sun ``s`` (F/h at the
    peak, ``phase`` hours late), heating gain ``q_h`` (F/h with the emitter fully charged)."""

    a_o: float
    c_hm: float = 0.5
    c_mh: float = 0.15
    s: float = 0.5
    phase: float = 3.0
    q_h: float = 7.0

    def model(self) -> tuple[float, ...]:
        """The nine v4 ``HOUSE_KEYS`` values the controller's model holds (the plant's own: a perfect envelope)."""
        return (self.a_o, 0.1, 0.3, self.c_hm, self.c_mh, self.s, self.phase, self.q_h, 7.0)


#: "tight" is the plant of tests/test_predictor_emitter; "leaky" the sim-harness envelope (0.08 /h) with a boiler big
#: enough to hold 70 F at 20 F outdoor.
HOUSES: dict[str, House] = {"tight": House(a_o=0.04, q_h=7.0), "leaky": House(a_o=0.08, q_h=8.0)}


@dataclass(frozen=True)
class Thermostat:
    """A hysteretic thermostat on its own (rounded) reading: heat starts at ``setpoint - on_below`` and stops at
    ``setpoint + off_above``."""

    on_below: float
    off_above: float


THERMOSTATS: dict[str, Thermostat] = {
    "standard": Thermostat(0.5, 0.0),
    "symmetric": Thermostat(0.5, 0.5),
    "wide": Thermostat(1.0, 0.0),
}

#: Emitter time constants above this are underfloor (caps, run minimums); at or below, radiators.
UNDERFLOOR_TAU_H = 3.0
TAUS: tuple[float, ...] = (0.25, 0.5, 1.0, 2.0, 3.0, 4.0, 6.0)
OUTDOORS: tuple[float, ...] = (20.0, 35.0, 50.0)
SETPOINT_F = 70.0


def clock0() -> datetime:
    """The aware clock origin: minute 0 is midnight on the household's clock, Home Assistant's zone (UTC unless
    ``CA_TEST_HA_TZ`` names one, tools/tz_unit_matrix.py). The plant's sun runs on the same clock minutes and
    production reads the hour of the sun from ``dt_util.as_local(now)``, so both see the same hour in any zone
    (Issue #1982)."""
    _production()  # installs the HA stubs, whose dt_util carries Home Assistant's zone
    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    return datetime(2026, 1, 5, 0, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)


def is_underfloor(tau_h: float) -> bool:
    return tau_h > UNDERFLOOR_TAU_H


def _sun(hour: float, phase: float) -> float:
    e = hour - phase
    return math.sin((e - 8.0) * math.pi / 10.0) if 8.0 <= e < 18.0 else 0.0


class Plant:
    """Room ``h``, hidden mass ``m`` and emitter ``e`` at one-minute resolution; the reading is the room in C with
    optional gaussian noise, rounded to ``round_c``, back in F."""

    def __init__(
        self,
        house: House,
        tau_h: float,
        thermostat: Thermostat,
        *,
        rng: random.Random,
        t0: float = SETPOINT_F,
        noise_c: float = 0.0,
        round_c: float = 0.1,
        doors_per_day: float = 0.0,
    ) -> None:
        self.house = house
        self.alpha = math.exp(-(1 / 60.0) / tau_h)
        self.h = self.m = t0
        self.e = 0.0
        self.on = False
        self.rng = rng
        self.noise_c, self.round_c = noise_c, round_c
        self.door_rate = doors_per_day / 1440.0
        self.door_left = 0
        self.thermostat = thermostat
        self.reading = t0

    def _read(self) -> float:
        c = (self.h - 32) / 1.8 + (self.rng.gauss(0, self.noise_c) if self.noise_c else 0.0)
        c = round(c / self.round_c) * self.round_c if self.round_c else c
        return c * 1.8 + 32

    def minute(self, t: int, out: float, setpoint: float) -> bool:
        """The thermostat decides on its reading, then one minute of physics. True when a heat run started."""
        th = self.thermostat
        started = False
        if self.on and self.reading >= setpoint + th.off_above - 1e-9:
            self.on = False
        elif not self.on and self.reading <= setpoint - th.on_below + 1e-9:
            self.on = started = True
        hour = (t % 1440) / 60.0
        win = 0.0
        if self.door_left <= 0 and self.door_rate and self.rng.random() < self.door_rate:
            self.door_left = self.rng.randint(5, 15)
        if self.door_left > 0:
            win = 1.5  # an open door: 0.15 /h more envelope loss for 5-15 minutes
            self.door_left -= 1
        H = self.house
        self.e = self.alpha * self.e + (1 - self.alpha) * H.q_h * (1.0 if self.on else 0.0)
        dh = (H.a_o + 0.1 * win) * (out - self.h) + H.c_hm * (self.m - self.h) + H.s * _sun(hour, H.phase) + self.e
        self.h += dh / 60.0
        self.m += H.c_mh * (self.h - self.m) / 60.0
        self.reading = self._read()
        return started


# --------------------------------------------------------------------------------------------- production shim


@cache
def _production() -> tuple[ModuleType, ModuleType, ModuleType, ModuleType]:
    """``prediction_engines``, ``predictor_emitter``, ``predictor_v4``, ``thermal_lead_time`` (HA stubs installed
    first, so the CLI runs without Home Assistant)."""
    from tools.sim_harness.ha_stubs import install_ha_stubs  # noqa: PLC0415

    install_ha_stubs()
    from custom_components.climate_advisor import (  # noqa: PLC0415
        prediction_engines,
        predictor_emitter,
        predictor_v4,
        thermal_lead_time,
    )

    return prediction_engines, predictor_emitter, predictor_v4, thermal_lead_time


def house_stepper(house: Sequence[float], tau_e: float, *, coast_scale: float = 1.0) -> Any:
    """A production ``prediction_engines.HouseStepper`` over ``house`` / ``tau_e``, wired the way
    ``prediction_engines.control_stepper`` wires an emitter primary. ``coast_scale`` multiplies the coast minutes it
    reports (the early-stop fraction); the peak is unchanged."""
    engines, pe, p4, _tl = _production()
    ht = tuple(house)

    def _step(t: float, mass: float, outdoor: float, win: float, fan: float, hour: float) -> tuple[float, float]:
        res: tuple[float, float] = p4.free_step(ht, t, mass, out=outdoor, win=win, fan=fan, hour=hour)
        return res

    def _step_heat(
        t: float, mass: float, e: float, u: float, outdoor: float, win: float, fan: float, hour: float
    ) -> tuple[float, float, float]:
        res: tuple[float, float, float] = pe.step_heat(
            ht, tau_e, t, mass, e, u, out=outdoor, win=win, fan=fan, hour=hour
        )
        return res

    def _coast(
        t: float, mass: float, e: float, outdoor: float, win: float, fan: float, hour: float
    ) -> tuple[float, float]:
        minutes, peak = pe.coast(ht, tau_e, t, mass, e, out=outdoor, win=win, fan=fan, hour=hour)
        return float(minutes) * coast_scale, float(peak)

    return engines.HouseStepper(
        step=_step,
        heat_gain=max(ht[7], 0.0),
        cool_gain=max(ht[8], 0.0),
        step_heat=_step_heat,
        coast=_coast,
        e_start=0.0,
    )


class Estimator:
    """The controller's view: emitter state filtered from the known duty with the MODEL's time constant, the hidden
    mass filtered from the readings (one-minute versions of ``step_emitter`` / ``step_mass``)."""

    def __init__(self, house: House, tau_model: float, t0: float) -> None:
        self.model = house.model()
        self.tau = tau_model
        self.a = math.exp(-(1 / 60.0) / tau_model)
        self.q = house.q_h
        self.c_mh = house.c_mh
        self.e = 0.0
        self.m = t0
        self.stepper = house_stepper(self.model, tau_model)

    def update(self, on: bool, reading: float) -> None:
        self.e = self.a * self.e + (1 - self.a) * self.q * (1.0 if on else 0.0)
        self.m += self.c_mh * (reading - self.m) / 60.0

    def coast(self, reading: float, out: float, hour: float) -> tuple[float, float]:
        """(minutes, peak) after a stop now, from the production coast."""
        res: tuple[float, float] = self.stepper.coast(reading, self.m, self.e, out, 0.0, 0.0, hour)
        return res


# --------------------------------------------------------------------------------------------- the rules


@dataclass(frozen=True)
class LimiterRule:
    """The plan's overshoot limiter (#1956 v2 items 4 and 11): while heating, when the reading plus ``k`` times the
    predicted rise reaches ``setpoint + margin_f``, lower the target ``lower_f``; restore once the room has peaked
    (``peaked_drop_f`` under its max, after ``min_hold_min``), once it is ``restore_below_f`` under the setpoint, or
    after ``max_hold_min``. Never before the run has lasted the run minimum (radiators / underfloor)."""

    margin_f: float = 0.5
    lower_f: float = 1.0
    peaked_drop_f: float = 0.15
    restore_below_f: float = 0.5
    min_hold_min: int = 15
    max_hold_min: int = 240
    min_run_radiator_min: int = 10
    min_run_underfloor_min: int = 15


@dataclass(frozen=True)
class EarlyStopRule:
    """The bedtime early stop at ``fraction`` of the coast, capped per emitter class. ``apply_k`` multiplies the
    early minutes by the learned correction (the plan says not to; kept to show why)."""

    fraction: float = 0.75
    cap_radiator_min: float = 90.0
    cap_underfloor_min: float = 60.0
    tolerance_f: float = 1.0
    apply_k: bool = False

    def cap(self, tau_h: float) -> float:
        return self.cap_underfloor_min if is_underfloor(tau_h) else self.cap_radiator_min


@dataclass
class Learner:
    """k = EWMA(observed rise / predicted rise) (#1956 Part 2): ratio clamped 0.25-3, k clamped 0.5-1.5, 1.0 until
    ``min_runs`` runs, runs with a predicted rise under ``min_pred_f`` skipped."""

    rate: float = 0.2
    min_runs: int = 5
    lo: float = 0.5
    hi: float = 1.5
    min_pred_f: float = 0.2
    k: float = 1.0
    raw: float = 1.0
    n: int = 0
    history: list[float] = field(default_factory=list)

    def observe(self, predicted: float, observed: float) -> None:
        if predicted < self.min_pred_f:
            return
        r = max(0.25, min(3.0, observed / predicted))
        self.raw += self.rate * (r - self.raw)
        self.n += 1
        self.k = max(self.lo, min(self.hi, self.raw)) if self.n >= self.min_runs else 1.0
        self.history.append(self.k)


#: Observers of the rise after a stop. "smoothed": stop level = 5-minute mean, peak = max of the 10-minute mean, the
#: window ends 15 min after the stop once that mean is 0.25 F under its max. "naive": one reading for each.
OBSERVERS = ("smoothed", "naive")


# --------------------------------------------------------------------------------------------- one run


@dataclass
class HoldResult:
    over_mean: float
    over_max: float
    below05_pct: float
    below10_pct: float
    below_start_pct: float
    heat_h_day: float
    starts_h: float
    actions: int
    k: float
    k_history: list[float]


def hold_run(
    house: House,
    tau_h: float,
    thermostat: Thermostat,
    *,
    out: float | None = None,
    outdoor_fn: Callable[[int], float] | None = None,
    limiter: LimiterRule | None = None,
    learner: Learner | None = None,
    observer: str = "smoothed",
    tau_model: float | None = None,
    days: float = 3.0,
    burn_h: float = 12.0,
    setpoint: float = SETPOINT_F,
    seed: int = 0,
    noise_c: float = 0.0,
    doors_per_day: float = 0.0,
) -> HoldResult:
    """A held setpoint for ``days``; ``limiter`` None = the thermostat alone. Metrics after ``burn_h``: overshoot per
    run (room peak - setpoint, air temperature), % of minutes 0.5 / 1.0 F under the setpoint, heating hours a day,
    starts per hour, limiter actions, the learner's final k."""
    if observer not in OBSERVERS:
        raise ValueError(f"observer must be one of {OBSERVERS}")
    rng = random.Random(seed)
    p = Plant(house, tau_h, thermostat, rng=rng, t0=setpoint, noise_c=noise_c, doors_per_day=doors_per_day)
    est = Estimator(house, tau_model or tau_h, setpoint)
    min_run = 0
    if limiter is not None:
        min_run = limiter.min_run_underfloor_min if is_underfloor(tau_h) else limiter.min_run_radiator_min
    n = int(days * 1440)
    burn = int(burn_h * 60)
    hist: deque[float] = deque(maxlen=10)
    lim_on, lim_max, lim_t = False, -1e9, 0
    run_start = 0
    peaks: list[float] = []
    cur_peak: float | None = None
    stop_t = 0
    stop_rd: float | None = None
    stop_pred = stop_coast = obs_peak = 0.0
    below05 = below10 = below_start = heat_min = starts = actions = 0
    for t in range(n):
        o = outdoor_fn(t) if outdoor_fn else float(out if out is not None else 35.0)
        hour = (t % 1440) / 60.0
        rd = (sum(hist) / len(hist)) if (hist and noise_c) else p.reading  # a 10-minute mean on a noisy sensor
        if limiter is not None and t % 5 == 0:  # the controller's 5-minute cadence
            if lim_on:
                lim_max = max(lim_max, rd)
                if (
                    (t - lim_t >= limiter.min_hold_min and rd < lim_max - limiter.peaked_drop_f)
                    or rd <= setpoint - limiter.restore_below_f
                    or t - lim_t > limiter.max_hold_min
                ):
                    lim_on = False
            elif p.on and t - run_start >= min_run:
                _mins, peak = est.coast(rd, o, hour)
                k = learner.k if learner else 1.0
                if rd + k * (peak - rd) >= setpoint + limiter.margin_f:
                    lim_on, lim_max, lim_t = True, rd, t
                    actions += 1
        target = setpoint - limiter.lower_f if (limiter is not None and lim_on) else setpoint
        was_on = p.on
        started = p.minute(t, o, target)
        if started:
            run_start = t
        est.update(p.on, p.reading)
        if was_on and not p.on:  # a stop: the level and the model's predicted rise from it
            lvl = sum(list(hist)[-5:]) / min(5, len(hist)) if observer == "smoothed" else p.reading
            mins, peak = est.coast(lvl, o, hour)
            stop_rd, stop_pred, stop_coast, obs_peak = lvl, peak - lvl, mins, lvl
            cur_peak, stop_t = p.h, t
        if cur_peak is not None:
            cur_peak = max(cur_peak, p.h)
            if p.on or t - stop_t > 360:
                if t >= burn:
                    peaks.append(cur_peak - setpoint)
                cur_peak = None
        hist.append(p.reading)
        if learner is not None and stop_rd is not None:
            if observer == "smoothed":
                level = sum(list(hist)[-10:]) / min(10, len(hist))
                fallen = t - stop_t >= 15 and level < obs_peak - 0.25
            else:
                level = p.reading
                fallen = level < obs_peak - 0.25
            obs_peak = max(obs_peak, level)
            if p.on or fallen or t - stop_t > stop_coast + 60:
                learner.observe(stop_pred, obs_peak - stop_rd)
                stop_rd = None
        if t >= burn:
            starts += started
            heat_min += p.on
            below05 += p.h < setpoint - 0.5
            below10 += p.h < setpoint - 1.0
            below_start += p.h < setpoint - thermostat.on_below
    hrs = (n - burn) / 60.0
    nan = float("nan")
    return HoldResult(
        over_mean=statistics.mean(peaks) if peaks else nan,
        over_max=max(peaks) if peaks else nan,
        below05_pct=100 * below05 / (hrs * 60),
        below10_pct=100 * below10 / (hrs * 60),
        below_start_pct=100 * below_start / (hrs * 60),
        heat_h_day=heat_min / hrs * 24 / 60,
        starts_h=starts / hrs,
        actions=actions,
        k=learner.k if learner else 1.0,
        k_history=list(learner.history) if learner else [],
    )


@dataclass
class DropResult:
    at_drop: float  # room at the drop - setpoint (F)
    min_pre: float  # lowest room in the 4 h before the drop - setpoint
    heat_min: int  # heating minutes from 4 h before to 3 h after the drop
    below10_min: int  # minutes under setpoint - 1 in the 4 h before the drop
    below_band_min: int  # minutes 0.5 F under the thermostat's own start point in the 4 h before the drop
    early_min: int  # how early the target was lowered (0 = not)


#: drop name: (minute of the day, low setpoint)
DROPS: dict[str, tuple[int, float]] = {"bedtime": (22 * 60, 64.0)}


def drop_run(
    house: House,
    tau_h: float,
    thermostat: Thermostat,
    *,
    out: float,
    phase_min: int,
    early: EarlyStopRule | None,
    k: float = 1.0,
    tau_model: float | None = None,
    drop: str = "bedtime",
    setpoint: float = SETPOINT_F,
    burn_min: int = 1440,
    seed: int = 0,
) -> DropResult:
    """A day held at ``setpoint`` then a scheduled drop; ``phase_min`` shifts where in the thermostat's cycle the drop
    lands (the run is ``burn_min + phase_min`` minutes before it). ``early`` None = no early stop. Every 5 minutes
    inside the cap the production ``emitter_stop_early_minutes`` (stepper coast scaled by the fraction) says how early
    it may stop; once the drop is that close the target falls to the low setpoint."""
    _engines, _pe, _p4, tl = _production()
    dmin, low = DROPS[drop]
    tdrop = burn_min + phase_min
    offset = (dmin - tdrop) % 1440  # plant minute t is clock minute t + offset
    rng = random.Random(seed)
    p = Plant(house, tau_h, thermostat, rng=rng, t0=setpoint)
    est = Estimator(house, tau_model or tau_h, setpoint)
    scaled = house_stepper(est.model, est.tau, coast_scale=early.fraction) if early is not None else None
    cap = early.cap(tau_h) if early is not None else 0.0
    early_at: int | None = None
    rec: list[tuple[float, bool]] = []
    origin = clock0()
    for t in range(tdrop + 180):
        clock = t + offset
        target = low if t >= tdrop else setpoint
        if early is not None and early_at is None and t < tdrop and t % 5 == 0 and tdrop - t <= cap:
            now = origin + timedelta(minutes=clock)
            mins = tl.emitter_stop_early_minutes(
                scaled,
                indoor=p.reading,
                comfort_floor=setpoint,
                tolerance_f=early.tolerance_f,
                outdoor_at=lambda _ts: out,
                now=now,
                minutes_to_drop=float(tdrop - t),
                max_early=cap,
            )
            if early.apply_k:
                mins *= k
            if mins > 0 and tdrop - t <= mins:
                early_at = t
        if early_at is not None:
            target = low
        p.minute(clock, out, target)
        est.update(p.on, p.reading)
        rec.append((p.h, p.on))
    pre = [h for h, _on in rec[tdrop - 240 : tdrop]]
    return DropResult(
        at_drop=rec[tdrop][0] - setpoint,
        min_pre=min(pre) - setpoint,
        heat_min=sum(1 for _h, on in rec[tdrop - 240 :] if on),
        below10_min=sum(1 for h in pre if h < setpoint - 1.0),
        below_band_min=sum(1 for h in pre if h < setpoint - thermostat.on_below - 0.5),
        early_min=tdrop - early_at if early_at is not None else 0,
    )


# --------------------------------------------------------------------------------------------- grids and summaries


def outdoor_wave(seed: int) -> Callable[[int], float]:
    """A daily 9 F swing around 33 F plus a slow 3.7-day 6 F wave (the learning runs' weather)."""
    rng = random.Random(seed)
    wave = rng.uniform(0, 6.28)

    def _out(t: int) -> float:
        return (
            33.0
            + 9.0 * math.sin((t / 60.0 - 9.0) / 24 * 2 * math.pi)
            + 6 * math.sin(t / 1440 * 2 * math.pi / 3.7 + wave)
        )

    return _out


@dataclass
class LimiterSummary:
    cells: int
    over_mean: float
    over_worst: float
    comfort_loss_pp_worst: float
    comfort_loss_band_pp_worst: float
    starts_h_worst: float
    starts_h_extra_worst: float  # starts per hour the limiter adds to the same cell's thermostat alone
    base_over_mean: float  # the thermostat alone
    heat_change_pct_mean: float


def limiter_grid(
    *,
    taus: Sequence[float] = TAUS,
    thermostats: Sequence[str] = tuple(THERMOSTATS),
    houses: Sequence[str] = tuple(HOUSES),
    outdoors: Sequence[float] = OUTDOORS,
    rule: LimiterRule | None = None,
    days: float = 3.0,
) -> LimiterSummary:
    """The limiter against the thermostat alone over a grid. Comfort loss is the rise in % of minutes 0.5 F under the
    setpoint (percentage points) against the same cell without the limiter; the band measure counts minutes under the
    thermostat's own start point (``setpoint - on_below``) instead, which is the same for a 0.5 F thermostat."""
    rule = rule or LimiterRule()
    rows: list[tuple[HoldResult, HoldResult]] = []
    for th in thermostats:
        for hn in houses:
            for tau in taus:
                for out in outdoors:
                    base = hold_run(HOUSES[hn], tau, THERMOSTATS[th], out=out, days=days)
                    lim = hold_run(HOUSES[hn], tau, THERMOSTATS[th], out=out, limiter=rule, days=days)
                    rows.append((lim, base))
    return LimiterSummary(
        cells=len(rows),
        over_mean=statistics.mean(r.over_mean for r, _b in rows),
        over_worst=max(r.over_max for r, _b in rows),
        comfort_loss_pp_worst=max(r.below05_pct - b.below05_pct for r, b in rows),
        comfort_loss_band_pp_worst=max(r.below_start_pct - b.below_start_pct for r, b in rows),
        starts_h_worst=max(r.starts_h for r, _b in rows),
        starts_h_extra_worst=max(r.starts_h - b.starts_h for r, b in rows),
        base_over_mean=statistics.mean(b.over_mean for _r, b in rows),
        heat_change_pct_mean=statistics.mean(100 * (r.heat_h_day / b.heat_h_day - 1) for r, b in rows),
    )


@dataclass
class EarlyStopSummary:
    events: int
    stopped: int
    early_min_mean: float
    heat_saved_min_mean: float
    at_drop_worst: float
    base_at_drop_worst: float
    below10_extra_min_worst: int
    at_drop_band_worst: float  # room at the drop - the thermostat's own start point (setpoint - on_below)
    below_band_extra_min_worst: int


def early_stop_grid(
    *,
    taus: Sequence[float] = TAUS,
    thermostats: Sequence[str] = ("standard",),
    houses: Sequence[str] = tuple(HOUSES),
    outdoors: Sequence[float] = OUTDOORS,
    phases: Sequence[int] = tuple(range(0, 180, 15)),
    rule: EarlyStopRule | None = None,
    tau_err: float = 0.0,
    k: float = 1.0,
) -> EarlyStopSummary:
    """The bedtime early stop against no early stop, the drop landing at each ``phases`` minute of the cycle. The
    model's time constant is ``tau * (1 + tau_err)``."""
    rule = rule or EarlyStopRule()
    rows: list[tuple[DropResult, DropResult]] = []
    ons: list[float] = []
    for th in thermostats:
        for hn in houses:
            for tau in taus:
                for out in outdoors:
                    for ph in phases:
                        kw: dict[str, Any] = dict(out=out, phase_min=ph, tau_model=tau * (1 + tau_err))
                        b = drop_run(HOUSES[hn], tau, THERMOSTATS[th], early=None, **kw)
                        r = drop_run(HOUSES[hn], tau, THERMOSTATS[th], early=rule, k=k, **kw)
                        rows.append((r, b))
                        ons.append(THERMOSTATS[th].on_below)
    return EarlyStopSummary(
        events=len(rows),
        stopped=sum(1 for r, _b in rows if r.early_min > 0),
        early_min_mean=statistics.mean(r.early_min for r, _b in rows),
        heat_saved_min_mean=statistics.mean(b.heat_min - r.heat_min for r, b in rows),
        at_drop_worst=min(r.at_drop for r, _b in rows),
        base_at_drop_worst=min(b.at_drop for _r, b in rows),
        below10_extra_min_worst=max(r.below10_min - b.below10_min for r, b in rows),
        at_drop_band_worst=min(r.at_drop + on for (r, _b), on in zip(rows, ons, strict=True)),
        below_band_extra_min_worst=max(r.below_band_min - b.below_band_min for r, b in rows),
    )


def learn_k(
    tau_h: float,
    *,
    tau_err: float = 0.0,
    observer: str = "smoothed",
    noisy: bool = False,
    days: float = 20.0,
    seed: int = 7,
    house: str = "tight",
) -> float:
    """The k a learner settles on over ``days`` of a held setpoint under a varying outdoor temperature with the default
    limiter acting (noisy: 0.05 C sensor noise and four door openings a day): the mean of k over the second half of
    the observed runs (one EWMA value jitters with the last few runs)."""
    learner = Learner()
    hold_run(
        HOUSES[house],
        tau_h,
        THERMOSTATS["standard"],
        outdoor_fn=outdoor_wave(seed),
        limiter=LimiterRule(),
        learner=learner,
        observer=observer,
        tau_model=tau_h * (1 + tau_err),
        days=days,
        seed=seed,
        noise_c=0.05 if noisy else 0.0,
        doors_per_day=4.0 if noisy else 0.0,
    )
    late = learner.history[len(learner.history) // 2 :]
    return statistics.mean(late) if late else learner.k


#: The bounds the #1956 defaults meet over the full grid (the CLI's --check; the unit test pins a subset).
BOUNDS: dict[str, float] = {
    "limiter_over_mean_max": 0.6,
    "limiter_over_worst_max": 1.0,
    "limiter_comfort_loss_pp_max": 2.5,  # on the thermostat's own band (minutes under its start point)
    "limiter_starts_h_max": 1.0,
    "early_at_drop_band_worst_min": -0.75,  # room at the drop vs the thermostat's start point (-1.25 F at 0.5 F)
    "early_below_band_extra_min_max": 20.0,  # extra minutes 0.5 F under that start point before the drop
}


def check(lim: Sequence[LimiterSummary], early: Sequence[EarlyStopSummary]) -> list[str]:
    """The BOUNDS a sweep breaks, one line each (empty = all met)."""
    bad: list[str] = []
    for s in lim:
        if s.over_mean > BOUNDS["limiter_over_mean_max"]:
            bad.append(f"limiter mean overshoot {s.over_mean:.2f} F > {BOUNDS['limiter_over_mean_max']}")
        if s.over_worst > BOUNDS["limiter_over_worst_max"]:
            bad.append(f"limiter worst overshoot {s.over_worst:.2f} F > {BOUNDS['limiter_over_worst_max']}")
        if s.comfort_loss_band_pp_worst > BOUNDS["limiter_comfort_loss_pp_max"]:
            bad.append(
                f"limiter comfort loss {s.comfort_loss_band_pp_worst:.2f} pp > {BOUNDS['limiter_comfort_loss_pp_max']}"
            )
        if s.starts_h_worst > BOUNDS["limiter_starts_h_max"]:
            bad.append(f"limiter starts {s.starts_h_worst:.2f}/h > {BOUNDS['limiter_starts_h_max']}")
    for e in early:
        if e.at_drop_band_worst < BOUNDS["early_at_drop_band_worst_min"]:
            bad.append(
                f"early stop worst room at drop {e.at_drop_band_worst:+.2f} F from the thermostat's start point < "
                f"{BOUNDS['early_at_drop_band_worst_min']}"
            )
        if e.below_band_extra_min_worst > BOUNDS["early_below_band_extra_min_max"]:
            bad.append(
                f"early stop +{e.below_band_extra_min_worst} min under the band > "
                f"{BOUNDS['early_below_band_extra_min_max']}"
            )
    return bad


def _classes(taus: Sequence[float]) -> list[tuple[str, list[float]]]:
    return [
        ("radiator", [t for t in taus if not is_underfloor(t)]),
        ("underfloor", [t for t in taus if is_underfloor(t)]),
    ]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument("--quick", action="store_true", help="a small grid instead of the full one")
    ap.add_argument("--json", metavar="FILE", help="write the summaries as JSON")
    ap.add_argument("--check", action="store_true", help="exit 1 when a default breaks BOUNDS")
    args = ap.parse_args(argv)
    t0 = time.monotonic()
    taus = (0.5, 2.0, 4.0) if args.quick else TAUS
    outs = (20.0, 50.0) if args.quick else OUTDOORS
    phases = tuple(range(0, 180, 45)) if args.quick else tuple(range(0, 180, 15))
    days = 10.0 if args.quick else 30.0
    report: dict[str, Any] = {"limiter": {}, "early_stop": {}, "learning": {}, "early_stop_with_k": {}}
    lim: list[LimiterSummary] = []
    for cls, sel in _classes(taus):
        for th in THERMOSTATS:
            s = limiter_grid(taus=sel, thermostats=(th,), outdoors=outs)
            lim.append(s)
            report["limiter"][f"{cls}/{th}"] = asdict(s)
            print(
                f"limiter {cls:10s} {th:9s} | over mean {s.over_mean:.2f} (none {s.base_over_mean:.2f}) worst "
                f"{s.over_worst:.2f} F | comfort loss worst {s.comfort_loss_pp_worst:+.2f} pp (band "
                f"{s.comfort_loss_band_pp_worst:+.2f}) | starts worst {s.starts_h_worst:.2f}/h "
                f"(+{s.starts_h_extra_worst:.2f}) | heat {s.heat_change_pct_mean:+.1f}%"
            )
    early: list[EarlyStopSummary] = []
    for cls, sel in _classes(taus):
        for th in THERMOSTATS:
            e = early_stop_grid(taus=sel, thermostats=(th,), outdoors=outs, phases=phases)
            early.append(e)
            report["early_stop"][f"{cls}/{th}"] = asdict(e)
            print(
                f"early   {cls:10s} {th:9s} | stopped {e.stopped}/{e.events} mean {e.early_min_mean:.0f} min | "
                f"saved {e.heat_saved_min_mean:.1f} heat-min | at drop worst {e.at_drop_worst:+.2f} F (none "
                f"{e.base_at_drop_worst:+.2f}), +{e.below10_extra_min_worst} min under setpoint-1 | band "
                f"{e.at_drop_band_worst:+.2f} F, +{e.below_band_extra_min_worst} min"
            )
    for tau in (1.0, 4.0) if args.quick else (0.5, 1.0, 2.0, 4.0):
        for err in (-0.5, 0.0, 0.5):
            row = {
                f"{obs}/{'noisy' if nz else 'clean'}": learn_k(tau, tau_err=err, observer=obs, noisy=nz, days=days)
                for obs in OBSERVERS
                for nz in (False, True)
            }
            report["learning"][f"{tau}/{err:+.2f}"] = row
            print(f"learning tau {tau:4.2f} h model {err:+.2f} | " + " ".join(f"{k}={v:.2f}" for k, v in row.items()))
            k = row["smoothed/clean"]
            plain = early_stop_grid(taus=(tau,), outdoors=outs, phases=phases, tau_err=err, k=k)
            with_k = early_stop_grid(
                taus=(tau,), outdoors=outs, phases=phases, tau_err=err, k=k, rule=EarlyStopRule(apply_k=True)
            )
            report["early_stop_with_k"][f"{tau}/{err:+.2f}"] = {
                "k": k,
                "plain": asdict(plain),
                "with_k": asdict(with_k),
            }
            print(
                f"  early stop k={k:.2f}: worst at drop {plain.at_drop_worst:+.2f} F without k, "
                f"{with_k.at_drop_worst:+.2f} F with k"
            )
    bad = check(lim, early)
    report["violations"] = bad
    report["seconds"] = round(time.monotonic() - t0, 1)
    print(f"{len(bad)} bound(s) broken in {report['seconds']} s" + "".join(f"\n  {b}" for b in bad))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
    return 1 if (args.check and bad) else 0


if __name__ == "__main__":
    sys.exit(main())
