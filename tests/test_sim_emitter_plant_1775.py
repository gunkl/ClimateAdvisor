"""Issue #1775: the simulation harness's radiator / underfloor plant option (``HouseParams.emitter_tau_h``).

The emitter is a first-order state E charged by the heating duty (``E' = a*E + (1-a)*q_h*u``, ``a = exp(-dt/tau)``) that
heats the air, as ``predictor_emitter`` models it. Off by default: the forced-air plant must not move by a bit.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from tools.sim_harness import generator
from tools.sim_harness.world import HouseParams, ToyHouse

# sha256 of ``_trajectory(None)`` taken on 0.9.133, before the option existed.
_DEFAULT_PLANT_DIGEST = "ffe601102b36f6a8f0645e4e43d8d2f15f57428bd79572806b553fccb1f9475e"


def _params(**over: object) -> HouseParams:
    base: dict = {
        "k_env_per_hr": 0.08,
        "solar_f_hr": 2.0,
        "heat_gain_f_hr": 4.0,
        "cool_gain_f_hr": 4.0,
        "swing_f": 1.0,
        "overshoot_f": 0.3,
        "whole_degree": False,
        "off_offset_f": 0.5,
    }
    base.update(over)
    return HouseParams(**base)


def _trajectory(tau_h: float | None, *, mode: str = "heat") -> list[str]:
    house = ToyHouse(_params() if tau_h is None else _params(emitter_tau_h=tau_h), 66.0)
    out: list[str] = []
    for m in range(0, 24 * 60, 5):
        prev = house.running
        house.decide_action(mode, 68.0)
        house.coast(prev)
        house.step(5, 40.0 + 10 * (m / 1440), 1.0 if 360 < m < 1080 else 0.0, m % 400 > 350)
        out.append(repr(house.indoor_f) + (house.running or "-"))
    return out


def _indoor(traj: list[str]) -> list[float]:
    return [float(x.rstrip("-heatingcol")) for x in traj]


def test_default_plant_is_byte_identical() -> None:
    assert hashlib.sha256("|".join(_trajectory(None)).encode()).hexdigest() == _DEFAULT_PLANT_DIGEST


def test_default_house_serialises_without_the_emitter_key() -> None:
    d = _params().to_dict()
    assert "emitter_tau_h" not in d
    assert HouseParams(**d) == _params()
    with_tau = _params(emitter_tau_h=1.0)
    assert with_tau.to_dict()["emitter_tau_h"] == 1.0
    assert HouseParams(**with_tau.to_dict()) == with_tau


def test_generated_plans_do_not_carry_the_option_by_default() -> None:
    plan = generator.build_plan(3, "coordinator")
    assert "emitter_tau_h" not in plan.house
    same = generator.build_plan(3, "coordinator", emitter_tau_h=None)
    assert json.dumps(plan.to_dict(), sort_keys=True) == json.dumps(same.to_dict(), sort_keys=True)
    lagged = generator.build_plan(3, "coordinator", emitter_tau_h=1.5)
    assert lagged.house["emitter_tau_h"] == 1.5
    rest = {k: v for k, v in lagged.house.items() if k != "emitter_tau_h"}
    assert rest == plan.house  # only the plant changed; the day's draws are the same


@pytest.mark.parametrize("mode", ["heat", "cool"])
def test_tau_near_zero_equals_the_forced_air_plant(mode: str) -> None:
    base = _indoor(_trajectory(None, mode=mode))
    for tau in (0.0, 1e-9):
        got = _indoor(_trajectory(tau, mode=mode))
        assert max(abs(a - b) for a, b in zip(base, got, strict=True)) < 1e-9


def _run_then_stop(tau_h: float | None, on_min: int, total_min: int) -> list[float]:
    house = ToyHouse(_params(emitter_tau_h=tau_h, solar_f_hr=0.0, overshoot_f=0.0, k_env_per_hr=0.05), 64.0)
    out: list[float] = []
    for m in range(0, total_min, 5):
        house.running = "heating" if m < on_min else None
        house.step(5, 40.0, 0.0, False)
        out.append(house.indoor_f)
    return out


def test_with_a_one_hour_emitter_the_room_keeps_rising_after_the_heat_stops() -> None:
    lagged = _run_then_stop(1.0, 120, 360)
    forced = _run_then_stop(None, 120, 360)
    stop = 120 // 5
    assert forced[stop] < forced[stop - 1]  # forced air: the room turns down the moment the duty ends
    assert lagged[stop] > lagged[stop - 1]  # the emitter is still releasing heat
    assert max(lagged[stop:]) > lagged[stop - 1] + 0.3


def test_with_a_one_hour_emitter_the_room_warms_slower_after_a_start() -> None:
    lagged = _run_then_stop(1.0, 240, 240)
    forced = _run_then_stop(None, 240, 240)
    for i in (3, 6, 12):  # 20, 35 and 65 minutes in
        assert lagged[i] < forced[i] - 0.1
    assert lagged[-1] < forced[-1]


def test_emitter_matches_the_closed_form_step_response() -> None:
    """No loss, constant duty: the emitter output is q_h * (1 - exp(-t/tau)), so the room has integrated that."""
    import math

    p = _params(emitter_tau_h=1.0, k_env_per_hr=0.0, solar_f_hr=0.0, overshoot_f=0.0)
    house = ToyHouse(p, 60.0)
    house.running = "heating"
    for _ in range(12):  # one hour in 5-minute steps
        house.step(5, 40.0, 0.0, False)
    q, tau, t = 4.0, 1.0, 1.0
    # integral of q(1 - e^(-s/tau)) over the hour with a per-step exact E: the discrete sum is within a step's error
    expect = 60.0 + q * (t - tau * (1 - math.exp(-t / tau)))
    assert house.indoor_f == pytest.approx(expect, abs=0.2)
    assert house.emitter_f_hr == pytest.approx(q * (1 - math.exp(-t / tau)), abs=1e-9)


def test_harness_runs_a_generated_day_end_to_end_with_the_emitter_plant() -> None:
    """A cold day (seed 15) through the production engine: the option reaches the plant and the day still runs clean."""
    plain = generator.run_day(15, "coordinator")
    lagged = generator.run_day(15, "coordinator", emitter_tau_h=1.0)
    assert lagged.plan.house["emitter_tau_h"] == 1.0
    assert not lagged.callback_errors and not plain.callback_errors
    heats = [e for e in lagged.scenario["events"] if e.get("hvac_action") == "heating"]
    assert heats  # the furnace ran and the lagged room answered it
    assert lagged.scenario["events"] != plain.scenario["events"]  # the plant is not the forced-air one


def test_cli_flag_reaches_the_generated_day(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.sim_harness import replay

    seen: list[float | None] = []

    def fake_run_day(seed: int, profile: str, *, emitter_tau_h: float | None = None) -> object:
        seen.append(emitter_tau_h)
        raise RuntimeError("stop")

    monkeypatch.setattr(replay, "run_day", fake_run_day)
    with pytest.raises(RuntimeError):
        replay.main(["--generate-day", "1", "--emitter-tau-h", "0.75"])
    assert seen == [0.75]
