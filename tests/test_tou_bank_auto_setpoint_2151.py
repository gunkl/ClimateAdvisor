"""Issue #2151: a thermostat that holds its setpoint in ``auto`` is told the pre-heat once, not every five minutes.

Occupant story: before a high-cost period the house is pre-heated. A Netatmo-like heat-only thermostat (device profile
``auto_holds_setpoint``) holds the setpoint while it reports ``auto``. Climate Advisor read that as "not held" and sent
the same setpoint at every 5-minute check: each write restarts the thermostat's temporary setpoint and uses up its
cloud's request allowance. When the period started, the comfort temperature was not sent until the next 30-minute cycle.
"""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.climate_advisor import automation as automation_module
from custom_components.climate_advisor.scheduler import TOUPhase, TOUPhaseResolution
from custom_components.climate_advisor.time_of_use_live import TimeOfUseLive
from tests.test_hvac_mode_alignment import NOW, _netatmo_engine
from tools.sim_harness.run_production import run_production_scenario

_GOLDEN = Path(__file__).resolve().parent.parent / "tools" / "simulations" / "golden"
_BANK_F = 76.0
_COMFORT_F = 68.0


# ── the whole pre-heat, through the real coordinator and engine ──────────────────────────────────────────────────
def _pre_heat_day(profiles: list[str], start_mode: str) -> dict:
    """A cold day with a high-cost period at 16:15; the pre-heat runs from 14:00."""
    source = json.loads((_GOLDEN / "tou_home_heat_bank_ends_no_hvac_action_1416.json").read_text(encoding="utf-8"))
    scenario = copy.deepcopy(source)
    scenario["device_profiles"] = profiles
    scenario["assertions"] = []
    scenario["config"].update(
        thermostat_hvac_modes=["off", "heat", "auto"],
        thermostat_supported_features=1,
        initial_thermostat_mode=start_mode,
    )
    scenario["events"] = [e for e in scenario["events"] if e["time"] < "2026-01-13T16:00:00"]
    scenario["events"].append(
        {"time": "2026-01-13T16:20:00", "type": "temp_update", "indoor_f": 73.0, "outdoor_f": 30.0}
    )
    return scenario


def _setpoint_writes(scenario: dict) -> list[tuple[str, float]]:
    """(HH:MM, setpoint) of every write, on a thermostat Climate Advisor already knows to hold its setpoint in auto.

    The first explicit ``heat`` switch (the #1756 boost, sent until that is learned) is not what this test is about,
    so it is skipped here the way ``_auto_holds_setpoint`` skips it.
    """
    real = automation_module.decide_explicit_mode_switch
    with patch.object(
        automation_module,
        "decide_explicit_mode_switch",
        lambda **kw: real(**{**kw, "auto_holds_setpoint": True}),
    ):
        result = run_production_scenario(scenario, use_coordinator=True)
    assert result.callback_errors == []
    return [
        (str(e["ts"])[11:16], float(e["data"]["temperature"]))
        for e in result.action_log
        if e.get("domain") == "climate" and e.get("service") == "set_temperature"
    ]


@pytest.mark.parametrize(
    ("profiles", "start_mode"),
    [([], "heat"), (["auto_holds_setpoint"], "auto")],
    ids=["reports_heat", "holds_in_auto"],
)
def test_the_pre_heat_is_sent_once_per_cycle_and_ends_on_time(profiles, start_mode):
    writes = _setpoint_writes(_pre_heat_day(profiles, start_mode))
    assert writes == [
        ("14:00", _BANK_F),  # the pre-heat starts
        ("15:30", _BANK_F),  # the regular cycle re-confirms it
        ("16:15", _COMFORT_F),  # the high-cost period starts: comfort now, not at the next cycle
    ]


# ── what counts as holding the pre-heat ──────────────────────────────────────────────────────────────────────────
def _holds(
    *,
    mode: str = "heat",
    live: str = "auto",
    setpoint: float = 72.0,
    commanded: float = 72.0,
    modes: tuple[str, ...] = ("auto", "heat", "off"),
) -> bool:
    """``_holds_bank`` for a 72 F bank, asked of the real engine predicate."""
    engine = _netatmo_engine()
    state = engine.hass.states.get.return_value
    state.state = live
    state.attributes["temperature"] = setpoint
    state.attributes["hvac_modes"] = list(modes)
    engine._pending_setpoint_single = commanded
    engine._pending_setpoint_mode = mode
    tou = object.__new__(TimeOfUseLive)
    tou.host = SimpleNamespace(
        hass=engine.hass,
        engine=engine,
        config={"temp_unit": "fahrenheit"},
        controlled_thermostat=MagicMock(return_value=engine.climate_entity),
    )
    tou._bank_written = None
    return tou._holds_bank(
        TOUPhaseResolution(
            phase=TOUPhase.PRECONDITIONING,
            target=72.0,
            mode=mode,
            schedule_id="s1",
            schedule_start=NOW + timedelta(hours=1),
            precondition_start=NOW,
        )
    )


def test_a_heat_only_thermostat_holding_the_setpoint_in_auto_holds_the_pre_heat():
    assert _holds() is True


@pytest.mark.parametrize(
    "case",
    [
        pytest.param({"setpoint": 66.0}, id="its_own_schedule_replaced_the_setpoint"),
        pytest.param({"setpoint": 68.0, "commanded": 68.0}, id="it_holds_the_comfort_setpoint_instead"),
        pytest.param({"modes": ("auto", "heat", "cool", "off")}, id="auto_on_a_heat_cool_thermostat"),
        pytest.param({"mode": "cool", "modes": ("auto", "cool", "off")}, id="a_pre_cool_is_never_held_in_auto"),
        pytest.param({"live": "off"}, id="switched_off"),
    ],
)
def test_anything_else_is_still_sent_again(case):
    assert _holds(**case) is False
