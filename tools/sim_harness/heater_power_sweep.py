"""A simulated room with an electric heater whose setting changes: what each way of recording its output learns (#2149).

Run: ``python -m tools.sim_harness.heater_power_sweep [--seeds 3] [--days 21] [--case NAME ...]``

The plant is a one-minute room with hidden mass, a thermostat that switches a smart plug, and a plug whose reading is a
minute late and 1 % noisy. The rows are the ones Climate Advisor writes: each 30 minutes, at each start and stop, and on
the 5-minute tick when ``heating_output.needs_row`` says so. Four treatments of the SAME evening:

* ``none``     today without Heating Output: every heating minute is full power;
* ``percent``  today with a template that divides by the heater's true highest setting;
* ``watts``    the power sensor itself (this feature);
* ``top``      the same, learned at the highest setting instead of the usual one (the alternative that was not taken).

Reported against the plant at the setting in use at the end: the room after 1 h and 3 h of heating, the heating rate,
and the time a 2 degree F pre-heat takes. Temperatures in degrees F.
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from .ha_stubs import install_ha_stubs

install_ha_stubs()

from custom_components.climate_advisor import heater_power as hp  # noqa: E402
from custom_components.climate_advisor import heating_output as ho  # noqa: E402
from custom_components.climate_advisor import predictor_v4 as p4  # noqa: E402
from custom_components.climate_advisor import v4_shadow  # noqa: E402

T0 = datetime(2026, 1, 5, tzinfo=UTC)
A_O, C_HM, C_MH, DEG_PER_KWH = 0.05, 0.35, 0.07, 4.0  # leak, mass coupling, degrees F per hour per kW


def deg_per_w(size_w: float) -> float:
    """Each heater is sized for its room: its top setting gives ``DEG_PER_KWH`` degrees per hour."""
    return DEG_PER_KWH / size_w


def simulate(setting: Callable[[float], float], size_w: float, *, days: int, seed: int = 0) -> list[dict[str, Any]]:
    """Chart rows of ``days`` days; ``setting(day)`` is the wattage chosen then (0: switched off at the heater)."""
    rng = random.Random(seed)
    house = mass = 66.0
    on = False
    plug = 0.0
    rows: list[dict[str, Any]] = []
    k = deg_per_w(size_w)
    base = [rng.uniform(22, 44) for _ in range(days + 2)]
    for m in range(days * 1440):
        day, minute = divmod(m, 1440)
        h = minute / 60
        out = base[day] * (1 - h / 24) + base[day + 1] * h / 24 + 5 * math.sin((h - 9) / 24 * 2 * math.pi)
        target = 62.0 if (h >= 22 or h < 6) else 67.0
        was = on
        on = house < target + 0.5 if on else house < target - 0.5
        drawn = setting(m / 1440) if on else 0.0
        action = "heating" if on else "idle"
        column = {hp.WATTS_COLUMN: round(plug, 1)} if on else {}
        if m % 30 == 0 or was != on or (m % 5 == 0 and ho.needs_row(rows[-1], column)):
            rows.append(
                {
                    "ts": (T0 + timedelta(minutes=m)).isoformat(),
                    "hvac": action,
                    "fan": False,
                    "indoor": round(house + rng.gauss(0, 0.04), 1),
                    "outdoor": out,
                    "pred_outdoor": out,
                    "windows_open": False,
                    "lower": target,
                    "upper": 78.0,
                    "setpoint": target,
                    **column,
                }
            )
        plug = drawn * rng.gauss(1, 0.01)
        sun = 0.5 * math.sin((h - 10) * math.pi / 10) if 10 <= h < 20 else 0.0
        house += (A_O * (out - house) + C_HM * (mass - house) + sun + k * drawn) / 60
        mass += C_MH * (house - mass) / 60
    return rows


def plant_heat(watts: float, size_w: float, hours: float, start: float = 62.0, out: float = 40.0) -> float:
    house = mass = start
    for _ in range(round(hours * 60)):
        house += (A_O * (out - house) + C_HM * (mass - house) + deg_per_w(size_w) * watts) / 60
        mass += C_MH * (house - mass) / 60
    return house


def model_heat(house: dict[str, float], hours: float, start: float = 62.0, out: float = 40.0) -> float:
    t = mass = start
    vector = tuple(p4.house_vector(house))
    for _ in range(round(hours * 4)):
        t, mass = p4.free_step(vector, t, mass, out=out, win=0.0, fan=0.0, hour=0.0)
        t += 0.25 * house["q_h"]
    return t


def lead_min(room_after: Callable[[float], float], rise: float = 2.0, start: float = 62.0) -> float:
    for quarter in range(1, 97):
        now = room_after(quarter / 4)
        if now >= start + rise:
            before = room_after((quarter - 1) / 4)
            return 15 * (quarter - 1 + (start + rise - before) / max(now - before, 1e-9))
    return 24 * 60.0


def treated(rows: list[dict[str, Any]], how: str, full_w: float) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        new = dict(row)
        watts = new.pop(hp.WATTS_COLUMN, None)
        if watts is not None and how == "percent":
            new[hp.SHARE_COLUMN] = round(min(1.0, watts / full_w), 3)
        elif watts is not None and how in ("watts", "top"):
            new[hp.WATTS_COLUMN] = watts
        out.append(new)
    return out


def learn(rows: list[dict[str, Any]], how: str) -> dict[str, Any]:
    usual = hp.levels
    if how == "top":
        hp.levels = lambda r: (lambda f: None if f is None else hp.Levels(f.top_w, f.top_w))(usual(r))
    try:
        now = datetime.fromisoformat(rows[-1]["ts"])
        return v4_shadow.run_fit(
            chart_entries=rows,
            snapshots_fn=None,
            tz=UTC,
            now=now,
            primary="_ca",
            sensors=["_ca"],
            served_modes=["heat"],
        )[0]
    finally:
        hp.levels = usual


def in_use(model: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The model the forecasts read at the end of ``rows``."""
    ref = hp.reference_w(model)
    if ref is None:
        return model
    timed = hp.timed_rows(rows)
    return hp.rebased(model, hp.current_level(timed, timed[-1][0], ref), p4.HEAT_GAIN_BOUNDS)


CASES: dict[str, tuple[float, Callable[[int], Callable[[float], float]]]] = {
    # heater size, days -> setting(day)
    "medium_only_750": (1340, lambda n: lambda d: 750),
    "medium_high_today_750_1340": (1340, lambda n: lambda d: 1340 if d >= n - 0.5 else 750),
    "mostly_medium_some_high": (1340, lambda n: lambda d: 1340 if int(d) % 7 == 3 and d % 1 > 0.5 else 750),
    "half_half_now_medium": (1340, lambda n: lambda d: 1340 if int(d) % 2 == 0 and d < n - 1 else 750),
    "high_then_medium_2_weeks": (1340, lambda n: lambda d: 1340 if d < n - 14 else 750),
    "small_400_800": (800, lambda n: lambda d: 800 if d >= n - 0.5 else 400),
    "big_2000_3000": (3000, lambda n: lambda d: 3000 if d >= n - 0.5 else 2000),
    "high_only_no_change": (1340, lambda n: lambda d: 1340),
}


def score(case: str, how: str, days: int, seed: int) -> dict[str, float]:
    size, build = CASES[case]
    setting = build(days)
    rows = treated(simulate(setting, size, days=days, seed=seed), how, size)
    model = learn(rows, how)
    house, watts = in_use(model, rows)["house"], setting(days - 0.001)

    def real(hours: float) -> float:
        return plant_heat(watts, size, hours)

    def said(hours: float) -> float:
        return model_heat(house, hours)

    rate = 100 * (said(1) - model_heat({**house, "q_h": 0.0}, 1)) / (real(1) - plant_heat(0.0, size, 1)) - 100
    stat = model["thermostat"]
    return {
        "room_1h_f": said(1) - real(1),
        "room_3h_f": said(3) - real(3),
        "rate_pct": rate,
        "lead_min": lead_min(said) - lead_min(real),
        "thermostat_f": (abs(stat["on_below_f"] - 0.5) + abs(stat["off_above_f"] - 0.5)) / 2,
        "ok": float(model["confidence"] == "ok"),
    }


#: what is scored -> its heading. ``stat``: how far the learned start and stop points are from the plant's (0.5 F each).
COLUMNS = {
    "room_1h_f": "1h F",
    "room_3h_f": "3h F",
    "rate_pct": "rate %",
    "lead_min": "lead min",
    "thermostat_f": "stat F",
    "ok": "usable",
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--days", type=int, default=21)
    parser.add_argument("--case", nargs="*", default=list(CASES))
    args = parser.parse_args()
    print(f"{'case':28}{'how':9}" + "".join(f"{c:>10}" for c in COLUMNS.values()))
    for case in args.case:
        for how in ("none", "percent", "watts", "top"):
            got = [score(case, how, args.days, s) for s in range(args.seeds)]

            means = [statistics.mean(abs(g[key]) for g in got) for key in COLUMNS]
            print(f"{case:28}{how:9}" + "".join(f"{v:10.2f}" for v in means), flush=True)


if __name__ == "__main__":
    main()
