"""Issue #1986: everything the user reads agrees with the thermostat while a linked zone holds back.

Occupant view: while another system heats the house, the briefing, the plan, the chart and Status quote the temperature
this zone's thermostat is really set to. Every scheduled write (the regular check, bedtime, wake-up, overnight
pre-cooling) keeps to it.
"""

from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.chart_setback import linked_band
from custom_components.climate_advisor.safety_hold import HOLD_LINKED, SafetyHold, held_edges
from tools.sim_harness.run_production import run_production_scenario
from tools.sim_harness.surfaces import run_scenario_surfaces

SIMULATIONS = Path(__file__).resolve().parents[1] / "tools" / "simulations"
NAMES = (
    "linked_house_heating_takeover_1986",
    "linked_room_waits_its_turn_1986",
    "linked_zone_no_cooling_against_heating_1986",
    "linked_zone_waits_while_another_runs_alone_1986",
)


def _scenario(name: str, **config) -> dict:
    path = next(SIMULATIONS.glob(f"*/{name}.json"))  # pending until the owner signs it, then golden
    scenario = json.loads(path.read_text(encoding="utf-8"))
    scenario["config"].update(config)
    return scenario


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize("name", NAMES)
def test_every_surface_agrees_with_the_thermostat(name, unit):
    run = run_scenario_surfaces(_scenario(name, temp_unit=unit), f"{name}_{unit}")
    assert not run.error
    assert run.compared.get("chart_band") and run.compared.get("briefing")
    assert [(d.surface, d.detail) for d in run.divergences] == []


@pytest.mark.parametrize("handler", ["bedtime", "wakeup"])
def test_bedtime_and_wake_up_keep_the_zone_at_the_safe_temperature(handler):
    scenario = _scenario(NAMES[0])
    moment = {"bedtime": "2026-01-13T22:30:00", "wakeup": "2026-01-14T06:30:00"}[handler]
    # the rooms' devices work all day: no takeover, so the hold is still on at bedtime and in the morning
    scenario["events"] = [e for e in scenario["events"] if e["time"] < "2026-01-13T13:10:00"]
    scenario["events"].append({"time": moment, "type": handler})
    scenario["assertions"] = []
    result = run_production_scenario(scenario, use_coordinator=True)
    sent = [a for a in result.action_log if a.get("service") == "set_temperature"]
    assert sent[0]["data"]["temperature"] == 68.0
    assert {a["data"]["temperature"] for a in sent[1:]} == {58.0}


@pytest.mark.parametrize("handler", ["handle_bedtime", "handle_morning_wakeup", "handle_pre_cool"])
def test_no_scheduled_write_forgets_the_linked_zones(handler):
    source = inspect.getsource(getattr(AutomationEngine, handler))
    assert len(re.findall(r"select_comfort_band\($", source, re.M)) == source.count("safety_hold=self._linked_hold")


_NOW = datetime(2026, 1, 13, 15, 30, tzinfo=UTC)
_CONFIG = {"comfort_heat": 68, "comfort_cool": 76, "safety_heat": 58.0, "safety_cool": 86.0}


def _hours(*hours: int) -> list[dict]:
    return [{"ts": _NOW.replace(hour=h, minute=0).isoformat(), "lower": 68.0, "upper": 76.0} for h in hours]


def test_the_chart_moves_the_hour_in_force_and_later_hours_only_when_the_choice_lasts():
    held = SafetyHold(heat=True, reasons=(HOLD_LINKED,))
    lowers = lambda ahead: [e["lower"] for e in linked_band(_hours(14, 15, 16), _NOW, held, ahead, _CONFIG)]  # noqa: E731
    assert lowers(held) == [68.0, 58.0, 58.0]
    assert lowers(None) == [68.0, 58.0, 68.0]
    empty = [{"ts": _NOW.isoformat(), "lower": None, "upper": None}]
    assert linked_band(empty, _NOW, held, held, _CONFIG) == empty


@pytest.mark.parametrize(("floor", "expected"), [(68.0, 67.0), (58.5, 58.0), (57.0, 57.0)])
def test_a_zone_that_waits_never_waits_past_its_safe_temperature(floor, expected):
    hold = SafetyHold(reasons=(HOLD_LINKED,), back_heat_f=1.0, back_cool_f=1.0)
    assert held_edges(floor, 76.0, hold, (58.0, 86.0)) == (expected, 77.0)
    assert held_edges(floor, 85.5, hold, (58.0, 86.0)) == (expected, 86.0)


def test_two_holds_merge_to_the_larger_wait():
    one = SafetyHold(reasons=(HOLD_LINKED,), back_heat_f=1.0)
    both = one.merge(SafetyHold(cool=True, reasons=(HOLD_LINKED,), back_heat_f=0.5))
    assert (both.back_heat_f, both.cool, both.heat, both.any) == (1.0, True, False, True)
