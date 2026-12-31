"""Issue #2155: a heat-only thermostat that holds Climate Advisor's setpoint in ``auto`` was not changed by hand.

Occupant story: a Netatmo-like thermostat (device profile ``auto_holds_setpoint``) reports ``heat`` for a moment, then
``auto`` while it holds the temperature Climate Advisor sent. That step was read as a manual change: Climate Advisor
paused for 15 minutes, sent the heat command (a boost) and the temperature again, and the same thing happened again.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from tests.test_hvac_mode_alignment import _netatmo_engine
from tests.test_tou_bank_auto_setpoint_2151 import _pre_heat_day
from tools.sim_harness.run_production import run_production_scenario


@pytest.mark.parametrize("start_mode", ["auto", "heat"])
def test_a_pre_heat_is_not_interrupted_by_a_manual_change_nobody_made(start_mode):
    """The whole pre-heat, with nothing learned about the thermostat beforehand."""
    result = run_production_scenario(_pre_heat_day(["auto_holds_setpoint"], start_mode), use_coordinator=True)
    assert result.callback_errors == []
    sent = [e for e in result.action_log if e.get("domain") == "climate"]
    assert [
        (str(e["ts"])[11:16], float(e["data"]["temperature"])) for e in sent if e["service"] == "set_temperature"
    ] == [("14:00", 76.0), ("15:30", 76.0), ("16:15", 68.0)]
    assert sum(e["service"] == "set_hvac_mode" for e in sent) <= 1, "the heat command is a boost: at most once"
    assert not [e for e in result.event_log if "override_detected" in str(e)]


def _is_manual(
    *,
    old: str = "heat",
    new: str = "auto",
    setpoint: float = 70.0,
    commanded: str = "heat",
    modes: tuple[str, ...] = ("auto", "heat", "off"),
) -> bool:
    """Whether the thermostat listener takes ``old`` -> ``new`` for a new manual change; Climate Advisor sent 70 F."""
    engine = _netatmo_engine(modes=modes)
    engine._pending_setpoint_single = 70.0
    engine._pending_setpoint_mode = "heat"
    engine._last_commanded_hvac_mode = commanded
    engine._manual_override_active = False
    attributes = engine.hass.states.get.return_value.attributes
    change = SimpleNamespace(
        old_state=SimpleNamespace(state=old, attributes=dict(attributes)),
        new_state=SimpleNamespace(state=new, attributes={**attributes, "temperature": setpoint}),
        is_availability_recovery=False,
        is_expected_confirmation=False,
    )
    zone = SimpleNamespace(automation_engine=engine, _current_classification=SimpleNamespace(hvac_mode="heat"))
    return ClimateAdvisorCoordinator._mode_override_candidates(zone, change)[1]


def test_auto_holding_the_setpoint_sent_is_not_a_manual_change():
    assert _is_manual() is False


@pytest.mark.parametrize(
    "case",
    [
        pytest.param({"setpoint": 62.0}, id="back_to_the_thermostats_own_schedule"),
        pytest.param({"new": "off"}, id="switched_off"),
        pytest.param({"modes": ("auto", "heat", "cool", "off")}, id="auto_on_a_heat_cool_thermostat"),
        pytest.param({"old": "off", "commanded": "off"}, id="switched_on_while_climate_advisor_wants_it_off"),
    ],
)
def test_a_real_change_is_still_a_manual_change(case):
    assert _is_manual(**case) is True
