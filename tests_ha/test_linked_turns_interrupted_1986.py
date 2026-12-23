"""Issue #1986: whatever interrupts a separate heater test, the waiting zone goes back to its own target.

Occupant view: while one linked zone's heater is tested on its own and the other waits 3 °F lower, somebody opens a
window, changes a thermostat, comes home, goes on vacation with a thermostat set to completely off, or Home Assistant
restarts. The test ends or that zone drops out, and nobody is left 3 °F low, by the thermostat's own setting.
"""

from __future__ import annotations

import pytest
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from tests_ha.test_linked_zones_1986 import _link
from tests_ha.test_zone_param_1418 import _add_zone

_HOME, _VACATION = "input_boolean.house", "input_boolean.vacation"
_WINDOW = {"main": "window", "room": "door"}
_HELD_BACK_F = 3.0


def _thermostat_f(entry) -> float | None:
    """The heating temperature the thermostat itself is set to (None while it is off)."""
    hass = entry.runtime_data.hass
    state = hass.states.get(entry.data["climate_entity"])
    if state.state != "heat":
        return None
    return TemperatureConverter.convert(state.attributes["temperature"], hass.config.units.temperature_unit, "°F")


def _near(value: float):
    return pytest.approx(value, abs=0.6)  # a Celsius thermostat moves in half degrees


def _held(entry) -> bool:
    hold = entry.runtime_data.automation_engine._linked_hold
    return hold is not None and hold.any


class _Test:
    """Two linked zones with a heater test running: ``tested`` runs alone, ``waits`` is held back."""

    def __init__(self, house, room, sim) -> None:
        self.house, self.main, self.room, self.sim = house, house.ca_entry, room, sim

    @property
    def group(self):
        return self.main.runtime_data.linked_group.group

    async def until(self, condition, minutes: int) -> None:
        for _ in range(minutes):
            if condition():
                return
            await self.house.advance(minutes=1)
        assert condition(), f"not within {minutes} minutes"

    async def begin(self, tested: str) -> None:
        """Wait for a test of the ``tested`` zone and check that the other one really waits."""
        self.tested, self.waits = (self.main, self.room) if tested == "main" else (self.room, self.main)
        await self.until(lambda: self.group.turn is None, 70)
        self.group.last_turn = {self.waits.entry_id: dt_util.now()}
        self.own = 66.4
        await self.until(lambda: self.group.turn is not None, 80)
        assert self.group.turn.zone == self.tested.entry_id
        await self.house.advance(minutes=6)
        assert _thermostat_f(self.waits) == _near(self.own - _HELD_BACK_F)
        assert _thermostat_f(self.tested) == _near(self.own)

    async def sets_thermostat(self, entry, setpoint_f: float) -> None:
        """Somebody changes that zone's thermostat in its app."""
        hass = self.house.hass
        value = TemperatureConverter.convert(setpoint_f, "°F", hass.config.units.temperature_unit)
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": entry.data["climate_entity"], "temperature": value},
            blocking=True,
            context=self.house._occupant_context(),
        )
        await self.house._drain()


@pytest.fixture
async def running(make_house):
    """Build the home; ``away``: the tests run because nobody is home, else because the switch allows them at home."""
    made: list[_Test] = []

    async def _make(tested: str, *, units: str = "us", away: bool = False, **main_config) -> _Test:
        config = {
            "comfort_heat": 68.0 if away else 66.4,
            "comfort_cool": 78.0,
            "setback_heat": 66.4 if away else 60.0,
            "vacation_heat": 66.4 if away else 58.0,
            "safety_heat": 45.0,  # else the Vacation temperature is the lowest safe one, and nobody waits below it
            "sensor_debounce_seconds": 60,
            "home_toggle_entity": _HOME,
            "vacation_toggle_entity": _VACATION,
        }
        house = await make_house(
            units=units,
            profile="scripted",
            initial_indoor_f=66.0,
            outdoor_f=30.0,  # a cold day: both thermostats stay on heat, so what they are set to can be read
            high_f=36.0,
            low_f=24.0,
            contacts=list(_WINDOW.values()),
            extra_states={_HOME: "on", _VACATION: "off"},
            ca_config=config,
        )
        hass, main = house.hass, house.ca_entry
        sim, room = await _add_zone(hass, house, "Bedroom", config["comfort_heat"], 78.0)
        case = _Test(house, room, sim)
        made.append(case)
        for name, entry in (("main", main), ("room", room)):
            extra = main_config.get(name, {})
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "door_window_sensors": [f"binary_sensor.house_{_WINDOW[name]}"], **extra}
            )
        assert await hass.config_entries.async_reload(main.entry_id)
        await _link(hass, room, linked_main_zone=main.entry_id, linked_turns_when_home=not away)
        if away:
            await house.advance(minutes=12)
            assert case.group.turn is None, "someone is home and the switch is off"
            hass.states.async_set(_HOME, "off")
            await case.house.advance(minutes=20)  # the Away temperatures apply 15 minutes after leaving
            assert main.runtime_data._occupancy_mode == "away"
        await case.begin(tested)
        return case

    yield _make
    for case in made:
        for entry in (case.room, case.sim):
            await case.house.hass.config_entries.async_remove(entry.entry_id)
        await case.house.hass.async_block_till_done()


@pytest.mark.parametrize("where", ["tested", "waits"])
@pytest.mark.parametrize("tested", ["main", "room"])
async def test_a_window_opens(running, tested, where) -> None:
    case = await running(tested)
    entry = getattr(case, where)
    window = _WINDOW["main" if entry is case.main else "room"]
    await case.house.open(window)
    await case.house.advance(minutes=8)
    assert _thermostat_f(entry) is None, "the open window turns that zone's heating off"
    assert not _held(entry)
    if where == "tested":
        assert case.group.turn is None
        assert _thermostat_f(case.waits) == _near(case.own)
    else:
        assert _thermostat_f(case.tested) == _near(case.own)
    await case.house.close_contact(window)
    await case.until(lambda: case.group.turn is None, 70)
    await case.house.advance(minutes=8)
    assert case.group.turn is not None or not _held(entry)
    await case.until(lambda: _thermostat_f(entry) == _near(case.own), 75)


@pytest.mark.parametrize("where", ["tested", "waits"])
@pytest.mark.parametrize("tested", ["main", "room"])
async def test_somebody_changes_a_thermostat(running, tested, where) -> None:
    case = await running(tested)
    entry = getattr(case, where)
    await case.sets_thermostat(entry, 71.0)
    await case.house.advance(minutes=15)
    assert entry.runtime_data.automation_engine._manual_override_active
    assert _thermostat_f(entry) == _near(71.0), "their temperature stays"
    assert not _held(entry)
    if where == "tested":
        assert case.group.turn is None
        assert _thermostat_f(case.waits) == _near(case.own)
    else:
        assert _thermostat_f(case.tested) == _near(case.own)


@pytest.mark.parametrize("units", ["us", "metric"])
@pytest.mark.parametrize("tested", ["main", "room"])
async def test_somebody_comes_home_with_the_switch_off(running, tested, units) -> None:
    case = await running(tested, units=units, away=True)
    case.house.hass.states.async_set(_HOME, "on")
    await case.house.advance(minutes=5)
    assert case.main.runtime_data._occupancy_mode == "home"
    assert case.group.turn is None
    for entry in (case.tested, case.waits):
        assert not _held(entry)
        assert _thermostat_f(entry) == _near(68.0)
    await case.house.advance(minutes=90)
    assert case.group.turn is None, "no test while home"


@pytest.mark.parametrize("off", ["tested", "waits"])
@pytest.mark.parametrize("tested", ["main", "room"])
async def test_a_thermostat_goes_completely_off_for_vacation(running, tested, off) -> None:
    off_zone = tested if off == "tested" else ("room" if tested == "main" else "main")
    case = await running(tested, away=True, **{off_zone: {"away_strategy_main": "full_off_vacation"}})
    entry, other = (case.tested, case.waits) if off == "tested" else (case.waits, case.tested)
    case.house.hass.states.async_set(_VACATION, "on")
    await case.until(lambda: entry.runtime_data._occupancy_mode == "vacation", 5)
    await case.house.advance(minutes=8)
    assert case.house.hass.states.get(entry.data["climate_entity"]).state == "off"
    assert not _held(entry)
    assert _thermostat_f(other) == _near(case.own)
    assert not _held(other)
    if off == "tested":
        assert case.group.turn is None
    for _ in range(6):  # and it stays that way: no new test starts it or holds the other one back
        await case.house.advance(minutes=20)
        assert case.house.hass.states.get(entry.data["climate_entity"]).state == "off"
        assert _thermostat_f(other) == _near(case.own)


@pytest.mark.parametrize("first", ["main", "room"])
@pytest.mark.parametrize("tested", ["main", "room"])
async def test_home_assistant_restarts(running, tested, first) -> None:
    """Both zones stop and start again, in either order; the thermostats keep what they were set to meanwhile."""
    case = await running(tested)
    entries = [case.main, case.room] if first == "main" else [case.room, case.main]
    config_entries = case.house.hass.config_entries
    for entry in reversed(entries):
        assert await config_entries.async_unload(entry.entry_id)
    assert _thermostat_state_low(case)
    await case.house.advance(minutes=3)
    for entry in entries:
        assert await config_entries.async_setup(entry.entry_id)
        await case.house._drain()
    low = 0
    for _ in range(100):
        await case.house.advance(minutes=1)
        low = low + 1 if _thermostat_f(case.waits) == _near(case.own - _HELD_BACK_F) else 0
        if low > 12:  # a new test may begin; without one nobody waits
            assert case.group.turn is not None and _held(case.waits)
        assert low <= 75
    await case.until(lambda: case.group.turn is None and _thermostat_f(case.waits) == _near(case.own), 70)


@pytest.mark.parametrize("tested", ["main", "room"])
async def test_only_the_main_zone_reloads(running, tested) -> None:
    """A settings change on the main zone forgets the running test."""
    case = await running(tested)
    hass = case.house.hass
    hass.config_entries.async_update_entry(case.room, data={**case.room.data, "linked_turns_when_home": False})
    case.room.runtime_data.config["linked_turns_when_home"] = False
    assert await hass.config_entries.async_reload(case.main.entry_id)
    await case.house.advance(minutes=12)
    for entry in (case.main, case.room):
        assert not _held(entry)
        assert _thermostat_f(entry) == _near(case.own)


def _thermostat_state_low(case) -> bool:
    hass = case.house.hass
    state = hass.states.get(case.waits.data["climate_entity"])
    sent = TemperatureConverter.convert(state.attributes["temperature"], hass.config.units.temperature_unit, "°F")
    return sent == _near(case.own - _HELD_BACK_F)
