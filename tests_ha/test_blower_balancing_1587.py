"""Real-HA tests for Issue #1587 step 5: Climate Advisor runs the blower to even out the rooms.

Occupant story: a forced-air house with a cold den and a warm loft. Climate Advisor has learned that running the
furnace blower on its own evens out these rooms ("helps"). Someone is home, heating is idle and the rooms drift 4 °F
apart: Climate Advisor turns the blower on by itself, the rooms come back together and it turns the blower back to
auto. ``binary_sensor.<zone>_blower_would_help_balance`` is on while that would help, also with Climate Advisor's own
runs switched off (for the person's own automations). Nothing runs while nobody is home or in observe-only; a blower the
person changes is theirs; a blower-off owed at a restart is sent. Home Assistant's assistant describes it. Real Home
Assistant: the real coordinator, its timers and listeners, the simulated thermostat, the binary sensor platform, the
Status endpoint and the assistant tools.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.components.llm import async_get_tools
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component

from custom_components.climate_advisor import blower_learning as bl
from custom_components.climate_advisor import feature_states
from custom_components.climate_advisor.api import ClimateAdvisorStatusView
from custom_components.climate_advisor.const import OCCUPANCY_TOGGLE_CONFIRM_SECONDS

pytestmark = pytest.mark.house

MAIN = "sensor.hall_temperature"
DEN = "sensor.den_temperature"
LOFT = "sensor.loft_temperature"
HOME = "input_boolean.home"
ROOMS = [
    {"id": "a" * 32, "name": "Den", "sensor": DEN},
    {"id": "b" * 32, "name": "Loft", "sensor": LOFT},
]
_TEMP_F = {"unit_of_measurement": "°F", "device_class": "temperature"}
_APART = {MAIN: "70.0", DEN: "66.0", LOFT: "74.0"}  # 4 F from their targets on average
_EVEN = {MAIN: "70.0", DEN: "69.7", LOFT: "70.3"}  # 0.3 F
_START = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)  # a winter day, outside the sleep window
CTX = "heating|closed|longer"
KEY = "blower_would_help_balance"


async def _house(make_house, *, home: str = "on", **ca: Any):
    house = await make_house(
        units="us",
        fan="hvac_fan",
        contacts=[],
        profile="scripted",
        startup="settled",
        start=_START,
        initial_indoor_f=70.0,
        outdoor_f=55.0,
        high_f=60.0,
        low_f=45.0,
        initial_hvac_mode="heat",
        extra_states={**_APART, HOME: home},
        ca_config={
            "indoor_temp_source": "sensor",
            "indoor_temp_entity": MAIN,
            "rooms": ROOMS,
            "home_toggle_entity": HOME,
            "fan_min_runtime_per_hour": 0,
            "comfort_heat": 62,
            "setback_heat": 58,
            **ca,
        },
    )
    _read_rooms(house)
    await house.advance(minutes=1)
    return house


def _read_rooms(house, readings: dict[str, str] | None = None) -> None:
    for entity_id, value in (readings or _APART).items():
        house.hass.states.async_set(entity_id, value, _TEMP_F, force_update=True)


async def _minutes(house, minutes: int, readings: dict[str, str] | None = None) -> None:
    """Advance a minute at a time, the room sensors reporting every minute."""
    for _ in range(minutes):
        _read_rooms(house, readings)
        await house.advance(minutes=1)


def _ca_fan_modes(house, since: int = 0) -> list[str]:
    return [
        c.data["fan_mode"]
        for c in house.calls[since:]
        if c.origin.startswith("ca:") and c.domain == "climate" and c.service == "set_fan_mode"
    ]


def _live(house):
    return house.coordinator._blower_balance_live()


def _learned_it_helps(house) -> None:
    """What earlier tests and runs taught it: in this situation the blower evens out these rooms."""
    live = _live(house)
    for i in range(bl.VERDICT_MIN_RUNS):
        live.store.add(CTX, bl.RunResult(_START - timedelta(days=2, hours=i), 1.2, bl.SOURCE_TRIAL, bl.OCC_AWAY))


def _events(house, kind: str) -> list[dict]:
    return [e for e in house.coordinator._event_log if e.get("type") == kind]


async def _status(house) -> dict:
    request = SimpleNamespace(
        app={"hass": house.hass}, query={}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    return json.loads((await ClimateAdvisorStatusView().get(request)).text)


async def test_the_blower_runs_at_home_until_the_rooms_even_out(make_house) -> None:
    house = await _house(make_house)
    await _minutes(house, 20)
    assert _ca_fan_modes(house) == [], "nothing is known yet: no balancing run, and no test while someone is home"
    assert house.sensor(KEY).state == "off"
    assert house.sensor(KEY).attributes["verdict"] == "unknown"

    _learned_it_helps(house)
    await _minutes(house, 6)  # the 5-minute check
    assert _ca_fan_modes(house) == ["on"]
    assert house.thermostat.fan_mode == "on"
    live = _live(house)
    assert live.balancing is not None and live.trial is None
    signal = house.sensor(KEY)
    assert signal.state == "on"
    assert signal.attributes["balancing"] is True and signal.attributes["verdict"] == "helps"
    assert signal.attributes["spread"] == pytest.approx(4.0) and signal.attributes["start_spread"] == 2.0
    assert house.sensor("fan_status").state == "active", "Climate Advisor's own blower"
    assert house.sensor("fan_status").attributes["blower_balance"]["balancing"] is True
    assert not house.coordinator.automation_engine.fan_owner.override_active, "its own blower is not an override"
    status = await _status(house)
    assert status["blower_balancing"]["until"] == live.balancing.until.isoformat()
    assert status["blower_test"] is None
    assert _events(house, "blower_balance_started")
    view = house.coordinator.blower_balance_view()
    assert view["balancing"] is not None and view["runs"] is True and view["would_help"] is True

    # the rooms even out: at the next check the blower goes back to auto
    await _minutes(house, 6, _EVEN)
    assert _ca_fan_modes(house) == ["on", "auto"]
    assert house.thermostat.fan_mode == "auto"
    assert live.balancing is None
    assert _events(house, "blower_balance_ended")[-1]["why"] == "the rooms evened out"
    assert house.sensor(KEY).state == "off"
    assert (await _status(house))["blower_balancing"] is None
    assert house.coordinator.automation_engine.fan_owner.blower_trial_credit_s(datetime.now(UTC)) > 0, (
        "its minutes count toward Fan Minimum Runtime"
    )
    # measured like any other blower run (here against the quiet stretch after it: the test clock stands still
    # within a step, so the thermostat's echo carries the same time as the sample before the run)
    await _minutes(house, 6, _EVEN)
    results = [r for r in live.store.results[CTX] if r.source == bl.SOURCE_BALANCE]
    assert len(results) == 1 and results[0].occupancy == bl.OCC_HOME and results[0].improvement_f > 1.0

    # the rooms drift apart again: no new run for 30 minutes after the last one ended
    await _minutes(house, 20)
    assert _ca_fan_modes(house) == ["on", "auto"]
    await _minutes(house, 10)
    assert _ca_fan_modes(house) == ["on", "auto", "on"]


async def test_with_runs_off_only_the_signal_says_so(make_house) -> None:
    house = await _house(make_house, blower_balance_runs=False)
    _learned_it_helps(house)
    await _minutes(house, 11)
    assert _ca_fan_modes(house) == []
    signal = house.sensor(KEY)
    assert signal.state == "on", "kept for the person's own automations"
    assert signal.attributes["balancing"] is False and signal.attributes["blocked_by"] is None
    # the person's automation runs the blower: Climate Advisor leaves it alone and learns from it
    await house.occupant_sets_fan_mode("on")
    await _minutes(house, 11)
    assert _ca_fan_modes(house) == [] and house.thermostat.fan_mode == "on"


async def test_nothing_runs_while_nobody_is_home(make_house) -> None:
    house = await _house(make_house)
    _learned_it_helps(house)
    house.hass.states.async_set(HOME, "off")
    await house.advance(seconds=OCCUPANCY_TOGGLE_CONFIRM_SECONDS + 5)
    await _minutes(house, 20)
    assert _ca_fan_modes(house) == [], "the verdict is known: no test; nobody home: no balancing run"
    assert house.sensor(KEY).state == "off"


async def test_nothing_runs_in_observe_only(make_house) -> None:
    house = await _house(make_house)
    _learned_it_helps(house)
    await house.set_automation(False)
    await _minutes(house, 20)
    assert _ca_fan_modes(house) == []
    assert house.sensor(KEY).state == "on", "observe-only still shows the signal"


async def test_the_person_changing_the_blower_keeps_it(make_house) -> None:
    house = await _house(make_house)
    _learned_it_helps(house)
    await _minutes(house, 6)
    assert _ca_fan_modes(house) == ["on"], "precondition: a balancing run runs"
    await house.occupant_sets_fan_mode("auto")
    await _minutes(house, 6)  # an earlier reading could be the one from before the run
    assert _live(house).balancing is None
    assert _events(house, "blower_balance_ended")[-1]["why"] == "released"
    since = len(house.calls)
    await house.occupant_sets_fan_mode("on")  # the person's own blower now
    await _minutes(house, 20, _EVEN)
    assert _ca_fan_modes(house, since) == [], "Climate Advisor never stops the person's blower"
    assert house.thermostat.fan_mode == "on"


async def test_an_owed_blower_off_is_sent_after_a_restart(make_house) -> None:
    house = await _house(make_house)
    _learned_it_helps(house)
    await _minutes(house, 6)
    assert house.thermostat.fan_mode == "on", "precondition: a balancing run runs"
    await house.restart()
    _read_rooms(house, _EVEN)
    await _minutes(house, 2, _EVEN)
    assert house.thermostat.fan_mode == "auto", "the run's blower is turned back off after a restart"
    await _minutes(house, 10, _EVEN)
    assert _live(house).store.off_pending is None


async def test_the_signal_is_unavailable_with_learning_off(make_house) -> None:
    house = await _house(make_house, blower_balance_learning=False)
    await _minutes(house, 6)
    assert house.sensor(KEY).state == "unavailable"


async def test_no_signal_for_a_zone_without_forced_air(make_house) -> None:
    house = await _house(make_house, heating_system="radiators")
    registry = er.async_get(house.hass)
    entry_id = house.ca_entry.entry_id
    assert registry.async_get_entity_id("binary_sensor", "climate_advisor", f"{entry_id}_{KEY}") is None


def _ctx() -> llm.LLMContext:
    return llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)


async def _tools(hass) -> dict:
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    result = await async_get_tools(hass, _ctx(), "homeassistant")
    return {t.name: t for t in result.tools if t.name.startswith("climate_advisor__")}


async def _call(hass, tool) -> llm.ToolResult:
    return await tool.async_call(hass, llm.ToolInput(tool_name=tool.name, tool_args={}), _ctx())


async def test_the_assistant_describes_the_balancing_run(make_house) -> None:
    house = await _house(make_house)
    tools = await _tools(house.hass)
    described = (await _call(house.hass, tools["climate_advisor__describe_zone"])).data["zones"][0]
    blower = described["blower_balancing"]
    assert blower["learning"] is True and blower["running_to_balance"] is False
    assert blower["signal_entity"].startswith("binary_sensor.") and blower["signal_entity"].endswith(KEY)
    _learned_it_helps(house)
    await _minutes(house, 6)
    described = (await _call(house.hass, tools["climate_advisor__describe_zone"])).data["zones"][0]
    assert described["blower_balancing"]["running_to_balance"] is True
    assert "even out the rooms" in described["blower_balancing"]["summary"]


async def test_check_setup_names_a_thermostat_whose_blower_cannot_run_on_its_own(make_house) -> None:
    house = await _house(make_house)
    tools = await _tools(house.hass)
    zone = (await _call(house.hass, tools["climate_advisor__check_setup"])).data["zones"][0]
    assert not [p for p in zone["problems"] if p.get("check") == "blower_fan_modes"]
    state = house.hass.states.get(house.ca_entry.data["climate_entity"])
    house.hass.states.async_set(state.entity_id, state.state, {**state.attributes, "fan_modes": ["auto"]})
    zone = (await _call(house.hass, tools["climate_advisor__check_setup"])).data["zones"][0]
    (problem,) = [p for p in zone["problems"] if p.get("check") == "blower_fan_modes"]
    assert problem["setting"] == "blower_balance_learning" and "Blower Balancing Learning" in problem["what_to_do"]


async def test_the_assistant_helpers_edges(make_house) -> None:
    from custom_components.climate_advisor import llm as ca_llm

    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    climate = entry.data["climate_entity"]

    class _Broken:
        def blower_balance_view(self) -> dict:
            raise RuntimeError("half built")

    assert feature_states.blower_balancing(hass, entry, _Broken()) is None
    assert feature_states.blower_balancing(hass, entry, object()) is None
    attributes = dict(hass.states.get(climate).attributes)
    hass.states.async_set(climate, "unavailable", {})
    assert ca_llm._blower_problems(hass, entry) == [], "the entity health sweep reports an unavailable thermostat"
    # a zone that is not running is still checked, from the thermostat's own fan modes
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_set(climate, "heat", {**attributes, "fan_modes": ["auto"]})
    (problem,) = ca_llm._blower_problems(hass, entry)
    assert problem["check"] == "blower_fan_modes" and problem["entity_id"] == climate
    hass.states.async_set(climate, "heat", {**attributes, "fan_modes": ["auto", "on"]})
    assert ca_llm._blower_problems(hass, entry) == []
