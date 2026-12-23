"""Start early (Issues #2004, #2008): comfortable AT the set time when the occupant asks for it, starting as late as
the house allows, without switching the thermostat back and forth."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.const import HEATING_SYSTEM_OPTIONS
from custom_components.climate_advisor.early_start import (
    EARLY_FALLBACK_BY_SYSTEM,
    EARLY_FALLBACK_MINUTES,
    EARLY_MAX_MINUTES,
    EarlyTarget,
    resolve_early_start,
)
from tests.early_start_plant import HEATERS, SENSORS, Home, simulate, stepper_for, warm_up_minutes

pytestmark = pytest.mark.tz_sensitive

_TZ = dt_util.DEFAULT_TIME_ZONE
WAKE = datetime(2026, 1, 6, 6, 30, tzinfo=_TZ)
FORCED_AIR = Home()
RADIATORS = Home(heat=8.0, tau_e=1.0)
UNDERFLOOR = Home(heat=7.0, tau_e=4.0)
NIGHT = {"ready_at": WAKE, "held": (62.0, 78.0), "target": (68.0, 78.0), "room": 68.0}
MODEL = {
    "heating_rate_f_per_hour": 4.0,
    "cooling_rate_f_per_hour": -4.0,
    "k_passive": -0.05,
    "confidence_k_passive": "high",
}


def _ask(now, indoor=62.0, *, target=None, held=(62.0, 78.0), model=MODEL, **kw):
    return resolve_early_start(
        target or EarlyTarget("wake", WAKE, 68.0, 78.0),
        now=now,
        indoor=indoor,
        held_floor=held[0],
        held_ceiling=held[1],
        thermal_model=model,
        outdoor_at=lambda _at: 30.0,
        **kw,
    )


def _f(celsius: float) -> float:
    return celsius * 9 / 5 + 32


class TestArrival:
    """The household is comfortable at the set time, whatever heats the house, with a model that is 15 % off."""

    @pytest.mark.parametrize("home", [FORCED_AIR, RADIATORS, UNDERFLOOR], ids=["air", "radiators", "underfloor"])
    @pytest.mark.parametrize("gain_error", [-0.15, 0.0, 0.15])
    def test_heating_is_ready_at_the_set_time(self, home, gain_error):
        got = simulate(home, outdoor=35.0, gain_error=gain_error, **NIGHT)
        plain = simulate(home, outdoor=35.0, early=False, **NIGHT)
        assert got.at_time >= 67.4
        assert plain.at_time < 66.0 or plain.ready_minutes > 15  # what the choice is for
        assert got.ready_minutes >= -75  # not hours too early
        assert got.starts <= 2
        assert got.run_minutes - plain.run_minutes <= 55

    def test_cooling_is_ready_at_the_set_time(self):
        kw = {"ready_at": WAKE.replace(month=7, hour=14), "held": (60.0, 80.0), "target": (60.0, 74.0), "room": 78.0}
        got = simulate(FORCED_AIR, outdoor=95.0, **kw)
        assert got.at_time <= 74.6
        assert simulate(FORCED_AIR, outdoor=95.0, early=False, **kw).ready_minutes > 30
        assert got.starts == 1

    def test_a_celsius_home(self):
        kw = {"held": (_f(17.0), _f(26.0)), "target": (_f(20.5), _f(26.0)), "room": _f(20.5)}
        got = simulate(RADIATORS, outdoor=_f(2.0), ready_at=WAKE, **kw)
        assert (got.at_time - 32) * 5 / 9 >= 20.2


class TestTheDecision:
    def test_starts_at_the_planned_time_and_not_before(self):
        plan = _ask(WAKE - timedelta(hours=6))
        assert plan.state == "planned" and plan.mode == "heat" and plan.key is None
        assert plan.band(62.0, 78.0) == (62.0, 78.0)
        assert _ask(plan.start_at - timedelta(minutes=10)).state == "planned"
        assert _ask(plan.start_at).state == "running"

    def test_a_colder_room_starts_earlier(self):
        early = WAKE - timedelta(hours=6)
        cold, mild = _ask(early, 62.0), _ask(early, 66.0, held=(66.0, 78.0))
        assert cold.start_at < mild.start_at

    def test_plans_from_where_the_room_will_be(self):
        """At bedtime the room is still warm: the plan already allows for the night's cooling."""
        plan = _ask(WAKE - timedelta(hours=8), 68.0)
        assert plan.state == "planned"
        assert plan.start_at < WAKE - timedelta(minutes=45)

    def test_nothing_to_do_when_the_room_is_warm_enough_or_the_target_is_not_higher(self):
        assert _ask(WAKE - timedelta(minutes=10), 68.0).state == "none"
        assert _ask(WAKE - timedelta(minutes=30), 62.0, held=(68.0, 78.0)).state == "none"
        assert _ask(WAKE, 60.0).state == "none"
        assert _ask(WAKE - timedelta(minutes=30), None).state == "none"

    def test_nothing_learned_yet_uses_the_fixed_lead(self):
        assert _ask(WAKE - timedelta(minutes=EARLY_FALLBACK_MINUTES + 6), model=None).state == "planned"
        assert _ask(WAKE - timedelta(minutes=EARLY_FALLBACK_MINUTES), model=None).state == "running"

    @pytest.mark.parametrize(
        ("system", "home", "lead"), [("radiators", RADIATORS, 120), ("underfloor", UNDERFLOOR, 180)]
    )
    def test_slow_heating_gets_a_longer_fixed_lead_until_learned(self, system, home, lead):
        """45 minutes would leave a radiator or underfloor home cold at the set time for its first weeks."""
        plan = _ask(WAKE - timedelta(hours=6), model=None, heating_system=system)
        assert plan.learning
        assert timedelta(0) <= plan.start_at - (WAKE - timedelta(minutes=lead)) <= timedelta(minutes=5)
        got = simulate(home, outdoor=40.0, learned=False, heating_system=system, **NIGHT)
        assert got.at_time >= 67.0
        assert got.at_time > simulate(home, outdoor=40.0, learned=False, **NIGHT).at_time + 1.0

    def test_every_heating_system_has_its_own_fixed_lead(self):
        """A new heating system must be simulated and given a lead, not silently get forced air's 45 minutes."""
        assert set(EARLY_FALLBACK_BY_SYSTEM) == set(HEATING_SYSTEM_OPTIONS)
        assert all(30 <= m <= EARLY_MAX_MINUTES for m in EARLY_FALLBACK_BY_SYSTEM.values())

    def test_a_single_room_heater_is_mostly_ready_and_never_hours_early(self):
        """Issue #2009: electric and gas heaters to heavy stoves, warming one room or measured by several rooms."""
        needed = [
            warm_up_minutes(heater, sensor, outdoor=out, start=start, goal=67.5, power=power)
            for heater in HEATERS
            for sensor in SENSORS
            for out in (10, 25, 40, 55)
            for start in (64, 66)
            for power in (7.5, 10)
        ]
        lead = EARLY_FALLBACK_BY_SYSTEM["room_heater"]

        def ready(minutes):
            return sum(m <= minutes + 15 for m in needed) / len(needed)

        assert ready(lead) > 0.7 > 0.4 > ready(45)
        assert max(lead - m for m in needed) <= 120

    def test_a_weakly_known_rate_never_shortens_the_slow_lead(self):
        weak = {**MODEL, "heating_rate_f_per_hour": 9.0, "confidence_k_passive": "low"}
        assert _ask(WAKE - timedelta(minutes=115), model=weak, heating_system="radiators").learning
        assert _ask(WAKE - timedelta(minutes=115), model=weak).state == "planned"

    def test_a_learned_house_is_not_called_learning(self):
        got = _ask(WAKE - timedelta(hours=6), house_stepper=stepper_for(RADIATORS), heating_system="radiators")
        assert not got.learning
        assert not _ask(WAKE - timedelta(hours=6)).learning
        assert _ask(WAKE - timedelta(hours=6), model=None).learning

    def test_a_house_that_cannot_make_it_starts_at_the_longest_lead_and_says_so(self):
        got = _ask(WAKE - timedelta(minutes=EARLY_MAX_MINUTES), model={**MODEL, "heating_rate_f_per_hour": 0.5})
        assert got.state == "running" and got.capped

    def test_only_the_edge_that_needs_work_moves(self):
        """Warming early for a period that also has a lower cooling temperature must not start the cooling early."""
        target = EarlyTarget("period", WAKE, 68.0, 72.0)
        got = _ask(WAKE - timedelta(minutes=30), target=target)
        assert got.band(62.0, 78.0) == (68.0, 78.0)
        cool = _ask(WAKE - timedelta(minutes=30), 77.0, target=target)
        assert cool.mode == "cool" and cool.band(62.0, 78.0) == (62.0, 72.0)


class TestLatch:
    def test_keeps_running_once_the_room_is_warm(self):
        started = _ask(WAKE - timedelta(hours=2), 62.0, model={**MODEL, "heating_rate_f_per_hour": 2.0})
        assert started.state == "running"
        later = _ask(WAKE - timedelta(hours=1), 68.0, latch=started.key)
        assert later.state == "running" and later.key == started.key

    def test_a_changed_time_is_a_new_start(self):
        started = _ask(WAKE - timedelta(minutes=30))
        moved = EarlyTarget("wake", WAKE + timedelta(hours=3), 68.0, 78.0)
        assert _ask(WAKE - timedelta(minutes=30), target=moved, latch=started.key).state == "planned"

    def test_the_set_time_ends_it(self):
        started = _ask(WAKE - timedelta(minutes=30))
        assert _ask(WAKE, latch=started.key).key is None

    def test_blocked_holds_the_normal_band_and_resumes(self):
        started = _ask(WAKE - timedelta(minutes=60))
        held = _ask(WAKE - timedelta(minutes=50), latch=started.key, blocked="window")
        assert (held.state, held.blocked, held.band(62.0, 78.0)) == ("blocked", "window", (62.0, 78.0))
        assert _ask(WAKE - timedelta(minutes=40), latch=held.key).state == "running"

    def test_blocked_all_along_never_runs(self):
        got = simulate(FORCED_AIR, outdoor=35.0, blocked=lambda _at: "away", **NIGHT)
        assert got.starts == 0


def test_the_house_model_is_used():
    heavy = _ask(WAKE - timedelta(hours=6), house_stepper=stepper_for(UNDERFLOOR))
    light = _ask(WAKE - timedelta(hours=6), house_stepper=stepper_for(FORCED_AIR))
    assert heavy.start_at < light.start_at
