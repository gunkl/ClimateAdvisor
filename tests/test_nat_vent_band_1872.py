"""Issue #1872 step 1: the one nat-vent band function and the shared time-to-floor helper.

Occupant view: the floor a whole-house-fan session may start above must be the same number a running session
switches the fan off at, and the dashboard must show the same band the fan actually follows. These tests pin
``nat_vent_band()`` to the formulas it replaced (reactivation floor, cycling off/on, hard exit, plain comfort
floor) and pin the venting-rate lookup and Newton time-to-floor arithmetic the start gate reads.
"""

from __future__ import annotations

import itertools
import math

import pytest

from custom_components.climate_advisor.const import DEFAULT_NAT_VENT_RATE_PER_H, DEFAULT_OPEN_WINDOW_RATE_PER_H
from custom_components.climate_advisor.fan_thermostat_decision import resolve_hard_exit_floor
from custom_components.climate_advisor.nat_vent_cycling import (
    NatVentCyclingInputs,
    compute_nat_vent_target,
    decide_nat_vent_cycling,
    nat_vent_band,
)
from custom_components.climate_advisor.nat_vent_gate import (
    VENT_MODE_WINDOW,
    VENT_RATE_SOURCE_DEFAULT,
    VENT_RATE_SOURCE_FAN,
    VENT_RATE_SOURCE_WINDOW,
    hours_to_threshold,
    resolve_comfort_heat,
    resolve_vent_rate,
)

_GRID = list(
    itertools.product(
        (64.4, 66.0, 68.0, 70.0),  # comfort_heat
        (72.0, 74.0, 75.2),  # comfort_cool
        (62.0, 65.0, 66.0),  # sleep_heat
        (False, True),  # in_sleep_window
        (0.5, 1.0, 1.5),  # hysteresis
    )
)


@pytest.mark.parametrize(("heat", "cool", "sleep", "asleep", "hyst"), _GRID)
def test_band_matches_the_formulas_it_replaced(
    heat: float, cool: float, sleep: float, asleep: bool, hyst: float
) -> None:
    band = nat_vent_band(
        comfort_heat_raw=heat, comfort_cool=cool, sleep_heat=sleep, in_sleep_window=asleep, hysteresis=hyst
    )
    target = compute_nat_vent_target(
        sleep_heat=sleep, in_sleep_window=asleep, comfort_heat_raw=heat, comfort_cool=cool, hysteresis=hyst
    )
    assert band.target == target
    assert band.on == target + hyst
    assert band.off == pytest.approx(target - hyst, abs=1e-9)
    # The former _nat_vent_reactivation_floor(): sleep_heat at night, midpoint - hysteresis by day.
    assert band.off == (sleep if asleep else (heat + cool) / 2.0 - hyst)
    assert band.hard_exit == resolve_hard_exit_floor(
        comfort_heat_raw=heat, sleep_heat=sleep, in_sleep_window=asleep, hysteresis=hyst
    )
    assert band.comfort_floor == resolve_comfort_heat(heat, sleep, asleep)
    assert band.mid == (band.comfort_floor + cool) / 2.0  # no sleep_cool given: the day ceiling


def test_owner_band_numbers() -> None:
    """The 2026-12-10 zone: 68/74, hysteresis 1, sleep_heat 66."""
    day = nat_vent_band(comfort_heat_raw=68.0, comfort_cool=74.0, sleep_heat=66.0, in_sleep_window=False, hysteresis=1)
    assert (day.target, day.off, day.on, day.hard_exit, day.comfort_floor) == (71.0, 70.0, 72.0, 68.0, 68.0)
    night = nat_vent_band(comfort_heat_raw=68.0, comfort_cool=74.0, sleep_heat=66.0, in_sleep_window=True, hysteresis=1)
    assert (night.target, night.off, night.on, night.hard_exit, night.comfort_floor) == (67.0, 66.0, 68.0, 65.0, 66.0)


def test_cycling_decision_reads_the_band() -> None:
    inputs = NatVentCyclingInputs(
        indoor=70.0,
        outdoor=50.0,
        comfort_heat_raw=68.0,
        sleep_heat=66.0,
        in_sleep_window=False,
        comfort_cool=74.0,
        hysteresis=1.0,
        fan_hardware_active=True,
    )
    decision = decide_nat_vent_cycling(inputs)
    assert (decision.off_threshold, decision.on_threshold) == (70.0, 72.0)
    assert decision.fan_should_be_active is False


class TestResolveVentRate:
    def test_fan_rate_first(self) -> None:
        rate = resolve_vent_rate({"k_vent_fan": -0.103, "k_vent_window": -0.023})
        assert (rate.per_h, rate.source) == (pytest.approx(0.103), VENT_RATE_SOURCE_FAN)

    def test_window_rate_when_no_fan_rate(self) -> None:
        rate = resolve_vent_rate({"k_vent_fan": None, "k_vent_window": -0.023})
        assert (rate.per_h, rate.source) == (pytest.approx(0.023), VENT_RATE_SOURCE_WINDOW)

    @pytest.mark.parametrize(
        "model",
        [None, {}, {"k_vent_fan": 0.0}, {"k_vent_fan": 0.2}, {"k_vent_fan": True}, {"k_vent_window": "x"}],
    )
    def test_default_when_nothing_learned(self, model: dict | None) -> None:
        rate = resolve_vent_rate(model)
        assert (rate.per_h, rate.source) == (DEFAULT_NAT_VENT_RATE_PER_H, VENT_RATE_SOURCE_DEFAULT)

    def test_no_confidence_gate(self) -> None:
        """A low-grade learned rate is still used (#1872: the old guard went silent on a 'low' fit)."""
        rate = resolve_vent_rate({"k_vent_fan": -0.103, "confidence_k_vent": "low", "confidence": "low"})
        assert rate.source == VENT_RATE_SOURCE_FAN


def test_band_mid_uses_sleep_cool_at_night() -> None:
    night = nat_vent_band(
        comfort_heat_raw=68.0, comfort_cool=74.0, sleep_heat=66.0, in_sleep_window=True, hysteresis=1, sleep_cool=72.0
    )
    assert night.mid == 69.0
    day = nat_vent_band(
        comfort_heat_raw=68.0, comfort_cool=74.0, sleep_heat=66.0, in_sleep_window=False, hysteresis=1, sleep_cool=72.0
    )
    assert day.mid == 71.0


class TestWindowMode:
    def test_window_mode_reads_only_the_window_rate(self) -> None:
        rate = resolve_vent_rate({"k_vent_fan": -0.103, "k_vent_window": -0.023}, mode=VENT_MODE_WINDOW)
        assert (rate.per_h, rate.source) == (pytest.approx(0.023), VENT_RATE_SOURCE_WINDOW)

    def test_window_mode_default(self) -> None:
        rate = resolve_vent_rate({"k_vent_fan": -0.103}, mode=VENT_MODE_WINDOW)
        assert (rate.per_h, rate.source) == (DEFAULT_OPEN_WINDOW_RATE_PER_H, VENT_RATE_SOURCE_DEFAULT)


class TestHoursToThreshold:
    def test_incident_morning(self) -> None:
        """69.6 indoor, 44.4 outdoor, 68 floor, learned 0.103/h: about 38 minutes (REPLAY-whf-gate.md: 39 min)."""
        hours = hours_to_threshold(indoor=69.6, outdoor=44.4, threshold=68.0, rate_per_h=0.103)
        assert hours * 60 == pytest.approx(38.2, abs=0.5)

    def test_at_or_below_threshold_is_zero(self) -> None:
        assert hours_to_threshold(indoor=69.6, outdoor=44.4, threshold=70.0, rate_per_h=0.103) == 0.0
        assert hours_to_threshold(indoor=70.0, outdoor=44.4, threshold=70.0, rate_per_h=0.103) == 0.0

    def test_never_reached(self) -> None:
        assert hours_to_threshold(indoor=75.0, outdoor=70.0, threshold=70.0, rate_per_h=0.103) == math.inf
        assert hours_to_threshold(indoor=75.0, outdoor=60.0, threshold=70.0, rate_per_h=0.0) == math.inf

    def test_matches_newton_solution(self) -> None:
        hours = hours_to_threshold(indoor=74.0, outdoor=60.0, threshold=70.0, rate_per_h=0.2)
        assert 60.0 + (74.0 - 60.0) * math.exp(-0.2 * hours) == pytest.approx(70.0)
