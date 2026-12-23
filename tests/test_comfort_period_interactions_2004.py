"""Issue #2004: a comfort period together with the other features that decide the temperature.

Occupant view: "Office: heat 71, cool 76" (72 on a hot day). Each case runs the real coordinator over a day in the
simulator and reads what the thermostat was told. High-cost periods lower the period's temperature or turn heating
off, a fire holds the house at the Away temperature, the lowest and highest safe temperatures always win, and the
sleep hours cut a period. Steering rooms and the briefing: ``tests_ha/test_comfort_period_interactions_2004.py``.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

if "homeassistant" not in sys.modules:
    from conftest import install_ha_stubs

    install_ha_stubs()

from tools.sim_harness.run_production import run_production_scenario

pytestmark = pytest.mark.unit_sensitive

SWITCH, FIRE, BED = "input_boolean.home_office", "switch.fireplace", "sensor.bedroom"
CONFIG = {
    "comfort_heat": 68,
    "comfort_cool": 76,
    "setback_heat": 60,
    "setback_cool": 80,
    "sleep_heat": 64,
    "sleep_cool": 72,
    "sleep_time": "22:30",
    "wake_time": "06:30",
    "primary_engine": "v3",
    "thermostat_reports_hvac_action": True,
}
MODEL = {"confidence": "high", "confidence_k_passive": "high", "k_passive": -0.05, "k_active_cool": -5.0}


def _at(clock: str) -> str:
    return f"2026-01-13T{clock}:00"


def _entity(clock: str, state: str, entity: str = SWITCH) -> dict[str, Any]:
    return {"time": _at(clock), "type": "external_entity_state_change", "entity": entity, "state": state}


def _told(
    events: list[dict[str, Any]], *, hot: bool = False, first: int = 8, last: int = 18, period=None, **config: Any
) -> list[tuple[str, float]]:
    """Every temperature the thermostat was told, with its time, repeats left out."""
    day = {"day_type": "hot", "hvac_mode": "cool"} if hot else {"day_type": "cold", "hvac_mode": "heat"}
    heat, cool = period or ((68.0, 72.0) if hot else (71.0, 76.0))
    temps = {"indoor_f": 75.0, "outdoor_f": 95.0} if hot else {"indoor_f": 68.0, "outdoor_f": 30.0}
    cycle = [
        {"time": _at(f"{h:02d}:{m:02d}"), "type": "classification", "windows_recommended": False, **day}
        for h in range(first, last + 1)
        for m in (0, 30)
    ]
    start = {"time": _at(f"{first:02d}:00"), "type": "temp_update", **temps}
    stored = {"id": "o", "name": "Office", "entity": SWITCH, "heat": heat, "cool": cool}
    result = run_production_scenario(
        {
            "name": "comfort_period_interaction",
            "config": {**CONFIG, "comfort_periods": [stored], **config},
            "thermal_model": {**MODEL, "k_active_heat": 5.0},
            "use_coordinator": True,
            "skip_startup_coalesce": True,
            "events": sorted([start, *cycle, *events], key=lambda e: e["time"]),
            "assertions": [],
        },
        use_coordinator=True,
    )
    assert not result.callback_errors
    told: list[tuple[str, float]] = []
    for call in result.action_log:
        if call["service"] == "set_temperature" and (not told or told[-1][1] != call["data"]["temperature"]):
            told.append((f"{call['ts']:%H:%M}", call["data"]["temperature"]))
    return told


def _peak(during: str, **fields: Any) -> dict[str, Any]:
    peak = {"id": "p", "name": "Peak", "days": ["all"], "start": "14:10", "end": "17:10", "cost_tag": "high"}
    return {"schedules": [{**peak, "during_period": during, **fields}], "safety_heat": 60.8, "safety_cool": 86.0}


class TestHighCostPeriods:
    @pytest.mark.parametrize(
        ("hot", "limit", "expected"),
        [
            (False, {"preheat_max": 71.0}, [("13:00", 71), ("14:10", 67), ("16:00", 64), ("17:10", 68)]),
            (True, {"precool_min": 76.0}, [("13:00", 72), ("14:10", 76), ("16:00", 80), ("17:10", 76)]),
        ],
    )
    def test_lower_is_measured_from_the_comfort_period(self, hot, limit, expected):
        """4 F below (above, when cooling) the comfort period's temperature while both are on, then the normal one's."""
        told = _told([_entity("13:00", "on"), _entity("16:00", "off")], hot=hot, **_peak("lower", **limit))
        assert told[-4:] == expected

    @pytest.mark.parametrize(("hot", "held", "normal"), [(False, 60.8, 68), (True, 86.0, 76)])
    def test_off_stays_off_through_a_comfort_period(self, hot, held, normal):
        """The high-cost period's Off holds the safe temperature: a comfort period inside it writes nothing."""
        told = _told([_entity("15:00", "on"), _entity("16:00", "off")], hot=hot, **_peak("off"))
        assert told[-2:] == [("14:10", held), ("17:10", normal)]

    def test_a_comfort_period_outlasting_an_off_period_comes_back(self):
        told = _told([_entity("13:00", "on"), _entity("18:00", "off")], **_peak("off", preheat_max=68.0))
        assert told[-3:] == [("14:10", 60.8), ("17:10", 71), ("18:00", 68)]


class TestFireplace:
    FIRE_ON = {"fireplace_entity": FIRE, "fireplace_heat_hold": True}

    def test_the_hold_wins_and_the_period_returns_after_the_fire(self):
        fire = [_entity("08:00", "off", FIRE), _entity("09:40", "on", FIRE), _entity("11:00", "off", FIRE)]
        told = _told([_entity("09:10", "on"), _entity("12:20", "off"), *fire], last=13, **self.FIRE_ON)
        assert told[-4:] == [("09:10", 71), ("09:40", 60), ("11:00", 71), ("12:20", 68)]

    def test_a_period_during_the_fire_changes_nothing(self):
        fire = [_entity("08:00", "off", FIRE), _entity("09:10", "on", FIRE), _entity("11:10", "off", FIRE)]
        told = _told([_entity("09:40", "on"), _entity("10:40", "off"), *fire], last=13, **self.FIRE_ON)
        assert told[-2:] == [("09:10", 60), ("11:10", 68)]

    def test_without_the_hold_the_fire_does_not_touch_the_period(self):
        fire = [_entity("08:00", "off", FIRE), _entity("09:40", "on", FIRE), _entity("11:00", "off", FIRE)]
        config = {"fireplace_entity": FIRE, "fireplace_heat_hold": False}
        told = _told([_entity("09:10", "on"), _entity("12:20", "off"), *fire], last=13, **config)
        assert told[-2:] == [("09:10", 71), ("12:20", 68)]


@pytest.mark.parametrize(
    ("hot", "period", "limits", "held"),
    [
        (False, (62.0, 76.0), {"safety_heat": 66.0}, 66),  # colder than the lowest safe temperature
        (True, (68.0, 80.0), {"safety_cool": 78.0}, 78),  # warmer than the highest
    ],
)
def test_a_period_never_goes_past_the_safe_temperatures(hot, period, limits, held):
    told = _told([_entity("09:10", "on"), _entity("12:20", "off")], hot=hot, period=period, last=13, **limits)
    assert told[-2:] == [("09:10", held), ("12:20", 76 if hot else 68)]


class TestBedroomSensorAndSleep:
    def _bed(self, clock: str) -> dict[str, Any]:
        return {"time": _at(clock), "type": "remote_sensor_report", "entity": BED, "value_f": 64.0}

    def test_bedtime_ends_a_period_that_is_still_on(self):
        """At bedtime the sleep temperature applies and the bedroom sensor takes over, from the sleep temperature."""
        events = [_entity("21:00", "on"), _entity("23:20", "off"), self._bed("20:00")]
        events.append({"time": _at("22:30"), "type": "bedtime"})
        told = _told(events, first=20, last=23, sleep_indoor_temp_entity=BED)
        assert told[-2:] == [("21:00", 71), ("22:30", 64)]

    def test_a_period_on_before_wake_up_starts_at_wake_up(self):
        events = [_entity("05:00", "on"), _entity("08:00", "off"), self._bed("04:00")]
        events.append({"time": _at("06:30"), "type": "morning_wakeup"})
        told = _told(events, first=4, last=9, sleep_indoor_temp_entity=BED)
        assert told == [("04:00", 64), ("06:30", 71), ("08:00", 68)]
