"""Real-HA test for Issue #2179: Debug and Analysis say what the features do and did, and nothing else changes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import feature_states, feature_watch, llm
from custom_components.climate_advisor.feature_watch import (
    COMFORT_PERIOD,
    EVENT_ENDED,
    EVENT_STARTED,
    EVENT_TURNED_ON,
    HIGH_COST,
    NO_HEAT,
    TURNED_ON,
)

pytestmark = pytest.mark.house

PORCH = "sensor.porch"
EMMA = "schedule.emma_home"


def _porch(house, value: float) -> None:
    house.hass.states.async_set(
        PORCH, str(value), {"unit_of_measurement": "°F", "device_class": "temperature"}, force_update=True
    )


async def _house(make_house, **config):
    house = await make_house(
        fan=None,
        contacts=[],
        startup="settled",
        profile="scripted",
        start=datetime(2026, 1, 15, 17, 0, tzinfo=UTC),
        initial_indoor_f=69.0,
        outdoor_f=40.0,
        high_f=45.0,
        low_f=30.0,
        device_profiles=["restarts_only_with_turn_on"],
        ca_config={
            "fan_min_runtime_per_hour": 0,
            "outdoor_temp_source": "sensor",
            "outdoor_temp_entity": PORCH,
            "hvac_season": "heat_only",
            "heat_lockout_outdoor_temp": 66.2,
            **config,
        },
    )
    _porch(house, 40.0)
    await house.advance(minutes=40)
    return house


def _events(house, kind: str) -> list[dict]:
    return [e for e in house.coordinator._event_log if e.get("type") == kind]


def _debug(house) -> dict[str, dict]:
    rows = feature_states.features_now(house.hass, house.ca_entry, house.coordinator)
    return {row["id"]: row for row in rows}


async def test_an_outdoor_limit_and_the_restart_are_recorded(make_house) -> None:
    house = await _house(make_house)
    assert _debug(house)["outdoor_limits"]["acting"] is False, "set up, not acting"
    _porch(house, 67.5)
    await house.advance(minutes=75)
    (started,) = [e for e in _events(house, EVENT_STARTED) if e["feature"] == NO_HEAT]
    row = _debug(house)["outdoor_limits"]
    assert row["acting"] is True and "warmer outdoors" in row["details"]["now"][0] and row["since"]
    _porch(house, 40.0)
    await house.advance(minutes=10)
    (ended,) = [e for e in _events(house, EVENT_ENDED) if e["feature"] == NO_HEAT]
    assert dt_util.parse_datetime(ended["since"]) >= dt_util.parse_datetime(started["time"]) - timedelta(minutes=1)
    assert ended["minutes"] >= 1 and ended["ran_min"] == 0
    assert len(_events(house, EVENT_TURNED_ON)) == 1
    week = {r["id"]: r for r in house.coordinator.feature_watch.week()["rows"]}
    assert week[NO_HEAT]["times"] == 1 and week[TURNED_ON]["times"] == 1


async def test_a_high_cost_period_is_recorded_from_start_to_end(make_house) -> None:
    peak = {"id": "peak", "name": "Emma's rate", "days": ["mon"], "start": "01:00", "end": "02:00", "cost_tag": "high"}
    house = await _house(make_house, schedules=[{**peak, "hours_entity": "sensor.hours"}])
    begin = dt_util.utcnow() + timedelta(minutes=20)
    span = {"start": begin.isoformat(), "end": (begin + timedelta(hours=1)).isoformat()}
    house.hass.states.async_set("sensor.hours", "off", {"periods": [span]})
    await house.hass.async_block_till_done()
    assert not _events(house, EVENT_STARTED)
    await house.advance(minutes=30)
    row = _debug(house)["high_cost"]
    assert row["acting"] is True and row["details"]["high_cost_hours"]["coming"]
    saved = json.loads(json.dumps(house.coordinator.feature_watch.to_state()))
    await house.advance(minutes=65)
    (ended,) = [e for e in _events(house, EVENT_ENDED) if e["feature"] == HIGH_COST]
    assert 58 <= ended["minutes"] <= 62
    assert "Emma" not in json.dumps(_events(house, EVENT_STARTED) + _events(house, EVENT_ENDED))
    # a restart during the period goes on from when it began
    watch = house.coordinator.feature_watch
    watch.acting.clear()
    watch.restore(saved)
    assert watch.to_state() == saved and HIGH_COST in watch.acting


async def test_one_unreadable_feature_hides_no_other(make_house, monkeypatch) -> None:
    house = await _house(make_house)
    watch = house.coordinator.feature_watch

    def _broken(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(watch.host, "linked_note", _broken)
    _porch(house, 67.5)
    await house.advance(minutes=75)
    assert NO_HEAT in watch.acting


async def test_debug_and_the_assistant_say_the_same_and_the_download_is_home_assistants(
    make_house, hass_client, hass_admin_user
) -> None:
    period = {"id": "p1", "name": "Emma home", "entity": EMMA, "heat": 71.0, "cool": 77.0}
    house = await _house(make_house, comfort_periods=[period])
    house.hass.states.async_set(EMMA, "on")
    await house.hass.async_block_till_done()
    await house.advance(minutes=35)
    refresh = await house.hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/x")
    client = await hass_client(house.hass.auth.async_create_access_token(refresh))
    zone = house.ca_entry.entry_id
    debug = await (await client.get(f"/api/climate_advisor/automation_state?zone={zone}")).json()
    rows = {row["id"]: row for row in debug["features"]}
    assert rows["comfort_period"]["acting"] is (COMFORT_PERIOD in house.coordinator.feature_watch.acting) is True
    texts = await llm._texts(house.hass, "en", "entity", "selector")
    said = feature_states.feature_states(house.hass, house.ca_entry, house.coordinator, house.coordinator.data, texts)
    assert rows["comfort_period"]["details"]["comfort_period"] == said["comfort_period"]

    learning = await (await client.get(f"/api/climate_advisor/learning?zone={zone}")).json()
    assert [r["id"] for r in learning["features_week"]["rows"] if r["now"]] == [COMFORT_PERIOD]
    assert learning["second_thermostat"] is None and learning["whole_house_fan"] is False

    member = await house.hass.auth.async_create_user("Household Member", group_ids=["system-users"])
    token = await house.hass.auth.async_create_refresh_token(member, "https://example.com/user")
    user = await hass_client(house.hass.auth.async_create_access_token(token))
    assert (await user.get(f"/api/climate_advisor/diagnostics?zone={zone}")).status == 403, "it carries the settings"
    response = await client.get(f"/api/climate_advisor/diagnostics?zone={zone}")
    assert response.status == 200
    text = await response.text()
    payload = json.loads(text)
    assert {"config", "debug_state", "zone_capability", "awake_schedule_check", "thermostat_snapshot"} <= set(payload)
    assert "Emma" not in text and "emma" not in text


@pytest.mark.parametrize(
    ("name", "own", "acts"),
    [
        ("arrival", {"state": "preparing"}, True),
        ("arrival", {"state": "waiting"}, False),
        ("fireplace", {"burning": True}, True),
        ("fireplace", {"burning": False}, False),
        ("ventilator", {"running": True}, True),
        ("blower_balancing", {"running_to_balance": False, "testing": True}, True),
        ("blower_balancing", {"running_to_balance": False}, False),
        ("radiators", {"acting": "holding back"}, True),
        ("radiators", {"acting": None}, False),
        ("room_steering", {"who_steers": "the rooms"}, True),
        ("room_steering", {"who_steers": feature_states._WHO_STEERS[feature_states.room_balance.WHO_AWAY]}, False),
        ("heating_demand", 40, None),
    ],
)
def test_debug_says_whether_a_feature_acts(name, own, acts) -> None:
    feature = next(f for f in feature_states.FEATURES if f.id == name)
    assert feature_states._acts(feature, {feature.states[0]: own}, {}) is acts


async def test_a_reading_that_fails_ends_nothing(make_house, monkeypatch) -> None:
    house = await _house(make_house)
    watch = house.coordinator.feature_watch
    watch.acting = {NO_HEAT: feature_watch.Spell(dt_util.now(), None, {})}

    def broken(*_a):
        raise RuntimeError("no reading")

    monkeypatch.setattr(type(watch.host), "zone_service", broken)
    monkeypatch.setattr(type(watch.host), "hvac_minutes_today", broken)
    assert watch._ran_min() is None
    watch.check()
    assert NO_HEAT in watch.acting and not _events(house, EVENT_ENDED)
