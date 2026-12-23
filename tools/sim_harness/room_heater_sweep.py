"""Issue #2009: which forecast model suits one heater without ducts, on a two-room, one-minute plant.

Occupant question: a gas wall heater, pellet stove or plug-in heater warms its own room first and the rest of the home
slowly. Is the home predicted best by the standard model (v4) or by the radiator / underfloor model, when the zone's
temperature is the heater's room, and when it is an average of several rooms?

The plant is messier than either model: the heater warms its own room through its hot body (``tau_h``), the other
rooms only through the doorways, each part has its own thermal mass, and the history has cloudy and sunny days, guests
and a rounded sensor. Both production fits run on the same history; the last days are held back and both models
predict them from the same starting points (:func:`run_case`).

``python -m tools.sim_harness.room_heater_sweep`` prints the grid (a few minutes on 4 cores; ``--quick`` one seed).
The pinned cases are in ``tests/test_room_heater_2009.py``.
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, timedelta
from multiprocessing import Pool

if "homeassistant" not in sys.modules:  # run as a tool: no Home Assistant in this environment
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

from custom_components.climate_advisor import predictor_emitter, predictor_v4
from tools.sim_harness.heating_demand_sweep import DAY_F, SENSOR, T0, _outdoor, _target

#: name -> hours the heater keeps giving off heat (one time constant)
HEATERS = {"electric": 0.05, "gas wall heater": 0.25, "pellet stove": 0.75, "heavy stove": 1.5}
#: the zone's temperature: the heater's own room, or 40 % that room and 60 % the others (the reporter's average)
SENSORS = {"heater room": 1.0, "average": 0.4}
LEADS_H = (1, 4, 12)
_MIN = 1.0 / 60.0
_HOLDOUT_DAYS = 4


@dataclass(frozen=True)
class Case:
    heater: str
    sensor: str
    setback_f: float
    seed: int = 1
    days: int = 14
    doorway: float = 1.2  # heat exchanged between the heater's room and the others, per hour


@dataclass(frozen=True)
class Result:
    case: Case
    v4_mae: dict[int, float]
    emitter_mae: dict[int, float]
    flat_mae: dict[int, float]
    tau_h: float
    confidence: tuple[str, str]
    far_gap_f: float  # the other rooms minus the heater's room, on average


def history(case: Case) -> tuple[list[predictor_v4.V4Sample], float]:
    """The 15-minute history of the home, and how much cooler its other rooms are on average."""
    tau, share = HEATERS[case.heater], SENSORS[case.sensor]
    alpha = math.exp(-_MIN / tau)
    noise = random.Random(case.seed)
    near = far = near_mass = far_mass = DAY_F
    body = acc = 0.0
    on = False
    out: list[predictor_v4.V4Sample] = []
    gaps = []
    for m in range((case.days + _HOLDOUT_DAYS) * 1440):
        day, minute = divmod(m, 1440)
        hour = minute / 60
        outdoor, target = _outdoor(day, hour, case.seed), _target(hour, case.setback_f)
        zone = share * near + (1 - share) * far
        if m % 15 == 0:
            duty, acc = acc / 15, 0.0
            out.append(
                predictor_v4.V4Sample(
                    ts=T0 + timedelta(minutes=m),
                    outdoor_f=outdoor,
                    forecast_outdoor_f=outdoor,
                    hvac_action="heating" if on else "idle",
                    fan_running=False,
                    windows_open=False,
                    heat_sp_f=target,
                    cool_sp_f=None,
                    readings={SENSOR: round(zone + noise.gauss(0, 0.04), 1), predictor_v4.CA_NODE: zone},
                    heat_duty=duty,
                    cool_duty=0.0,
                )
            )
            gaps.append(far - near)
        reading = round(zone * 5) / 5
        on = reading < target + 0.4 if on else reading <= target - 0.4
        acc += on
        # q: about what holds the home at 70 F when it is 0 F outside, all of it given to the heater's room
        body = alpha * body + (1 - alpha) * 7.5 * on
        cloud = random.Random(case.seed * 77 + day).uniform(0.1, 1.3)
        sun = cloud * math.sin((hour - 10) * math.pi / 10) if 10 <= hour < 20 else 0.0
        gains = 0.5 if 17 <= hour < 21 else 0.1
        d_near = 0.045 * (outdoor - near) + case.doorway * (far - near) + 0.4 * (near_mass - near) + 0.5 * sun
        # the other rooms hold 1.5 times as much air as the heater's room
        d_far = 0.045 * (outdoor - far) + case.doorway / 1.5 * (near - far) + 0.4 * (far_mass - far) + 0.5 * sun
        near_mass += 0.08 * (near - near_mass) * _MIN
        far_mass += 0.08 * (far - far_mass) * _MIN
        near += (d_near + body + gains) * _MIN
        far += (d_far + 0.1) * _MIN
    return out, statistics.mean(gaps)


def run_case(case: Case) -> Result:
    samples, gap = history(case)
    cut = case.days * 96
    train = samples[:cut]
    now = train[-1].ts
    v4 = predictor_v4.fit(train, primary=SENSOR, sensors=[SENSOR], tz=UTC, now=now)
    em = predictor_emitter.fit(train, primary=SENSOR, tz=UTC, now=now)
    err: dict[str, dict[int, list[float]]] = {k: {h: [] for h in LEADS_H} for k in ("v4", "em", "flat")}
    mass_v4 = mass_em = emitter = None
    run_min = 0.0
    for i, sm in enumerate(samples):
        mass_v4 = predictor_v4.step_mass(v4, mass_f=mass_v4, readings=sm.readings)
        mass_em = predictor_emitter.step_mass(em, mass_f=mass_em, reading=sm.readings[SENSOR])
        emitter = predictor_emitter.step_emitter(em, emitter_f=emitter, sample=sm)
        run_min = run_min + 15 if sm.hvac_action == "heating" else 0.0
        if i < cut or (i - cut) % 6 or i + LEADS_H[-1] * 4 >= len(samples):
            continue
        inputs = [
            predictor_v4.V4Input(ts=s.ts, outdoor_f=s.outdoor_f, heat_sp_f=s.heat_sp_f, cool_sp_f=None)
            for s in samples[i + 1 : i + 1 + LEADS_H[-1] * 4]
        ]
        shared = {"now": sm.ts, "inputs": inputs, "tz": UTC, "outdoor_now_f": sm.outdoor_f, "run_elapsed_min": run_min}
        shared |= {"forecast_now_f": sm.outdoor_f, "hvac_action_now": sm.hvac_action}
        pv = (predictor_v4.predict(v4, readings=sm.readings, mass_f=mass_v4, **shared) or {}).get(SENSOR)
        pe = predictor_emitter.predict(em, reading=sm.readings[SENSOR], mass_f=mass_em, emitter_f=emitter, **shared)
        for h in LEADS_H:
            actual = samples[i + h * 4].readings[SENSOR]
            err["flat"][h].append(abs(sm.readings[SENSOR] - actual))
            if pv and pe:
                err["v4"][h].append(abs(pv[h * 4 - 1][1] - actual))
                err["em"][h].append(abs(pe[h * 4 - 1][1] - actual))
    mae = {k: {h: statistics.mean(v) if v else math.nan for h, v in by.items()} for k, by in err.items()}
    return Result(
        case, mae["v4"], mae["em"], mae["flat"], float(em.house["tau_e"]), (v4.confidence, em.confidence), gap
    )


def grid(seeds: Sequence[int] = (1, 2, 3)) -> list[Case]:
    return [
        Case(heater, sensor, setback, seed)
        for heater in HEATERS
        for sensor in SENSORS
        for setback in (0.0, 6.0)
        for seed in seeds
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="one seed")
    seeds = (1,) if parser.parse_args().quick else (1, 2, 3)
    with Pool(4) as pool:
        rows = pool.map(run_case, grid(seeds), chunksize=1)
    print("average error in F at 1 / 4 / 12 h: standard model, radiator model, no change")
    for start in range(0, len(rows), len(seeds)):
        group = rows[start : start + len(seeds)]
        c = group[0].case

        def show(pick: str, group: Sequence[Result] = group) -> str:
            return " ".join(f"{statistics.mean(getattr(r, pick)[h] for r in group):.2f}" for h in LEADS_H)

        print(
            f"{c.heater:<16}{c.sensor:<12}setback={c.setback_f:.0f}  {show('v4_mae')} | {show('emitter_mae')} |"
            f" {show('flat_mae')}  learned {statistics.mean(r.tau_h for r in group):.2f} h (real {HEATERS[c.heater]}),"
            f" other rooms {statistics.mean(r.far_gap_f for r in group):+.1f} F, {group[0].confidence}"
        )


if __name__ == "__main__":
    main()
