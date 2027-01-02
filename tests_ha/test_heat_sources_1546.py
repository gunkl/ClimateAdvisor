"""Real-HA tests for Issue #1546 (part 1): a second thermostat in one zone and the Heat source selector.

Occupant story (#1350): a pellet boiler on a heat-only thermostat plus a heat-pump split in the same room. The zone
gets a ``select`` with Main / Second / Both. Picking Second hands heating to the split and turns the boiler off once;
the choice is kept in the zone's settings (no reload) and survives a restart without any command being re-sent.
Real Home Assistant, two real simulated climate entities, the real coordinator and select platform.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests_ha.house.builder import CLIMATE_ENTITY, SIM_DOMAIN

pytestmark = [pytest.mark.house, pytest.mark.unit_sensitive]

_START = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)  # Thursday 14:00, a cold afternoon
_SPLIT = "climate.split"


async def _add_split(house) -> None:
    """The second thermostat: a heat-and-cool split, its own simulated device."""
    entry = MockConfigEntry(domain=SIM_DOMAIN, title="Split", data={**house.sim_entry.data, "name": "Split"})
    entry.add_to_hass(house.hass)
    assert await house.hass.config_entries.async_setup(entry.entry_id)
    await house.hass.async_block_till_done()
    assert house.hass.states.get(_SPLIT) is not None, "split entity id changed"


async def _house(make_house, *, second: bool = True, **ca: object):
    config: dict[str, object] = {"heating_system": "radiators"}
    if second:
        config["second_climate_entity"] = _SPLIT
        config["second_heating_system"] = "heat_pump"
    config.update(ca)
    return await make_house(
        start=_START,
        initial_indoor_f=64.0,
        outdoor_f=30.0,
        high_f=38.0,
        low_f=24.0,
        initial_hvac_mode="heat",
        startup="settled",
        sim_config={"heat_only": True},  # the boiler's thermostat offers heat only
        before_ca_setup=_add_split if second else None,
        ca_config=config,
    )


def _select_id(house) -> str | None:
    from homeassistant.helpers import entity_registry as er

    return er.async_get(house.hass).async_get_entity_id("select", house.ca_entry.domain, _unique(house))


def _unique(house) -> str:
    return f"{house.ca_entry.entry_id}_heat_source"


def _mode(house, entity_id: str) -> str:
    return house.hass.states.get(entity_id).state


def _commands(house, entity_id: str, since: int = 0) -> list:
    return [c for c in house.calls[since:] if c.domain == "climate" and c.entity_id == entity_id]


async def _pick(house, option: str) -> None:
    select_id = _select_id(house)
    assert select_id is not None  # narrowing: the zone has a second source, so the select exists
    await house.hass.services.async_call(
        "select", "select_option", {"entity_id": select_id, "option": option}, blocking=True
    )
    await house._drain()


async def test_the_selector_exists_only_with_a_second_source(make_house):
    from homeassistant.helpers import entity_registry as er

    house = await _house(make_house)
    select_id = _select_id(house)
    assert select_id is not None
    state = house.hass.states.get(select_id)
    assert state.state == "main"
    assert state.attributes["options"] == ["main", "second", "both"]
    entry = er.async_get(house.hass).async_get(select_id)
    assert entry.entity_category is er.EntityCategory.CONFIG
    assert entry.translation_key == "heat_source" and entry.has_entity_name
    assert state.name.endswith("Heat source")

    # Removing the second thermostat in Settings (then the reload it asks for) leaves no stale entity behind.
    data = {k: v for k, v in house.ca_entry.data.items() if k not in ("second_climate_entity", "heat_source")}
    house.hass.config_entries.async_update_entry(house.ca_entry, data=data)
    await house.reload_zone()
    assert _select_id(house) is None
    assert house.hass.states.get(select_id) is None


async def test_a_one_thermostat_zone_has_no_selector(make_house):
    house = await _house(make_house, second=False)
    assert _select_id(house) is None
    assert house.coordinator.sources.router is None


async def test_second_hands_heating_to_the_split_and_turns_the_boiler_off_once(make_house):
    house = await _house(make_house)
    coordinator = house.coordinator
    assert _mode(house, CLIMATE_ENTITY) == "heat"
    mark = len(house.calls)

    await _pick(house, "second")
    assert house.coordinator is coordinator  # applied live: no reload
    assert house.ca_entry.data["heat_source"] == "second"
    assert house.hass.states.get(_select_id(house)).state == "second"
    assert _mode(house, _SPLIT) == "heat"
    assert _mode(house, CLIMATE_ENTITY) == "off"
    offs = [c for c in _commands(house, CLIMATE_ENTITY, mark) if c.data.get("hvac_mode") == "off"]
    assert len(offs) == 1, _commands(house, CLIMATE_ENTITY, mark)
    assert all(c.origin.startswith("ca:") for c in _commands(house, _SPLIT, mark))

    # An hour of normal running: the boiler is never switched off again, nor back on.
    await house.advance(hours=1)
    later = _commands(house, CLIMATE_ENTITY, mark)
    assert len(later) == 1, later
    assert _mode(house, CLIMATE_ENTITY) == "off"

    # Both: the boiler joins the split.
    await _pick(house, "both")
    assert _mode(house, CLIMATE_ENTITY) == "heat"
    assert _mode(house, _SPLIT) == "heat"

    # Back to Main: the split is turned off once.
    mark = len(house.calls)
    await _pick(house, "main")
    assert _mode(house, CLIMATE_ENTITY) == "heat"
    assert _mode(house, _SPLIT) == "off"
    split_offs = [c for c in _commands(house, _SPLIT, mark) if c.data.get("hvac_mode") == "off"]
    assert len(split_offs) == 1, _commands(house, _SPLIT, mark)


async def test_the_choice_survives_a_restart_without_resending_commands(make_house):
    house = await _house(make_house)
    await _pick(house, "second")
    assert _mode(house, CLIMATE_ENTITY) == "off"

    mark = len(house.calls)
    await house.restart()
    assert house.hass.states.get(_select_id(house)).state == "second"
    assert house.coordinator.sources.heat_source_setting() == "second"
    assert _mode(house, _SPLIT) == "heat"
    assert _mode(house, CLIMATE_ENTITY) == "off"
    # The boiler was already off: nothing turns it off again, nothing turns it back on.
    assert _commands(house, CLIMATE_ENTITY, mark) == []

    await house.reload_zone()
    assert house.hass.states.get(_select_id(house)).state == "second"
    await house.advance(minutes=30)
    assert _commands(house, CLIMATE_ENTITY, mark) == []
    assert _mode(house, _SPLIT) == "heat"


async def test_settings_and_the_entity_update_each_other(make_house):
    house = await _house(make_house)
    coordinator = house.coordinator
    # A Settings save of the live key (the entry update listener) moves the entity and the routing, no reload.
    house.hass.config_entries.async_update_entry(house.ca_entry, data={**house.ca_entry.data, "heat_source": "second"})
    await house._drain()
    assert house.coordinator is coordinator
    assert house.hass.states.get(_select_id(house)).state == "second"
    assert _mode(house, _SPLIT) == "heat"
    assert _mode(house, CLIMATE_ENTITY) == "off"


async def _boiler_on_by_hand(house) -> None:
    await house.hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": CLIMATE_ENTITY, "hvac_mode": "heat"},
        blocking=True,
        context=house._occupant_context(),
    )
    await house._drain()


async def test_a_boiler_switched_on_by_hand_while_ha_is_down_is_turned_off_once_at_the_restart(make_house):
    house = await _house(make_house)
    await _pick(house, "second")
    assert _mode(house, CLIMATE_ENTITY) == "off"

    mark = len(house.calls)
    await house.restart(while_down=_boiler_on_by_hand)
    assert house.coordinator.sources.heat_source_setting() == "second"
    assert _mode(house, CLIMATE_ENTITY) == "off"  # the selection applies at start
    await house.advance(minutes=30)
    ca_offs = [
        c
        for c in _commands(house, CLIMATE_ENTITY, mark)
        if c.origin.startswith("ca:") and c.data.get("hvac_mode") == "off"
    ]
    assert len(ca_offs) == 1, _commands(house, CLIMATE_ENTITY, mark)
    assert _mode(house, _SPLIT) == "heat"


async def test_a_restart_in_the_middle_of_a_switch_leaves_only_the_selected_source_heating(make_house):
    """Second is saved (with another setting, so the zone reloads) while the boiler still heats."""
    house = await _house(make_house)
    assert _mode(house, CLIMATE_ENTITY) == "heat" and _mode(house, _SPLIT) == "off"

    async def _save_second_while_down(h) -> None:
        h.hass.config_entries.async_update_entry(
            h.ca_entry, data={**h.ca_entry.data, "heat_source": "second", "comfort_heat": 69.0}
        )
        await h._drain()

    await house.restart(while_down=_save_second_while_down)
    assert house.coordinator.sources.heat_source_setting() == "second"
    assert _mode(house, CLIMATE_ENTITY) == "off"
    assert _mode(house, _SPLIT) == "heat"
    await house.advance(minutes=30)
    assert _mode(house, CLIMATE_ENTITY) == "off" and _mode(house, _SPLIT) == "heat"


async def test_a_manual_change_on_the_boiler_not_in_use_gets_the_grace_then_is_taken_back(make_house):
    house = await _house(make_house, manual_grace_seconds=1800)
    await _pick(house, "second")
    mark = len(house.calls)
    await _boiler_on_by_hand(house)
    await house.advance(minutes=25)
    assert _mode(house, CLIMATE_ENTITY) == "heat"  # inside the grace: left alone
    ca_to_boiler = [c for c in _commands(house, CLIMATE_ENTITY, mark) if c.origin.startswith("ca:")]
    assert ca_to_boiler == [], ca_to_boiler
    await house.advance(minutes=10)
    assert _mode(house, CLIMATE_ENTITY) == "off"  # the grace is over: Climate Advisor takes the boiler back
    assert _mode(house, _SPLIT) == "heat"


async def test_both_leaves_the_split_alone_during_its_grace_then_takes_it_back(make_house):
    house = await _house(make_house, manual_grace_seconds=1800)
    await _pick(house, "both")
    assert _mode(house, _SPLIT) == "heat"
    await house.hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": _SPLIT, "hvac_mode": "off"},
        blocking=True,
        context=house._occupant_context(),
    )
    await house._drain()
    mark = len(house.calls)
    await house.advance(minutes=25)  # CA keeps writing its setpoint to the boiler meanwhile
    assert _mode(house, _SPLIT) == "off"
    assert [c for c in _commands(house, _SPLIT, mark) if c.origin.startswith("ca:")] == []
    await house.advance(minutes=10)
    assert _mode(house, _SPLIT) == "heat"


async def test_reconfigure_refuses_the_zones_own_extra_thermostat_as_its_thermostat(make_house):
    from homeassistant.config_entries import SOURCE_RECONFIGURE
    from homeassistant.data_entry_flow import FlowResultType

    house = await _house(make_house)
    hass = house.hass
    result = await hass.config_entries.flow.async_init(
        house.ca_entry.domain, context={"source": SOURCE_RECONFIGURE, "entry_id": house.ca_entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"weather_entity": "weather.house", "climate_entity": _SPLIT, "notify_service": "notify.notify"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"climate_entity": "second_source_same_as_main"}
    assert house.ca_entry.data["climate_entity"] == CLIMATE_ENTITY


async def test_a_new_zone_on_another_zones_extra_thermostat_is_refused(make_house):
    from homeassistant.data_entry_flow import FlowResultType

    house = await _house(make_house)
    hass = house.hass
    result = await hass.config_entries.flow.async_init(house.ca_entry.domain, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"weather_entity": "weather.house", "climate_entity": _SPLIT, "notify_service": "notify.notify"},
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_both_to_second_saved_while_down_turns_the_boiler_off_at_the_start(make_house):
    """Both ran, then Second was saved while Home Assistant was down: the split already heats, so only the start
    re-route turns the boiler off (no heating decision needs to write anything)."""
    house = await _house(make_house)
    await _pick(house, "both")
    assert _mode(house, CLIMATE_ENTITY) == "heat" and _mode(house, _SPLIT) == "heat"

    async def _save_second_while_down(h) -> None:
        h.hass.config_entries.async_update_entry(h.ca_entry, data={**h.ca_entry.data, "heat_source": "second"})
        await h._drain()

    await house.restart(while_down=_save_second_while_down)
    assert _mode(house, CLIMATE_ENTITY) == "off"
    assert _mode(house, _SPLIT) == "heat"


# ------------------------------------------------- remote-sensor steering follows the source in use (#1838 + #1546)
_ROOM = "sensor.house_room_average"
_STEER = {
    "indoor_temp_source": "sensor",
    "indoor_temp_entity": _ROOM,
    "main_sensor_location": "remote",
    "second_main_sensor_location": "remote",
    "sleep_time": "20:30",
    "wake_time": "06:30",
    "manual_grace_seconds": 3600,
    "override_confirm_seconds": 60,
    "fan_min_runtime_per_hour": 0,
}


async def _split_and_cold_room(house) -> None:
    await _add_split(house)
    # In the house's own unit, as Home Assistant reports a temperature sensor (Issue #1970: the unit matrix)
    if house.units == "metric":
        state, unit = f"{(64.0 - 32.0) * 5.0 / 9.0:.2f}", "°C"
    else:
        state, unit = "64.0", "°F"
    house.hass.states.async_set(_ROOM, state, {"unit_of_measurement": unit, "device_class": "temperature"})


def _step_f(house) -> float:
    """One steering step in internal F: 2 F, or 1 C on a metric install."""
    from custom_components.climate_advisor.const import REMOTE_OFFSET_STEP_C, REMOTE_OFFSET_STEP_F

    return REMOTE_OFFSET_STEP_C * 1.8 if house.units == "metric" else REMOTE_OFFSET_STEP_F


async def _steer_house(make_house, **ca: object):
    house = await make_house(
        start=_START,
        initial_indoor_f=72.0,  # both thermostats read warm and sit idle; the room's main sensor reads 64 F
        outdoor_f=30.0,
        high_f=38.0,
        low_f=24.0,
        initial_hvac_mode="heat",
        startup="settled",
        before_ca_setup=_split_and_cold_room,
        ca_config={"second_climate_entity": _SPLIT, **_STEER, **ca},
    )
    plain = house.coordinator.automation_engine._remote_target_f
    assert plain is not None, "precondition: CA wrote the day's comfort floor"
    return house, float(plain)


def _setpoints(house, entity_id: str, since: int) -> list[float]:
    """CA's setpoint writes to ``entity_id``, in internal F (rounded to 0.01) whatever the install's unit."""
    metric = house.units == "metric"
    return [
        round(c.data["temperature"] * 1.8 + 32.0 if metric else c.data["temperature"], 2)
        for c in _commands(house, entity_id, since)
        if c.origin.startswith("ca:") and c.service == "set_temperature"
    ]


def _raises(house, entity_id: str, since: int, plain: float) -> list[float]:
    """The offset values CA moved ``entity_id`` through (above the plain target, repeats collapsed)."""
    steps: list[float] = []
    for value in _setpoints(house, entity_id, since):
        if value > plain + 0.01 and (not steps or steps[-1] != value):
            steps.append(value)
    return steps


async def test_steering_follows_the_selected_source_and_starts_again_on_a_handover(make_house):
    house, plain = await _steer_house(make_house, heat_source="second")
    engine = house.coordinator.automation_engine
    assert _mode(house, _SPLIT) == "heat" and _mode(house, CLIMATE_ENTITY) == "off"
    mark = len(house.calls)
    await house.advance(seconds=75)  # one timer tick
    assert _raises(house, _SPLIT, mark, plain) == [round(plain + _step_f(house), 2)], "the split in use: steered"
    assert _setpoints(house, CLIMATE_ENTITY, mark) == [], "the boiler is off: nothing to steer"

    mark = len(house.calls)
    await _pick(house, "main")
    boiler = _setpoints(house, CLIMATE_ENTITY, mark)
    assert boiler and abs(boiler[0] - plain) < 0.01, f"the split's offset was carried onto the boiler: {boiler}"
    assert engine.steering.steering_thermostat() == CLIMATE_ENTITY
    await house.advance(seconds=75)
    steered = _setpoints(house, CLIMATE_ENTITY, mark)[-1]
    assert steered == round(plain + _step_f(house), 2), "the boiler is steered from its own first step"
    assert _mode(house, _SPLIT) == "off"
    assert _setpoints(house, _SPLIT, mark) == []


async def test_both_steers_both_running_sources(make_house):
    house, plain = await _steer_house(make_house, heat_source="both")
    assert _mode(house, _SPLIT) == "heat" and _mode(house, CLIMATE_ENTITY) == "heat"
    mark = len(house.calls)
    await house.advance(seconds=75)
    assert _raises(house, CLIMATE_ENTITY, mark, plain) == [round(plain + _step_f(house), 2)]
    assert _raises(house, _SPLIT, mark, plain) == [round(plain + _step_f(house), 2)]


async def test_a_source_whose_own_sensor_is_the_main_sensor_is_not_steered(make_house):
    house, plain = await _steer_house(make_house, heat_source="second", second_main_sensor_location="thermostat")
    mark = len(house.calls)
    await house.advance(minutes=15)
    split = _setpoints(house, _SPLIT, mark)
    assert all(abs(v - plain) < 0.01 for v in split), "the split's setting says: its own sensor"


async def test_the_splits_own_remote_setting_alone_starts_the_loop(make_house):
    house, plain = await _steer_house(make_house, heat_source="second", main_sensor_location="thermostat")
    mark = len(house.calls)
    await house.advance(seconds=75)
    want = [round(plain + _step_f(house), 2)]
    assert _raises(house, _SPLIT, mark, plain) == want, "the split's setting alone must run the loop"


# ------------------------------------------------------------ the whole-house fan / AC lock-out sees every source
async def _fan_house(make_house, *, press: bool = True, debounce_s: int = 30):
    house = await make_house(
        fan="whf",
        contacts=["window"],
        startup="settled",
        initial_indoor_f=72.0,
        outdoor_f=72.0,
        high_f=74.0,
        low_f=62.0,
        before_ca_setup=_add_split,
        ca_config={
            "second_climate_entity": _SPLIT,
            "fan_min_runtime_per_hour": 0,
            "sensor_debounce_seconds": debounce_s,
            "manual_grace_seconds": 1800,
        },
    )
    await house.open("window")
    await house.advance(minutes=2)
    if not press:
        return house
    await house.coordinator.async_request_refresh()
    await house.hass.async_block_till_done()
    await house.advance(seconds=3)
    await house.occupant_presses_fan(True)
    for _ in range(30):
        await house.advance(seconds=1)
    assert house.fan.is_on, "precondition: the occupant's fan runs"
    return house


async def _split_by_hand(house, mode: str) -> None:
    await house.hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": _SPLIT, "hvac_mode": mode},
        blocking=True,
        context=house._occupant_context(),
    )
    await house._drain()


async def test_cooling_switched_on_by_hand_on_the_split_not_in_use_stops_the_whole_house_fan(make_house):
    house = await _fan_house(make_house)
    assert house.coordinator.automation_engine.climate_entity == CLIMATE_ENTITY  # Main leads; the split is not in use
    mark = len(house.calls)
    await _split_by_hand(house, "cool")
    for _ in range(3):  # at once: the split's own change runs the lock-out (no wait for the 15 s tick)
        await house.advance(seconds=1)
    fan_offs = [
        c for c in house.calls[mark:] if c.origin.startswith("ca:") and c.domain == "fan" and c.service == "turn_off"
    ]
    assert fan_offs, "the AC on the split and the whole-house fan ran together"
    assert not house.fan.is_on
    assert _mode(house, _SPLIT) == "cool", "the occupant's newer action (cooling) wins, as with one thermostat"


async def test_a_fan_pressed_beside_the_split_cooling_by_hand_turns_the_split_off_too(make_house):
    house = await _fan_house(make_house, press=False, debounce_s=3600)  # a window open, no door/window pause yet
    await _split_by_hand(house, "cool")  # in its manual-change grace from here on
    await house.advance(seconds=40)
    await house.coordinator.async_request_refresh()
    await house.hass.async_block_till_done()
    await house.advance(seconds=3)
    await house.occupant_presses_fan(True)  # the newer action: the fan wins, all heating/cooling goes off
    for _ in range(30):
        await house.advance(seconds=1)
    assert house.fan.is_on, "the occupant's newer fan press must win"
    assert _mode(house, _SPLIT) == "off", "the split's grace must not keep the AC running beside the fan"


# ------------------------------------------------------------------ Issue #1983: the backup takeover (strict wait)


def _sim_thermostat(house, title: str | None = None):
    """The simulated thermostat entity object of the boiler (default) or of the sim entry titled ``title``."""
    entry_id = house.sim_entry.entry_id
    if title is not None:
        entry_id = next(e.entry_id for e in house.hass.config_entries.async_entries(SIM_DOMAIN) if e.title == title)
    return house.hass.data["ca_dev_thermostat_sim"][entry_id]["thermostat_entity"]


async def _boiler_available(house, available: bool) -> None:
    thermostat = _sim_thermostat(house)
    thermostat._attr_available = available
    thermostat.async_write_ha_state()
    await house._drain()


async def test_a_command_to_the_offline_boiler_during_the_wait_does_not_raise_and_skips_the_split(make_house):
    """Issue #1983: the boiler (in use) drops off the network; the split stays off for the whole 2-minute wait."""
    house = await _house(make_house)
    engine = house.coordinator.automation_engine
    assert _mode(house, CLIMATE_ENTITY) == "heat" and _mode(house, _SPLIT) == "off"
    mark = len(house.calls)
    await _boiler_available(house, False)
    assert _mode(house, CLIMATE_ENTITY) == "unavailable"
    await house.advance(seconds=30)
    # a cycle's command meanwhile: real Home Assistant skips the unavailable boiler, nothing raises
    await engine._set_temperature(70.0, reason="cycle", mode="heat")
    await house._drain()
    await house.advance(seconds=60)
    assert engine.climate_entity == CLIMATE_ENTITY
    assert _commands(house, _SPLIT, mark) == []
    assert _mode(house, _SPLIT) == "off"
    assert any(c.service == "set_temperature" for c in _commands(house, CLIMATE_ENTITY, mark))
    assert not [n for n in house.notifications if "until it is back" in n.data.get("message", "")]  # no takeover


async def test_the_real_timer_hands_heating_to_the_split_after_the_delay_and_back(make_house):
    from custom_components.climate_advisor.feature_states import _outage as describe_outage

    house = await _house(make_house, backup_takeover_delay_seconds=300)
    engine = house.coordinator.automation_engine
    mark = len(house.calls)
    await _boiler_available(house, False)
    await house.advance(minutes=4)
    assert _mode(house, _SPLIT) == "off" and _commands(house, _SPLIT, mark) == []  # 4 of 5 minutes
    await house.advance(minutes=2)
    assert engine.climate_entity == _SPLIT
    assert _mode(house, _SPLIT) == "heat"
    assert all(c.origin.startswith("ca:") for c in _commands(house, _SPLIT, mark))
    assert len([n for n in house.notifications if "until it is back" in n.data.get("message", "")]) == 1
    # The boiler is back: it takes heating back and the split is turned off once.
    mark = len(house.calls)
    await _boiler_available(house, True)
    # Issue #1983: not at once. It has to respond for the whole wait (10 minutes by default); the split keeps heating.
    await house.advance(minutes=8)
    assert engine.climate_entity == _SPLIT and _mode(house, _SPLIT) == "heat"
    assert _mode(house, CLIMATE_ENTITY) == "off"  # it came back heating: turned off, one heat source at a time
    assert not [n for n in house.notifications if "has its job back" in n.data.get("message", "")]
    outage = describe_outage(house.coordinator, house.ca_entry.data)  # what the assistant's describe_zone answers
    assert (outage["responding_again"], outage["backup"], outage["state"]) == (
        CLIMATE_ENTITY,
        _SPLIT,
        "switching_back",
    )
    assert outage["switches_back_at"]
    await house.advance(minutes=3)
    assert len([n for n in house.notifications if "has its job back" in n.data.get("message", "")]) == 1
    assert engine.climate_entity == CLIMATE_ENTITY
    assert _mode(house, CLIMATE_ENTITY) == "heat"
    offs = [c for c in _commands(house, _SPLIT, mark) if c.data.get("hvac_mode") == "off"]
    assert len(offs) == 1 and _mode(house, _SPLIT) == "off"


async def test_a_restart_with_the_boiler_offline_waits_the_whole_delay(make_house):
    house = await _house(make_house)
    mark = len(house.calls)

    async def _boiler_drops(h) -> None:
        await _boiler_available(h, False)

    await house.restart(settle=False, while_down=_boiler_drops)
    coordinator = house.coordinator
    hold = coordinator.automation_engine.source_router.hold(_SPLIT, "takeover")
    assert hold is not None and hold.stands_in_for == CLIMATE_ENTITY
    await house.advance(seconds=100)
    assert _mode(house, _SPLIT) == "off" and _commands(house, _SPLIT, mark) == []
    await house.advance(seconds=30)
    assert coordinator.automation_engine.source_router.holds() == ()  # the wait is over: the split may run
    await house.advance(seconds=300)  # the startup window ends and the day's plan is applied: on the split
    assert _mode(house, _SPLIT) == "heat"
    assert coordinator.automation_engine.climate_entity == _SPLIT


async def test_the_delay_setting_is_saved_in_seconds_and_applies_without_a_reload(make_house):
    house = await _house(make_house)
    coordinator = house.coordinator
    house.hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "backup_takeover_delay_seconds": 600}
    )
    await house._drain()
    assert house.coordinator is coordinator  # live: no reload
    assert coordinator.sources.backup_delay_s() == 600.0


async def test_a_restart_during_the_switch_back_wait_gives_the_boiler_its_job_back(make_house):
    """Issue #1983: the wait is not saved; after a restart the selected thermostat heats, and only that one."""
    house = await _house(make_house)
    await _boiler_available(house, False)
    await house.advance(minutes=3)
    await _boiler_available(house, True)
    await house.advance(minutes=1)
    assert house.coordinator.sources.switch_back.waiting and _mode(house, _SPLIT) == "heat"
    await house.restart(settle=False)
    assert not house.coordinator.sources.switch_back.waiting
    await house.advance(minutes=7)  # the startup window ends
    assert house.coordinator.automation_engine.climate_entity == CLIMATE_ENTITY
    assert _mode(house, CLIMATE_ENTITY) == "heat" and _mode(house, _SPLIT) == "off"


async def test_the_switch_back_wait_applies_live_and_zero_hands_over_at_once(make_house):
    """Issue #1983: "Wait before switching back" set to 0, saved like any setting."""
    house = await _house(make_house)
    coordinator = house.coordinator
    house.hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "switch_back_delay_seconds": 0}
    )
    await house._drain()
    assert house.coordinator is coordinator  # live: no reload
    await _boiler_available(house, False)
    await house.advance(minutes=3)
    assert _mode(house, _SPLIT) == "heat"
    await _boiler_available(house, True)
    await house.advance(seconds=30)
    assert coordinator.automation_engine.climate_entity == CLIMATE_ENTITY
    assert _mode(house, CLIMATE_ENTITY) == "heat" and _mode(house, _SPLIT) == "off"
    assert len([n for n in house.notifications if "has its job back" in n.data.get("message", "")]) == 1


# ------------------------------------------------------------- Issue #1983 (policies): the Backup takeover choice


async def test_never_keeps_the_split_off_after_the_wait_and_right_away_hands_over_at_once(make_house):
    """Issue #1983: with Backup takeover = Never, just notify the split stays off after the wait (the room is far
    above the vacation temperature); Status and the assistant say so. Switching to Right away, saved like any
    setting and applied without a reload, lets the split take over at once."""
    from homeassistant.setup import async_setup_component

    from tests_ha.test_assistant_helper_1864 import DESCRIBE, _call, _ours

    house = await _house(make_house, backup_takeover="never")
    assert await async_setup_component(house.hass, "homeassistant", {})
    assert await async_setup_component(house.hass, "llm", {})
    coordinator = house.coordinator
    engine = coordinator.automation_engine
    mark = len(house.calls)
    await _boiler_available(house, False)
    await house.advance(minutes=3)
    assert engine.source_router.hold(_SPLIT, "takeover") is not None
    assert _mode(house, _SPLIT) == "off" and _commands(house, _SPLIT, mark) == []
    held = [n for n in house.notifications if "stays off unless" in n.data.get("message", "")]
    assert len(held) == 1
    assert coordinator.status.automation_status().code in ("heat_source_held", "heat_source_held_blind")
    tools, _ = await _ours(house.hass, "homeassistant")
    (zone,) = (await _call(house.hass, tools[DESCRIBE], zone=house.ca_entry.title)).data["zones"]
    assert zone["heat_source"]["backup_takeover"] == "Never, just notify"
    assert zone["heat_source"]["outage"]["state"] == "held"
    assert zone["heat_source"]["outage"]["not_responding"] == CLIMATE_ENTITY

    house.hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "backup_takeover": "immediate"}
    )
    await house._drain()
    await house.advance(seconds=30)
    assert house.coordinator is coordinator  # live: no reload
    assert engine.climate_entity == _SPLIT and _mode(house, _SPLIT) == "heat"
    assert len([n for n in house.notifications if "until it is back" in n.data.get("message", "")]) == 1
