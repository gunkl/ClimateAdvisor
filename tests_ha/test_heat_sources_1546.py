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

pytestmark = pytest.mark.house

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
    assert house.coordinator._source_router() is None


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
    assert house.coordinator.heat_source_setting() == "second"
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
    assert house.coordinator.heat_source_setting() == "second"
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
    assert house.coordinator.heat_source_setting() == "second"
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
