"""Issue #1987: the Heating demand sensor's numbers, against a one-minute plant and the real nightly fits.

Occupant question: when an automation turns the heating to the published percent, is the percent right, does the room
stay at its target, and is the sensor empty whenever the percent would be wrong?

Two grids:

* :func:`run_fit_case` builds days of history from a plant that is messier than the fitted model (a second heavy mass,
  cloudy and sunny days, evening guests, a rounded sensor), runs the production nightly fit on it (v4 for forced air,
  the emitter model for radiators and floors), and compares the published steady percent with the output the plant
  really needs at 20-55 F outside. ``kind``: ``onoff`` heating; ``mod``, a device that modulates and whose output
  Climate Advisor sees; ``blind``, a device that modulates while Climate Advisor counts any heating as full output. It
  picks ``heating_demand.ERROR_LIMIT_PTS`` and ``FLAT_OUT_LIMIT``.
* :func:`run_follow_case` lets a device give exactly the published percent for ten days with a house model that is off
  (heat loss and output), and scores how far the room strays. It picks ``heating_demand.ROOM_GAIN_PCT_PER_F``.

``python -m tools.sim_harness.heating_demand_sweep`` prints both (about 15 minutes on 4 cores; ``--quick`` one seed).
The pinned cases are in ``tests/test_heating_demand_1987.py``.
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from multiprocessing import Pool

if "homeassistant" not in sys.modules:  # run as a tool: no Home Assistant in this environment
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

from custom_components.climate_advisor import heating_demand as hd
from custom_components.climate_advisor import predictor_emitter, predictor_v4

SENSOR = "sensor.room"
T0 = datetime(2026, 1, 5, tzinfo=UTC)
DAY_F = 70.0
#: name -> (heat loss per hour per °F, full output in °F per hour)
HOUSES = {"tight": (0.03, 2.4), "mid": (0.045, 3.2), "leaky": (0.07, 5.0)}
_C_HM, _C_MH, _SUN = 0.4, 0.08, 0.7
_MIN = 1.0 / 60.0
OUTDOORS = tuple(range(20, 56, 5))


@dataclass(frozen=True)
class FitCase:
    kind: str  # onoff | mod | blind
    house: str
    tau_h: float
    setback_f: float
    days: int
    seed: int = 1


@dataclass(frozen=True)
class FitResult:
    case: FitCase
    mean_error: float  # points, over OUTDOORS and the day and night targets
    max_error: float
    q_h: float
    check: dict[str, float | None]
    why_empty: str | None  # heating_demand's reason, None when the number is published


def _outdoor(day: int, hour: float, seed: int) -> float:
    def base(i: int) -> float:
        return 36 + 10 * math.sin(i / 2.5 + seed) + random.Random(seed * 1000 + i).uniform(-5, 5)

    x = hour / 24
    return base(day) * (1 - x) + base(day + 1) * x + 6 * math.sin((hour - 9) / 24 * 2 * math.pi)


class _Plant:
    """Room, light mass, heavy mass and emitter, stepped one minute at a time."""

    def __init__(self, house: str, tau_h: float, seed: int) -> None:
        self.a_o, self.q = HOUSES[house]
        self.alpha = math.exp(-_MIN / tau_h)
        self.seed = seed
        self.room = self.mass = self.heavy = DAY_F
        self.emitter = 0.0

    def step(self, day: int, hour: float, outdoor: float, output: float) -> None:
        self.emitter = self.alpha * self.emitter + (1 - self.alpha) * self.q * output
        cloud = random.Random(self.seed * 77 + day).uniform(0.1, 1.3)
        sun = cloud * math.sin((hour - 10) * math.pi / 10) if 10 <= hour < 20 else 0.0
        gains = 0.5 if 17 <= hour < 21 else 0.1
        d_room = (
            self.a_o * (outdoor - self.room)
            + _C_HM * (self.mass - self.room)
            + 0.15 * (self.heavy - self.room)
            + _SUN * sun
            + gains
            + self.emitter
        )
        self.heavy += 0.012 * (self.room - self.heavy) * _MIN
        self.mass += _C_MH * (self.room - self.mass) * _MIN
        self.room += d_room * _MIN


def _target(hour: float, setback_f: float) -> float:
    return DAY_F - setback_f if hour >= 22 or hour < 6 else DAY_F


def history(case: FitCase) -> list[predictor_v4.V4Sample]:
    """The 15-minute history Climate Advisor would have of this home."""
    plant = _Plant(case.house, case.tau_h, case.seed)
    noise = random.Random(case.seed)
    out: list[predictor_v4.V4Sample] = []
    on, acc = False, 0.0
    for m in range(case.days * 1440):
        day, minute = divmod(m, 1440)
        hour = minute / 60
        outdoor, target = _outdoor(day, hour, case.seed), _target(hour, case.setback_f)
        if m % 15 == 0:
            duty, acc = acc / 15, 0.0
            out.append(
                predictor_v4.V4Sample(
                    ts=T0 + timedelta(minutes=m),
                    outdoor_f=outdoor,
                    forecast_outdoor_f=outdoor,
                    hvac_action="heating" if (on if case.kind == "onoff" else duty > 0) else "idle",
                    fan_running=False,
                    windows_open=False,
                    heat_sp_f=target,
                    cool_sp_f=None,
                    readings={SENSOR: round(plant.room + noise.gauss(0, 0.04), 1), predictor_v4.CA_NODE: plant.room},
                    heat_duty=float(duty > 0) if case.kind == "blind" else duty,
                    cool_duty=0.0,
                )
            )
        if case.kind == "onoff":
            reading = round(plant.room * 5) / 5
            on = reading < target + 0.4 if on else reading <= target - 0.4
            output = float(on)
        else:
            want = plant.a_o * (target - outdoor) / plant.q * 1.15 + 0.25 * (target - plant.room)
            output = 0.0 if want < 0.05 else min(1.0, want)
        acc += output
        plant.step(day, hour, outdoor, output)
    return out


def run_fit_case(case: FitCase) -> FitResult:
    samples = history(case)
    fit = predictor_v4.fit if case.tau_h < 0.1 else predictor_emitter.fit
    model = fit(
        samples, primary=SENSOR, tz=UTC, now=samples[-1].ts, **({"sensors": [SENSOR]} if case.tau_h < 0.1 else {})
    )
    house = {k: float(model.house[k]) for k in predictor_v4.HOUSE_KEYS}
    a_o, q = HOUSES[case.house]
    errors = []
    for target in (DAY_F, DAY_F - case.setback_f):
        for outdoor in OUTDOORS:
            published = min(1.0, max(0.0, hd.steady_share(house, target, outdoor, 0.0)))
            errors.append(abs(published - min(1.0, max(0.0, (a_o * (target - outdoor) - 0.1) / q))) * 100)
    check = hd.energy_check(samples, house, primary=SENSOR, tz=UTC)
    return FitResult(
        case, statistics.mean(errors), max(errors), house["q_h"], check, hd.not_learned_reason(house, check)
    )


def fit_grid(kinds: Iterable[str] = ("onoff", "mod", "blind"), seeds: Iterable[int] = (1, 2, 3, 4)) -> list[FitCase]:
    return [
        FitCase(kind, house, tau, setback, days, seed)
        for kind in kinds
        for house in HOUSES
        for tau in (0.03, 1.0, 4.0)
        for setback in (0.0, 6.0)
        for days in (7, 14)
        for seed in seeds
    ]


@dataclass(frozen=True)
class FollowCase:
    gain: float
    tau_h: float
    setback_f: float = 0.0
    loss_error: float = 1.0  # the model's heat loss as a multiple of the plant's
    house: str = "mid"
    seed: int = 1
    update_min: int = 5


@dataclass(frozen=True)
class FollowResult:
    case: FollowCase
    mean_off_f: float  # average size of (room - target) away from the hours after a target change
    worst_off_f: float
    swing_pct: float  # average change of the published percent per hour


def run_follow_case(case: FollowCase, days: int = 10) -> FollowResult:
    plant = _Plant(case.house, case.tau_h, case.seed)
    house = {"a_o": plant.a_o * case.loss_error, "s": _SUN * 0.7, "phase": 2.0, "q_h": plant.q}
    percent, last_hour, off, moves = 0.0, 0.0, [], []
    for m in range(days * 1440):
        day, minute = divmod(m, 1440)
        hour = minute / 60
        outdoor, target = _outdoor(day, hour, case.seed), _target(hour, case.setback_f)
        if m % case.update_min == 0:
            percent = round(
                hd.demand_percent(
                    house, target=target, indoor=round(plant.room, 1), outdoor=outdoor, hour=hour, gain=case.gain
                )
            )
        plant.step(day, hour, outdoor, percent / 100)
        if day >= 2:
            # after a target change the room needs hours whatever the gain is; score the settled part
            if case.setback_f == 0 or 12 <= hour < 22:
                off.append(abs(plant.room - target))
            if m % 60 == 0:
                moves.append(abs(percent - last_hour))
        if m % 60 == 0:
            last_hour = percent
    return FollowResult(case, statistics.mean(off), max(off), statistics.mean(moves))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="one seed")
    parser.add_argument("--follow-only", action="store_true")
    args = parser.parse_args()
    with Pool(4) as pool:
        print("Room correction: room minus target, by gain (% per F)")
        for tau in (0.03, 1.0, 4.0, 6.0):
            for setback in (0.0, 6.0):
                for gain in (0, 5, 10, 15, 20, 25, 40, 80):
                    cases = [
                        FollowCase(gain, tau, setback, err, home, seed)
                        for err in (0.75, 1.0, 1.25)
                        for home in HOUSES
                        for seed in (1, 2)
                    ]
                    rows = pool.map(run_follow_case, cases)
                    print(
                        f"tau={tau:<4} setback={setback:.0f} gain={gain:<3}"
                        f" mean={statistics.mean(r.mean_off_f for r in rows):.2f}"
                        f" worst home={max(r.mean_off_f for r in rows):.2f}"
                        f" worst={max(r.worst_off_f for r in rows):.2f}"
                        f" change/h={statistics.mean(r.swing_pct for r in rows):.1f}"
                    )
        if args.follow_only:
            return
        results = pool.map(run_fit_case, fit_grid(seeds=(1,) if args.quick else (1, 2, 3, 4)), chunksize=1)
    print("Nightly fits: published against needed output (points)")
    for kind in ("onoff", "mod", "blind"):
        rows = [r for r in results if r.case.kind == kind]
        shown = [r for r in rows if r.why_empty is None]
        print(
            f"{kind}: {len(shown)}/{len(rows)} published; mean error {statistics.mean(r.mean_error for r in rows):.1f},"
            f" published worst {max((r.mean_error for r in shown), default=0.0):.1f},"
            f" largest check error {max((r.check['error_pts'] or 0.0 for r in shown), default=0.0):.1f}"
        )
        for r in sorted(rows, key=lambda r: -r.mean_error)[:8]:
            print("  ", r)


if __name__ == "__main__":
    main()
