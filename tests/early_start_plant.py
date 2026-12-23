"""A simulated home for the "Start early" tests (Issues #2004, #2008): room, hidden mass and radiator / underfloor
warm-up on a 1-minute clock with a real thermostat's on/off swing, driven by ``early_start.resolve_early_start`` on
Climate Advisor's 5-minute check. The model Climate Advisor uses can be wrong by a chosen share."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from custom_components.climate_advisor import predictor_emitter, predictor_v4
from custom_components.climate_advisor.early_start import EarlyStart, EarlyTarget, resolve_early_start
from custom_components.climate_advisor.prediction_engines import HouseStepper


@dataclass(frozen=True)
class Home:
    """leak and coupling per hour; heat / cool in deg F per hour at full power; tau_e hours of emitter warm-up."""

    leak: float = 0.04
    pull: float = 0.25
    mass: float = 0.08
    heat: float = 9.0
    cool: float = 7.0
    tau_e: float = 0.0


def stepper_for(home: Home, *, gain_error: float = 0.0, leak_error: float = 0.0) -> HouseStepper:
    house = (
        home.leak * (1 + leak_error), 0.0, 0.0, home.pull, home.mass, 0.0, 0.0,
        home.heat * (1 + gain_error), home.cool * (1 + gain_error),
    )  # fmt: skip

    def step(t, m, out, win, fan, hour):
        return predictor_v4.free_step(house, t, m, out=out, win=win, fan=fan, hour=hour)

    if home.tau_e <= predictor_emitter.TAU_NEGLIGIBLE_H:
        return HouseStepper(step=step, heat_gain=house[7], cool_gain=house[8])

    def step_heat(t, m, e, u, out, win, fan, hour):
        return predictor_emitter.step_heat(house, home.tau_e, t, m, e, u, out=out, win=win, fan=fan, hour=hour)

    def coast(t, m, e, out, win, fan, hour):
        return predictor_emitter.coast(house, home.tau_e, t, m, e, out=out, win=win, fan=fan, hour=hour)

    return HouseStepper(
        step=step, heat_gain=house[7], cool_gain=house[8], step_heat=step_heat, coast=coast, e_start=0.0
    )


@dataclass
class Result:
    at_time: float  # room at the set time
    ready_minutes: float | None  # first time the room reached the target, minutes after the set time (negative: before)
    starts: int  # equipment starts while running early
    run_minutes: float  # equipment minutes, from the beginning until 4 h after the set time
    states: list[tuple[datetime, EarlyStart]]


def simulate(
    home: Home,
    *,
    ready_at: datetime,
    outdoor: float | Callable[[datetime], float],
    held: tuple[float, float],
    target: tuple[float, float],
    room: float,
    early: bool = True,
    learned: bool = True,
    gain_error: float = 0.0,
    leak_error: float = 0.0,
    hours_before: float = 8.0,
    swing: float = 0.5,
    latched: bool = True,
    blocked: Callable[[datetime], str | None] = lambda _at: None,
    heating_system: str | None = None,
) -> Result:
    outdoor_at = outdoor if callable(outdoor) else (lambda _at: outdoor)
    model = {
        "heating_rate_f_per_hour": home.heat * 0.6,
        "cooling_rate_f_per_hour": -home.cool * 0.6,
        "k_passive": -home.leak * (1 + leak_error),
        "confidence_k_passive": "high",
    }
    stepper = stepper_for(home, gain_error=gain_error, leak_error=leak_error)
    want = EarlyTarget("test", ready_at, *target)
    now = ready_at - timedelta(hours=hours_before)
    t, mass, e, on = room, room, 0.0, False
    heating = target[0] > held[0]
    band, latch = held, None
    starts, run, ready, at_time, states = 0, 0.0, None, t, []
    minute = 0
    while now < ready_at + timedelta(hours=4):
        if now >= ready_at:
            band = target
        elif early and minute % 5 == 0:
            got = resolve_early_start(
                want,
                now=now,
                indoor=t,
                held_floor=held[0],
                held_ceiling=held[1],
                thermal_model=model if learned else {},
                outdoor_at=outdoor_at,
                house_stepper=stepper if learned else None,
                latch=latch if latched else None,
                blocked=blocked(now),
                heating_system=heating_system,
            )
            latch = got.key
            states.append((now, got))
            band = got.band(*held)
        if now == ready_at:
            at_time = t
        was = on
        if heating:
            on = t < band[0] - swing if not on else t < band[0] + swing
            reached = t >= target[0] - swing
        else:
            on = t > band[1] + swing if not on else t > band[1] - swing
            reached = t <= target[1] + swing
        if on and not was and now < ready_at and band != held:
            starts += 1
        if ready is None and reached and (band == target or band != held):
            ready = (now - ready_at).total_seconds() / 60.0
        run += on
        dt = 1 / 60.0
        if heating:
            power = home.heat * on
            e = power if home.tau_e <= 0.05 else e + (power - e) * dt / home.tau_e
            push = e
        else:
            push = -home.cool * on
        t, mass = (
            t + dt * (home.leak * (outdoor_at(now) - t) + home.pull * (mass - t) + push),
            mass + dt * home.mass * (t - mass),
        )
        now += timedelta(minutes=1)
        minute += 1
    return Result(at_time, ready, starts, run, states)
