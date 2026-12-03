"""Real-HA test for Issue #1756: a heat-only valve that holds Climate Advisor's setpoint in ``auto`` is obeying.

Occupant story (a Netatmo-like thermostat): ``climate.set_hvac_mode(heat)`` is a 30 C boost, and a ``set_temperature``
is a manual setpoint that reads back as ``auto`` holding that setpoint. Climate Advisor's read-back wanted state ==
``heat``, raised a false "mode not applied" episode that never closed (hiding the Status "house isn't warming" alert)
and re-sent the boost every cycle. After the fix the read-back judges by the setpoint: ``auto`` holding the setpoint
Climate Advisor sent is applied, and once that was seen the explicit heat switch is skipped.

The dev thermostat sim models it with ``set_netatmo_like()`` (dev tools only, off by default). The controls (a valve
that does not hold the setpoint, a heat/cool ``auto``, the Sensi-like ``off``) are unit tests in
``tests/test_hvac_mode_alignment.py``: in a real house a setpoint the thermostat does not hold is itself read as the
occupant's override, which excludes the mode read-back.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.house

SIM_DOMAIN = "ca_dev_thermostat_sim"
_HOUSE = {
    "contacts": [],
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 1, 15, 2, 0, tzinfo=UTC),
    "initial_indoor_f": 64.0,
    "outdoor_f": 30.0,
    "high_f": 38.0,
    "low_f": 22.0,
}


def _sim(house):
    return house.hass.data[SIM_DOMAIN][house.sim_entry.entry_id]["thermostat_entity"]


async def _netatmo_house(make_house):
    async def _before(house) -> None:
        from homeassistant.components.climate import HVACMode

        sim = _sim(house)
        sim.set_netatmo_like(True)
        sim._hvac_mode = HVACMode.AUTO
        sim.async_write_ha_state()

    house = await make_house(
        fan=None,
        ca_config={"fan_min_runtime_per_hour": 0, "manual_grace_seconds": 1800, "override_confirm_seconds": 600},
        before_ca_setup=_before,
        **_HOUSE,
    )
    await house.advance(seconds=420)  # past the start-up window and CA's own start-up commands
    return house


def _events(house, kind: str) -> list[dict]:
    return [e for e in house.coordinator._event_log if e.get("type") == kind]


def _mode_switches_after(house, start: int) -> list:
    return [c for c in house.recorder.select("climate", "set_hvac_mode")[start:] if c.origin.startswith("ca")]


async def test_auto_holding_the_setpoint_is_applied_and_the_boost_stops(make_house) -> None:
    house = await _netatmo_house(make_house)
    engine = house.coordinator.automation_engine
    sim = _sim(house)
    await engine._set_temperature(70.0, reason="test write", mode="heat")
    await house._drain()
    await house.advance(minutes=6)  # past the 10 s and 130 s read-backs
    state = house.hass.states.get(sim.entity_id)
    assert state.state == "auto" and float(state.attributes["temperature"]) == pytest.approx(70.0), (
        "precondition: the valve reports auto holding CA's setpoint"
    )
    assert not _events(house, "hvac_mode_not_applied"), "#1756: auto holding the setpoint was read as an ignored mode"
    assert engine._hvac_write_record.episode_reason is None
    assert engine._auto_holds_setpoint is True

    sent = len(house.recorder.select("climate", "set_hvac_mode"))
    engine._mode_switch_marker = None  # a later cycle, past the dedupe window
    await engine._set_temperature(71.0, reason="test write 2", mode="heat")
    await house._drain()
    assert _mode_switches_after(house, sent) == [], "#1756: a second heat switch (a 30 C boost) was sent"
    assert float(house.hass.states.get(sim.entity_id).attributes["temperature"]) == pytest.approx(71.0)
