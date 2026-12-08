"""Real-HA tests for Issue #1353 step 4: rooms that steer the thermostat, the bedroom-sensor room and the signals.

Occupant story (brodybuster, #1345 / #1353): a two-storey house with one thermostat in the warm hallway. Downstairs is
cold in winter, upstairs hot in summer. In Configure -> Rooms the downstairs rooms are set to drive heating and the
upstairs rooms to drive cooling. Climate Advisor averages each group, steers the thermostat on the group that matches
what the main sensor armed (2 F steps, +4 F cap, the step-1 loop), and publishes demand, priority, the normal comfort
target and "steering active" for the person's own damper automation. Checked against real Home Assistant, the real
coordinator, its timers, the sensor and binary-sensor platforms and the options flow:

* the heating group steers by day to the cap; the zone's signals say so; Status names the rooms;
* spring/fall (upstairs hot, downstairs cold): the direction the main sensor armed wins;
* each "when": a schedule, the occupancy sensor, the sleep window (and a bedroom sensor keeps the night);
* stand-downs: away, the fire hold, observe-only;
* the migration: a saved sleep sensor becomes one Rooms entry with today's behaviour, the old key stays, and the
  Rooms form writes it again;
* restart and unavailable inputs give defined values; two zones stay apart; with two heat sources the one in use is
  steered.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests_ha.house.builder import CLIMATE_ENTITY, SIM_DOMAIN

pytestmark = pytest.mark.house

CA_DOMAIN = "climate_advisor"
DOWN_A = "sensor.living_temperature"
DOWN_B = "sensor.kitchen_temperature"
UP = "sensor.upstairs_temperature"
BEDROOM = "sensor.bedroom_temperature"
OCC = "binary_sensor.living_occupancy"
_TEMP = {"unit_of_measurement": "°F", "device_class": "temperature"}
_WINTER = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)  # a winter afternoon, outside the 20:30-06:30 sleep window


def _room(room_id: str, name: str, sensor: str, **steer: Any) -> dict[str, Any]:
    return {"id": room_id * 32, "name": name, "sensor": sensor, **steer}


DOWNSTAIRS = [
    _room("a", "Living", DOWN_A, drives="heat"),
    _room("b", "Kitchen", DOWN_B, drives="heat"),
]
UPSTAIRS = [_room("c", "Upstairs", UP, drives="cool")]

_CA = {
    "sleep_time": "20:30",
    "wake_time": "06:30",
    "manual_grace_seconds": 3600,
    "override_confirm_seconds": 60,
    "fan_min_runtime_per_hour": 0,
}


def _set(house, entity_id: str, value: str, attrs: dict[str, Any] | None = None) -> None:
    house.hass.states.async_set(entity_id, value, _TEMP if attrs is None else attrs)


def _seed(values: dict[str, str]):
    async def _before(house) -> None:
        for entity_id, value in values.items():
            attrs = {"device_class": "occupancy"} if entity_id.startswith("binary_sensor.") else _TEMP
            house.hass.states.async_set(entity_id, value, attrs)

    return _before


async def _winter_house(
    make_house,
    rooms: list[dict[str, Any]],
    *,
    seed: dict[str, str] | None = None,
    start: datetime = _WINTER,
    **ca: Any,
):
    """The thermostat's own sensor reads 72 F (satisfied at the day's floor); downstairs reads 63 and 65 F."""
    values = {DOWN_A: "63.0", DOWN_B: "65.0", UP: "74.0", **(seed or {})}
    house = await make_house(
        fan="hvac_fan",
        contacts=[],
        startup="settled",
        profile="scripted",
        start=start,
        initial_indoor_f=72.0,
        outdoor_f=30.0,
        high_f=38.0,
        low_f=22.0,
        initial_hvac_mode="heat",
        before_ca_setup=_seed(values),
        ca_config={**_CA, "rooms": rooms, **ca},
    )
    engine = house.coordinator.automation_engine
    plain = engine._remote_target_f
    assert plain is not None, "precondition: CA wrote the day's comfort floor"
    return house, engine, float(plain)


def _ca_setpoints(house, since: int, entity: str | None = None) -> list[float]:
    return [
        c.data["temperature"]
        for c in house.calls[since:]
        if c.origin.startswith("ca:")
        and c.domain == "climate"
        and c.service == "set_temperature"
        and (entity is None or c.data.get("entity_id") in (entity, [entity]))
    ]


def _raises(house, since: int, plain: float, entity: str | None = None) -> list[float]:
    steps: list[float] = []
    for w in _ca_setpoints(house, since, entity):
        if w > plain and (not steps or steps[-1] != w):
            steps.append(w)
    return steps


def _entity_id(house, platform: str, key: str) -> str | None:
    return er.async_get(house.hass).async_get_entity_id(platform, CA_DOMAIN, f"{house.ca_entry.entry_id}_{key}")


def _state(house, platform: str, key: str):
    entity_id = _entity_id(house, platform, key)
    assert entity_id is not None, f"{platform}.{key} was not created"
    state = house.hass.states.get(entity_id)
    assert state is not None
    return state


def _signals(house) -> dict[str, Any]:
    return {
        "heat_demand": _state(house, "binary_sensor", "steering_heat_demand").state,
        "cool_demand": _state(house, "binary_sensor", "steering_cool_demand").state,
        "active": _state(house, "binary_sensor", "steering_active").state,
        "priority": _state(house, "sensor", "steering_priority").state,
        "target": _state(house, "sensor", "steering_comfort_target").state,
    }


# --------------------------------------------------------------------------------------------- the heating group
async def test_the_heating_group_steers_by_day_to_the_cap_and_the_signals_follow(make_house) -> None:
    house, engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    first = len(house.calls)
    await house.advance(seconds=75)
    assert _raises(house, first, plain) == [plain + 2.0], "the cold downstairs average (64 F) must steer the heating"
    await house.advance(minutes=10)
    assert _raises(house, first, plain) == [plain + 2.0, plain + 4.0]
    await house.advance(minutes=30)
    assert _raises(house, first, plain) == [plain + 2.0, plain + 4.0], "stepped past the +4 F cap"
    status = engine.remote_offset_state()
    assert status is not None and status.context == "rooms", "Status must name the rooms"
    view = engine.room_steering_view()
    assert view.heating.used_ids == ("a" * 32, "b" * 32) and view.heating.average_f == pytest.approx(64.0)
    signals = _signals(house)
    assert signals["active"] == "on" and signals["priority"] == "heating" and signals["heat_demand"] == "on"
    assert signals["cool_demand"] == "off"
    assert float(signals["target"]) == pytest.approx(plain), "the normal comfort target is not the raised setpoint"
    active = _state(house, "binary_sensor", "steering_active")
    assert active.attributes["offset"] == pytest.approx(4.0)
    heat = _state(house, "binary_sensor", "steering_heat_demand")
    assert heat.attributes["temperature"] == pytest.approx(64.0)
    assert heat.attributes["reading_rooms"] == ["a" * 32, "b" * 32]


async def test_a_group_inside_the_band_holds_the_plain_target(make_house) -> None:
    house, _engine, plain = await _winter_house(make_house, DOWNSTAIRS, seed={DOWN_A: "71.0", DOWN_B: "71.5"})
    first = len(house.calls)
    await house.advance(minutes=20)
    assert not _raises(house, first, plain), "a warm group must not raise the thermostat"
    signals = _signals(house)
    assert signals["active"] == "on" and signals["priority"] == "heating" and signals["heat_demand"] == "off"


# ------------------------------------------------------------------------------------------------- spring / fall
async def test_spring_upstairs_hot_downstairs_cold_the_armed_direction_wins(make_house) -> None:
    house, engine, plain = await _winter_house(make_house, [*DOWNSTAIRS, *UPSTAIRS], seed={UP: "80.0"})
    first = len(house.calls)
    await house.advance(minutes=12)
    assert _raises(house, first, plain) == [plain + 2.0, plain + 4.0], "the main sensor armed heat: heating steers"
    signals = _signals(house)
    assert signals["priority"] == "heating"
    assert signals["cool_demand"] == "on", "the hot upstairs still shows its demand for the damper automation"
    assert engine.room_steering_view().cooling.average_f == pytest.approx(80.0)


# ---------------------------------------------------------------------------------------------- the "when" options
async def test_a_schedule_outside_its_hours_does_not_steer_inside_it_does(make_house) -> None:
    rooms = [_room("a", "Living", DOWN_A, drives="heat", when="schedule", schedule_start="16:00", schedule_end="22:00")]
    house, _engine, plain = await _winter_house(make_house, rooms)
    first = len(house.calls)
    await house.advance(minutes=20)
    assert not _raises(house, first, plain), "14:00 is outside 16:00-22:00"
    assert _signals(house)["active"] == "off"
    await house.advance(minutes=100)  # 16:00
    _set(house, DOWN_A, "63.1")  # a live sensor keeps reporting; a two-hour-old reading would be stale
    first = len(house.calls)
    await house.advance(minutes=15)
    assert _raises(house, first, plain), "inside the schedule the room steers"
    assert _signals(house)["active"] == "on"


async def test_while_in_use_follows_the_occupancy_sensor(make_house) -> None:
    rooms = [_room("a", "Living", DOWN_A, drives="heat", when="occupancy", occupancy_entity=OCC)]
    house, engine, plain = await _winter_house(make_house, rooms, seed={OCC: "off"})
    first = len(house.calls)
    await house.advance(minutes=15)
    assert not _raises(house, first, plain), "nobody in the room: no steering"
    house.hass.states.async_set(OCC, "on", {"device_class": "occupancy"})
    await house.advance(minutes=12)
    assert _raises(house, first, plain), "the room is in use: it steers"
    house.hass.states.async_set(OCC, "unavailable", {})
    await house.advance(seconds=75)
    assert engine.room_steering_view().heating.active_ids == (), "an unavailable occupancy sensor does not steer"


async def test_during_sleep_steers_only_in_the_sleep_window(make_house) -> None:
    rooms = [_room("a", "Living", DOWN_A, drives="heat", when="sleep")]
    house, engine, plain = await _winter_house(make_house, rooms)
    first = len(house.calls)
    await house.advance(minutes=15)
    assert not _raises(house, first, plain), "14:00 is outside the sleep window"
    assert engine.room_steering_view().heating.active_ids == ()


async def test_a_bedroom_sensor_keeps_the_night_and_the_rooms_wait(make_house) -> None:
    """With a bedroom sensor that reads, the sleep window is the bedroom's, exactly as before (step-1 handover)."""
    house, engine, _plain = await _winter_house(
        make_house,
        DOWNSTAIRS,
        seed={BEDROOM: "66.0"},
        sleep_indoor_temp_entity=BEDROOM,
        start=datetime(2026, 1, 15, 22, 0, tzinfo=UTC),
    )
    await house.advance(minutes=5)
    status = engine.remote_offset_state()
    assert status is not None and status.context == "sleep", "the bedroom sensor must keep the sleep window"
    assert _signals(house)["active"] == "off"


# -------------------------------------------------------------------------------------------------- stand-downs
async def test_away_and_the_fire_hold_stand_the_rooms_down(make_house) -> None:
    house, engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    await house.advance(minutes=12)
    assert house.thermostat.setpoint_f == plain + 4.0, "precondition: steering at the cap"
    engine.fireplace_hold_active = lambda: True  # the fire hold is a gate reason like any other (#1545)
    gate, reason = engine._remote_offset_gate_and_reason()
    assert reason == "fireplace"
    view = engine.room_steering_view()
    assert not view.active and view.priority == "none" and view.gate_reason == "fireplace"
    del engine.fireplace_hold_active
    engine.set_occupancy_mode("away")
    gate, reason = engine._remote_offset_gate_and_reason()
    assert reason == "away"
    assert not engine.room_steering_view().active


async def test_observe_only_publishes_but_never_steers(make_house) -> None:
    house, engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    engine.dry_run = True
    first = len(house.calls)
    await house.advance(minutes=12)
    assert not _raises(house, first, plain), "observe-only never writes"
    signals = _signals(house)
    assert signals["active"] == "off" and signals["priority"] == "none" and signals["heat_demand"] == "on"
    assert _state(house, "binary_sensor", "steering_active").attributes["automation_enabled"] in (True, False)


# ----------------------------------------------------------------------------------- restart and unavailable inputs
async def test_restart_and_unavailable_inputs_give_defined_values(make_house) -> None:
    house, engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    await house.advance(minutes=12)
    await house.restart(settle=False)
    signals = _signals(house)
    assert signals["active"] == "off" and signals["priority"] == "none", "after a restart: not steering yet"
    assert signals["heat_demand"] == "on", "demand is decided fresh from the readings"
    for entity_id in (DOWN_A, DOWN_B):
        house.hass.states.async_set(entity_id, "unavailable", {})
    await house.advance(minutes=10)
    signals = _signals(house)
    assert signals == {**signals, "heat_demand": "off", "active": "off", "priority": "none"}
    for platform, key in (("binary_sensor", "steering_heat_demand"), ("sensor", "steering_priority")):
        assert _state(house, platform, key).state != "unavailable", "inputs gone: off / none, not unavailable"
    assert house.thermostat.setpoint_f == house.coordinator.automation_engine._remote_target_f


async def test_a_zone_without_steering_rooms_has_no_steering_entities(make_house) -> None:
    house, _engine, _plain = await _winter_house(make_house, [_room("a", "Living", DOWN_A)])
    for platform, key in (
        ("binary_sensor", "steering_heat_demand"),
        ("binary_sensor", "steering_active"),
        ("sensor", "steering_priority"),
        ("sensor", "steering_comfort_target"),
    ):
        assert _entity_id(house, platform, key) is None


async def test_turning_steering_off_removes_the_entities_on_reload(make_house) -> None:
    house, _engine, _plain = await _winter_house(make_house, DOWNSTAIRS)
    assert _entity_id(house, "sensor", "steering_priority") is not None
    house.hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "rooms": [_room("a", "Living", DOWN_A)]}
    )
    assert await house.hass.config_entries.async_reload(house.ca_entry.entry_id)
    await house.hass.async_block_till_done()
    assert _entity_id(house, "sensor", "steering_priority") is None
    assert _entity_id(house, "binary_sensor", "steering_active") is None


# ---------------------------------------------------------------------------------------------------- migration
async def test_the_sleep_sensor_becomes_the_bedroom_room_and_keeps_the_old_key(make_house) -> None:
    house, engine, _plain = await _winter_house(
        make_house, [], seed={BEDROOM: "66.0"}, sleep_indoor_temp_entity=BEDROOM
    )
    data = house.ca_entry.data
    assert data["sleep_indoor_temp_entity"] == BEDROOM, "the old key stays for an older version"
    (room,) = data["rooms"]
    assert room["sensor"] == BEDROOM and room["drives"] == "both" and room["when"] == "sleep"
    assert len(room["id"]) == 32
    assert engine._steering_room_list() == [], "the bedroom room is the sleep sensor, not room steering"
    assert _entity_id(house, "sensor", "steering_priority") is None, "no steering entities for the bedroom alone"
    # A second setup changes nothing (the list already agrees with the key).
    assert await house.hass.config_entries.async_reload(house.ca_entry.entry_id)
    await house.hass.async_block_till_done()
    assert house.ca_entry.data["rooms"] == [room]


async def test_the_rooms_form_writes_the_old_key_with_the_bedroom_room(make_house) -> None:
    house, _engine, _plain = await _winter_house(
        make_house, [], seed={BEDROOM: "66.0"}, sleep_indoor_temp_entity=BEDROOM
    )
    (room,) = house.ca_entry.data["rooms"]
    options = house.hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "rooms"})
    result = await options.async_configure(result["flow_id"], {"room_manage": room["id"]})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "rooms_edit"
    result = await options.async_configure(
        result["flow_id"], {"room_name": room["name"], "room_sensor": BEDROOM, "room_drives": "none"}
    )
    assert result["step_id"] == "rooms"
    assert "sleep_indoor_temp_entity" not in house.ca_entry.data, "advice only: the bedroom sensor is cleared"
    assert "drives" not in house.ca_entry.data["rooms"][0]
    result = await options.async_configure(result["flow_id"], {"room_manage": room["id"]})
    result = await options.async_configure(
        result["flow_id"],
        {"room_name": room["name"], "room_sensor": BEDROOM, "room_drives": "both", "room_when": "sleep"},
    )
    assert house.ca_entry.data["sleep_indoor_temp_entity"] == BEDROOM, "the bedroom room writes the old key again"
    # A second bedroom room is refused.
    result = await options.async_configure(result["flow_id"], {"room_manage": "add_new"})
    result = await options.async_configure(
        result["flow_id"],
        {"room_name": "Den", "room_sensor": DOWN_A, "room_drives": "both", "room_when": "sleep"},
    )
    assert result["errors"] == {"room_when": "room_sleep_duplicate"}
    result = await options.async_configure(
        result["flow_id"], {"room_name": "Den", "room_sensor": DOWN_A, "room_drives": "heat", "room_when": "schedule"}
    )
    assert result["errors"] == {"room_schedule_start": "room_schedule_invalid"}
    result = await options.async_configure(
        result["flow_id"], {"room_name": "Den", "room_sensor": DOWN_A, "room_drives": "heat", "room_when": "occupancy"}
    )
    assert result["errors"] == {"room_occupancy": "room_occupancy_required"}
    result = await options.async_configure(
        result["flow_id"],
        {
            "room_name": "Den",
            "room_sensor": DOWN_A,
            "room_drives": "heat",
            "room_when": "schedule",
            "room_schedule_start": "16:00:00",
            "room_schedule_end": "06:00:00",
        },
    )
    assert result["step_id"] == "rooms"
    den = house.ca_entry.data["rooms"][-1]
    assert {k: den[k] for k in ("drives", "when", "schedule_start", "schedule_end")} == {
        "drives": "heat",
        "when": "schedule",
        "schedule_start": "16:00:00",
        "schedule_end": "06:00:00",
    }


async def test_a_sleep_sensor_changed_in_an_older_version_wins_at_setup(make_house) -> None:
    rooms = [_room("e", "Bedroom", BEDROOM, drives="both", when="sleep"), _room("a", "Living", DOWN_A)]
    house, _engine, _plain = await _winter_house(
        make_house, rooms, seed={BEDROOM: "66.0"}, sleep_indoor_temp_entity=DOWN_A
    )
    by_sensor = {r["sensor"]: r for r in house.ca_entry.data["rooms"]}
    assert "drives" not in by_sensor[BEDROOM], "the old bedroom room goes back to advice only"
    assert by_sensor[DOWN_A]["drives"] == "both" and by_sensor[DOWN_A]["when"] == "sleep"


# ------------------------------------------------------------------------------------------------- two zones
async def test_two_zones_only_the_zone_with_steering_rooms_is_steered(make_house) -> None:
    house, engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    hass = house.hass
    sim2 = MockConfigEntry(domain=SIM_DOMAIN, title="Upstairs Thermostat", data={**house.sim_entry.data, "name": "Up"})
    sim2.add_to_hass(hass)
    assert await hass.config_entries.async_setup(sim2.entry_id)
    await hass.async_block_till_done()
    upstairs = next(s.entity_id for s in hass.states.async_all("climate") if s.entity_id != CLIMATE_ENTITY)
    from homeassistant.components.climate import HVACMode

    sim = hass.data[SIM_DOMAIN][sim2.entry_id]["thermostat_entity"]
    sim._hvac_mode = HVACMode.HEAT
    sim.async_write_ha_state()
    zone2 = MockConfigEntry(
        domain=CA_DOMAIN,
        title="Upstairs",
        version=house.ca_entry.version,
        minor_version=house.ca_entry.minor_version,
        data={**house.ca_entry.data, "climate_entity": upstairs, "rooms": []},
        options=dict(house.ca_entry.options),
    )
    zone2.add_to_hass(hass)
    try:
        mark = len(house.calls)
        assert await hass.config_entries.async_setup(zone2.entry_id)
        await house.advance(minutes=12)
        engine2 = zone2.runtime_data.automation_engine
        assert engine2.remote_offset_state() is None
        up_plain = engine2._remote_target_f
        assert up_plain is not None
        assert not _raises(house, mark, float(up_plain), upstairs), "zone 2 inherited zone 1's rooms"
        assert house.thermostat.setpoint_f == plain + 4.0, "zone 1 still steers on its rooms"
    finally:
        await hass.config_entries.async_unload(zone2.entry_id)
        await hass.config_entries.async_unload(sim2.entry_id)
        await hass.async_block_till_done()


# ------------------------------------------------------------------------------------------- two heat sources
_SPLIT = "climate.split"


async def _split_and_rooms(house) -> None:
    entry = MockConfigEntry(domain=SIM_DOMAIN, title="Split", data={**house.sim_entry.data, "name": "Split"})
    entry.add_to_hass(house.hass)
    assert await house.hass.config_entries.async_setup(entry.entry_id)
    await house.hass.async_block_till_done()
    for entity_id, value in ((DOWN_A, "63.0"), (DOWN_B, "65.0")):
        house.hass.states.async_set(entity_id, value, _TEMP)


async def test_with_two_heat_sources_the_one_in_use_is_steered(make_house) -> None:
    house = await make_house(
        start=_WINTER,
        initial_indoor_f=72.0,
        outdoor_f=30.0,
        high_f=38.0,
        low_f=24.0,
        initial_hvac_mode="heat",
        startup="settled",
        before_ca_setup=_split_and_rooms,
        ca_config={**_CA, "second_climate_entity": _SPLIT, "heat_source": "second", "rooms": DOWNSTAIRS},
    )
    plain = float(house.coordinator.automation_engine._remote_target_f)
    mark = len(house.calls)
    await house.advance(seconds=75)
    assert _raises(house, mark, plain, _SPLIT) == [plain + 2.0], "the split in use must be steered on the rooms"
    assert not _raises(house, mark, plain, CLIMATE_ENTITY), "the boiler is off: nothing to steer"


# ------------------------------------------------------------------------------------- a remote main sensor (#1838)
MAIN = "sensor.house_room_average"


async def test_with_a_remote_main_sensor_the_colder_of_it_and_the_heating_group_steers(make_house) -> None:
    """The main sensor reads 69 F (just under the floor, so Climate Advisor heats); the heating group reads 64 F."""
    house, engine, plain = await _winter_house(
        make_house,
        DOWNSTAIRS,
        seed={MAIN: "69.0"},
        indoor_temp_source="sensor",
        indoor_temp_entity=MAIN,
        main_sensor_location="remote",
    )
    await house.advance(minutes=12)
    status = engine.remote_offset_state()
    assert status is not None and status.context == "rooms"
    assert status.remote_value_f == pytest.approx(64.0), "the colder of the group and the main sensor"
    _set(house, DOWN_A, "75.0")
    _set(house, DOWN_B, "75.0")
    _set(house, MAIN, "69.0")
    await house.advance(seconds=75)
    status = engine.remote_offset_state()
    assert status is not None and status.remote_value_f == pytest.approx(69.0), "now the main sensor is colder"


# ------------------------------------------------------------------------------------------------- defined values
async def test_the_entities_read_defined_values_before_the_first_snapshot_and_after_a_failed_one(
    make_house, caplog
) -> None:
    from custom_components.climate_advisor import room_steering_live as live

    house, engine, _plain = await _winter_house(make_house, DOWNSTAIRS)
    publisher = house.coordinator.__dict__["room_steering_publisher"]
    good = publisher.snapshot()
    assert good is not None
    entities = [
        e
        for platform in ("binary_sensor", "sensor")
        for e in house.hass.data["entity_components"][platform].entities
        if type(e).__name__.startswith("ClimateAdvisorSteering")
    ]
    assert len(entities) == 5
    publisher._snapshot = None
    shown = {type(e).__name__: (getattr(e, "native_value", None), e.extra_state_attributes) for e in entities}
    assert shown["ClimateAdvisorSteeringPrioritySensor"] == ("none", {"rooms": []})
    assert shown["ClimateAdvisorSteeringComfortTargetSensor"] == (None, {})
    for entity in entities:
        if hasattr(entity, "is_on") and not hasattr(entity, "native_value"):
            assert entity.is_on is False and entity.extra_state_attributes == {}
    publisher._snapshot = good
    # A failing read keeps the last values and warns once.
    original = engine.room_steering_view
    engine.room_steering_view = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    assert publisher.refresh() is good
    assert publisher.refresh() is good
    assert caplog.text.count("Room steering snapshot failed") == 1
    engine.room_steering_view = original
    # Removing a listener twice is harmless.
    remove = publisher.async_add_listener(lambda: None)
    remove()
    remove()
    # The normal comfort target with no loop target yet: the band edge of the thermostat's mode, none otherwise.
    assert live.comfort_target_f(None, "heat", {"heat": 70, "cool": 76}) == 70.0
    assert live.comfort_target_f(None, "cool", {"heat": 70, "cool": 76}) == 76.0
    assert live.comfort_target_f(None, "off", {"heat": 70, "cool": 76}) is None
    assert live.comfort_target_f(None, "heat", None) is None
    assert live.comfort_target_f(None, "heat", {"heat": True}) is None


async def test_a_publisher_without_a_thermostat_or_room_sensors_still_starts(make_house) -> None:
    from custom_components.climate_advisor import room_steering_live as live

    house, _engine, _plain = await _winter_house(make_house, DOWNSTAIRS)
    coordinator = house.coordinator
    config = coordinator.config
    try:
        coordinator.config = {**config, "climate_entity": "", "rooms": [{"id": "x", "name": "X", "drives": "heat"}]}
        publisher = live.RoomSteeringPublisher(house.hass, coordinator, lambda: None)
        stop = publisher.async_start()
        assert publisher.snapshot() is not None
        stop()
    finally:
        coordinator.config = config


async def test_the_bedroom_room_is_named_after_the_sensor_and_a_bad_list_never_stops_setup(
    hass, caplog, monkeypatch
) -> None:
    import custom_components.climate_advisor as ca_init
    from custom_components.climate_advisor import room_steering

    registry = er.async_get(hass)
    named = registry.async_get_or_create("sensor", "demo", "bed1", suggested_object_id="bed1", original_name="Primary")
    plain = registry.async_get_or_create("sensor", "demo", "bed2", suggested_object_id="bed2")
    assert ca_init._bedroom_room_name(hass, named.entity_id) == "Primary"
    assert ca_init._bedroom_room_name(hass, plain.entity_id) == "Bedroom"
    assert ca_init._bedroom_room_name(hass, None) == "Bedroom"

    entry = MockConfigEntry(domain=CA_DOMAIN, data={"sleep_indoor_temp_entity": BEDROOM, "rooms": "not a list"})
    entry.add_to_hass(hass)

    def _boom(*_args, **_kwargs):
        raise ValueError("bad rooms")

    monkeypatch.setattr(room_steering, "reconcile_sleep_room", _boom)
    ca_init._reconcile_bedroom_room(hass, entry)
    assert "Bedroom room check failed" in caplog.text
    assert entry.data["rooms"] == "not a list", "nothing written"
