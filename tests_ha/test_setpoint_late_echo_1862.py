"""Real-HA test for Issue #1862: Climate Advisor's own setpoint, shown after the 180 s echo window, is not the occupant.

Occupant story (#1859, ecobee): Home Assistant's ecobee integration reads the cloud right after a write (the old value
comes back) and then at most once every 180 s, so the thermostat first showed Climate Advisor's 72 F about 4 minutes
after the write. The read-back had logged a rejection at the end of the 180 s echo window, and the late 72 was read as
the person turning the dial: a false manual override and a 30-minute pause while the bedroom drifted 2 F.

The simulated thermostat reports ``set_temperature`` ``set_echo_delay()`` seconds after the call, without the
caller's Context (a cloud thermostat). Run in both fan configurations.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.house

_FANS = ["whf", "hvac_fan"]
SIM_DOMAIN = "ca_dev_thermostat_sim"
ECOBEE_ECHO_S = 237  # #1859: 180 s cloud-read throttle, then the next 60 s poll

_HOUSE = {
    "contacts": [],
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 1, 15, 2, 0, tzinfo=UTC),
    "initial_indoor_f": 68.0,
    "outdoor_f": 30.0,
    "high_f": 38.0,
    "low_f": 22.0,
    "initial_hvac_mode": "heat",
}
_CA_CONFIG = {"fan_min_runtime_per_hour": 0, "manual_grace_seconds": 1800, "override_confirm_seconds": 60}


async def _quiet_house(make_house, fan):
    house = await make_house(fan=fan, ca_config=dict(_CA_CONFIG), **_HOUSE)
    await house.advance(seconds=420)  # past the start-up window and CA's own start-up commands
    return house


def _sim(house):
    return house.hass.data[SIM_DOMAIN][house.sim_entry.entry_id]["thermostat_entity"]


def _overrides(house) -> int:
    return house.coordinator.day_record.record.manual_overrides


async def _ca_writes_and_ecobee_answers_late(house, setpoint_f: float) -> None:
    _sim(house).set_echo_delay(ECOBEE_ECHO_S)
    await house.coordinator.automation_engine._set_temperature(setpoint_f, reason="test bedtime", mode="heat")
    await house._drain()
    _sim(house).set_echo_delay(0)


@pytest.mark.parametrize("fan", _FANS)
async def test_late_echo_after_the_window_is_not_an_override_and_ends_the_rejection(make_house, fan) -> None:
    house = await _quiet_house(make_house, fan)
    engine = house.coordinator.automation_engine
    before = house.thermostat.setpoint_f
    await _ca_writes_and_ecobee_answers_late(house, before + 2.0)
    await house.advance(seconds=200)  # the read-back re-check at the end of the 180 s echo window
    assert house.thermostat.setpoint_f == before, "precondition: the thermostat has not shown the write yet"
    assert engine._setpoint_reject_streak == 1, "precondition: the read-back logged the rejection (as in #1859)"
    await house.advance(seconds=ECOBEE_ECHO_S - 200 + 10)
    assert house.thermostat.setpoint_f == before + 2.0, "precondition: the late echo arrived"
    assert _overrides(house) == 0, "Climate Advisor's own late echo was counted as the occupant"
    assert not engine._manual_override_active and not engine._override_confirm_pending
    assert engine._setpoint_reject_streak == 0, "the late echo did not end the rejection"
    assert engine._setpoint_retry_cancel is None, "the 15-minute retry is still armed over the value now shown"
    await house.advance(minutes=5)
    assert not engine._manual_override_active and not engine._override_confirm_pending
    assert not engine._grace_active, "a false override paused automation for the manual grace period"


@pytest.mark.parametrize("fan", _FANS)
async def test_a_different_value_after_the_window_is_still_an_override(make_house, fan) -> None:
    house = await _quiet_house(make_house, fan)
    engine = house.coordinator.automation_engine
    before = house.thermostat.setpoint_f
    _sim(house).set_echo_delay(100_000)  # the write never shows
    await engine._set_temperature(before + 2.0, reason="test bedtime", mode="heat")
    await house._drain()
    _sim(house).set_echo_delay(0)
    await house.advance(seconds=ECOBEE_ECHO_S)
    await house.occupant_sets_thermostat(setpoint_f=before + 5.0)
    await house.advance(seconds=120)
    assert _overrides(house) >= 1, "the occupant's change was swallowed as Climate Advisor's echo"
    assert engine._manual_override_active or engine._override_confirm_pending
