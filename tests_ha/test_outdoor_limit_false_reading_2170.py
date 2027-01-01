"""Real-HA test for Issue #2170: a wrong outdoor reading must not leave the house without heating.

Occupant story: the outdoor sensor's battery was changed indoors, so it read about 20 C in winter for a while. "No
heating above outdoor" turned the heating off at the first such reading, and the thermostat (Netatmo) then refused
every request to heat again for a day. Now the reading has to stay past the limit for an hour, and a thermostat that
refuses to start from Off is started with ``climate.turn_on``. The cooling limit is the mirror.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytestmark = pytest.mark.house

PORCH = "sensor.porch"
WINTER = {"limit": ("heat_lockout_outdoor_temp", 66.2), "real": 40.0, "wrong": 67.5}
SUMMER = {"limit": ("cool_lockout_outdoor_temp", 60.0), "real": 88.0, "wrong": 55.0}


def _porch(house, value: float | str) -> None:
    house.hass.states.async_set(
        PORCH, str(value), {"unit_of_measurement": "°F", "device_class": "temperature"}, force_update=True
    )


async def _house(make_house, case: dict, *, profiles: list[str]):
    winter = case is WINTER
    key, limit = case["limit"]
    house = await make_house(
        fan=None,
        contacts=[],
        startup="settled",
        profile="scripted",
        start=datetime(2026, 1 if winter else 7, 15, 17, 0, tzinfo=UTC),
        initial_indoor_f=69.0 if winter else 76.0,
        outdoor_f=case["real"],
        high_f=45.0 if winter else 92.0,
        low_f=30.0 if winter else 70.0,
        device_profiles=profiles,
        ca_config={
            "fan_min_runtime_per_hour": 0,
            "outdoor_temp_source": "sensor",
            "outdoor_temp_entity": PORCH,
            "hvac_season": "heat_only" if winter else "cool_only",
            key: limit,
        },
    )
    _porch(house, case["real"])
    await house.advance(minutes=40)
    return house


def _thermostat(house):
    return house.hass.data["ca_dev_thermostat_sim"][house.sim_entry.entry_id]["thermostat_entity"]


def _mode(house) -> str:
    return house.hass.states.get(_thermostat(house).entity_id).state


def _limits_engaged(house) -> list[dict]:
    log = house.coordinator._event_log
    return [e for e in log if e.get("type") == "hvac_lockout_engaged" and e.get("reason") == "outdoor_lockout"]


async def _wrong_reading(house, case: dict, minutes: int) -> None:
    _porch(house, "unavailable")
    await house.advance(minutes=30)
    _porch(house, case["real"])
    await house.advance(minutes=1)
    _porch(house, case["wrong"])
    await house.advance(minutes=minutes)


@pytest.mark.parametrize("case", [WINTER, SUMMER], ids=["heating", "cooling"])
async def test_forty_wrong_minutes_change_nothing(make_house, case) -> None:
    house = await _house(make_house, case, profiles=["auto_holds_setpoint"] if case is WINTER else [])
    before = _mode(house)
    assert before != "off"
    await _wrong_reading(house, case, 40)
    assert _mode(house) == before
    _porch(house, case["real"])
    await house.advance(minutes=40)
    assert _mode(house) == before
    assert not _limits_engaged(house)


@pytest.mark.parametrize("case", [WINTER, SUMMER], ids=["heating", "cooling"])
async def test_a_reading_past_the_limit_for_an_hour_still_counts(make_house, case) -> None:
    house = await _house(make_house, case, profiles=["auto_holds_setpoint"] if case is WINTER else [])
    await _wrong_reading(house, case, 70)
    assert _mode(house) == "off"
    assert len(_limits_engaged(house)) == 1
    _porch(house, case["real"])
    await house.advance(minutes=6)
    assert _mode(house) != "off", "the limit must end as soon as the reading is back"


@pytest.mark.parametrize("silent", [False, True], ids=["refuses", "never_answers"])
async def test_the_heating_comes_back_on_a_thermostat_that_needs_turn_on(make_house, silent) -> None:
    house = await _house(make_house, WINTER, profiles=["restarts_only_with_turn_on"])
    await _wrong_reading(house, WINTER, 70)
    assert _mode(house) == "off"
    sim = _thermostat(house)
    if silent:  # the refusal comes after Climate Advisor stopped waiting: it hears nothing

        async def _ignore(*_args, **_kwargs) -> None:
            return None

        for name in ("async_set_hvac_mode", "async_set_temperature"):
            real = getattr(sim, name)

            async def _call(*args, _real=real, **kwargs) -> None:
                await (_ignore if _mode(house) == "off" else _real)(*args, **kwargs)

            setattr(sim, name, _call)
    _porch(house, WINTER["real"])
    await house.advance(minutes=6)
    assert _mode(house) == "auto", "the heating must be back within minutes"
    await house.advance(minutes=35)
    state = house.hass.states.get(sim.entity_id)
    assert state.state == "auto"
    assert float(state.attributes["temperature"]) == pytest.approx(70.0), "not left on the thermostat's own schedule"
    assert not [e for e in house.coordinator._event_log if "override" in str(e.get("type"))], "nobody touched it"
    turned_on = [c for c in house.recorder.select("climate", "turn_on") if c.origin.startswith("ca")]
    assert len(turned_on) == 1


async def test_a_thermostat_that_keeps_refusing_alerts_within_the_hour(make_house) -> None:
    house = await _house(make_house, WINTER, profiles=["restarts_only_with_turn_on"])
    sim = _thermostat(house)

    async def _refuse() -> None:
        from homeassistant.exceptions import HomeAssistantError

        raise HomeAssistantError("403 - Forbidden")

    sim.async_turn_on = _refuse
    await _wrong_reading(house, WINTER, 70)
    _porch(house, WINTER["real"])
    house.set_indoor(60.0)
    await house.advance(minutes=75)
    alerts = [
        c.data for c in house.recorder.calls if c.domain == "notify" and "refused" in str(c.data.get("message", ""))
    ]
    assert len(alerts) == 1, "one warning, well before the three-hour alert"
    assert "Turn it on at the thermostat" in alerts[0]["message"]
