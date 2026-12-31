"""GET /api/climate_advisor/rooms and the coordinator's inputs for it (Issue #1353, R3a PR 5)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import room_balance
from custom_components.climate_advisor.api import API_VIEWS, ClimateAdvisorRoomsView
from custom_components.climate_advisor.const import API_ROOMS
from custom_components.climate_advisor.room_steering_live import room_balance_inputs
from tools.sim_harness.ha_stubs import set_loaded_zones

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
ROOMS = [{"id": "r1", "name": "Office", "sensor": "sensor.office"}]


def _rows():
    out = []
    for i in range(32):  # 8 h of heating then 8 h idle, the Office 2 F under the main sensor and 1 F under its target
        out.append(
            {
                "ts": (NOW - timedelta(minutes=30 * (32 - i))).isoformat(),
                "hvac": "heating" if i < 16 else "idle",
                "indoor_sensors": {"climate.z": 70.0},
                "room_temps": {"r1": 68.0},
                "lower": 69.0,
                "upper": 74.0,
            }
        )
    return out


def _request(coordinators: dict, query: dict | None = None):
    hass = MagicMock()
    set_loaded_zones(hass, coordinators)
    hass.config_entries.async_entries = MagicMock(return_value=[])
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
    req = MagicMock()
    req.app = {"hass": hass}
    req.method, req.path, req.remote = "GET", API_ROOMS, "127.0.0.1"
    req.query = req.rel_url.query = query or {}
    return req


@pytest.fixture(autouse=True)
def stand_in_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The endpoint's readings come from the stand-in zone (``room_balance_inputs`` reads a real one)."""
    monkeypatch.setattr(
        "custom_components.climate_advisor.api.room_steering_live.room_balance_inputs",
        lambda c: c.room_balance_inputs() if isinstance(c, MagicMock) else room_balance_inputs(c),
    )


def _coord(rows=None, rooms=ROOMS, config=None):
    c = MagicMock()
    c.zone_label = "Zone"
    c.config = {} if config is None else config
    log_rows = _rows() if rows is None else rows
    c.room_balance_inputs.return_value = {
        "rooms": rooms,
        "main_entity": "climate.z",
        "live": {"r1": room_balance.LiveRoom("heat_needed", 66.0)},
        "unit": "fahrenheit",
        "zone_hvac_action": "heating",
        "now": NOW,
        "window_fn": lambda lo, hi: log_rows,
        "raw_fn": lambda: log_rows,
    }
    return c


def test_the_endpoint_is_registered_authenticated_and_read_only() -> None:
    assert ClimateAdvisorRoomsView in API_VIEWS
    assert ClimateAdvisorRoomsView.requires_auth is True
    assert ClimateAdvisorRoomsView.url == "/api/climate_advisor/rooms"
    assert not hasattr(ClimateAdvisorRoomsView, "post")


def test_the_endpoint_builds_the_payload_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.climate_advisor.zone_registry.ir.async_create_issue", MagicMock())
    monkeypatch.setattr("custom_components.climate_advisor.api.zone_registry.list_zones", lambda _h: [])
    req = _request({"zoneA": _coord()}, {"zone": "zoneA"})
    resp = asyncio.run(ClimateAdvisorRoomsView().get(req))
    assert resp.status == 200
    office = resp.json_data["rooms"][0]
    assert office["state"] == "heat_needed" and office["temperature"] == 66.0
    assert office["heating"]["advice"] == "open_more"
    req.app["hass"].async_add_executor_job.assert_awaited_once()  # the chart log walk runs in the executor


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, "forced_air"),  # an entry from before the option behaves as forced air
        ({"heating_system": "forced_air"}, "forced_air"),
        ({"heating_system": "radiators"}, "radiators"),
        ({"heating_system": "underfloor"}, "underfloor"),
    ],
)
def test_the_payload_carries_the_zones_heating_system(
    monkeypatch: pytest.MonkeyPatch, config: dict, expected: str
) -> None:
    """The panel words heating advice for a valve in radiator / underfloor zones: the zone's own setting decides."""
    monkeypatch.setattr("custom_components.climate_advisor.zone_registry.ir.async_create_issue", MagicMock())
    monkeypatch.setattr("custom_components.climate_advisor.api.zone_registry.list_zones", lambda _h: [])
    req = _request({"zoneA": _coord(config=config)}, {"zone": "zoneA"})
    resp = asyncio.run(ClimateAdvisorRoomsView().get(req))
    assert resp.status == 200 and resp.json_data["heating_system"] == expected
    assert resp.json_data["rooms"][0]["heating"]["advice"] == "open_more"  # the advice code itself is unchanged


def test_the_endpoint_answers_503_and_400(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.climate_advisor.zone_registry.ir.async_create_issue", MagicMock())
    monkeypatch.setattr("custom_components.climate_advisor.api.zone_registry.list_zones", lambda _h: [])
    assert asyncio.run(ClimateAdvisorRoomsView().get(_request({}))).status == 503
    a, b = _coord(), _coord()
    assert asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": a, "zoneB": b}))).status == 400
    assert not a.room_balance_inputs.called  # never the wrong house
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": a, "zoneB": b}, {"zone": "zoneB"})))
    assert resp.status == 200 and b.room_balance_inputs.called and not a.room_balance_inputs.called


def test_a_zone_without_rooms_answers_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.climate_advisor.zone_registry.ir.async_create_issue", MagicMock())
    monkeypatch.setattr("custom_components.climate_advisor.api.zone_registry.list_zones", lambda _h: [])
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": _coord(rooms=[])}, {"zone": "zoneA"})))
    assert resp.status == 200 and resp.json_data["rooms"] == []


def test_coordinator_inputs_read_the_tracker_and_the_config() -> None:
    tracker = MagicMock()
    reading = SimpleNamespace(
        state="satisfied", temp_f=70.5, own_low_f=68.0, own_high_f=74.0, in_use=False, minutes_outside=12
    )
    tracker.reading.side_effect = lambda rid: reading if rid == "r1" else None
    log = MagicMock()
    fake = SimpleNamespace(
        room_tracker=tracker,
        config={
            "rooms": [*ROOMS, {"id": "r2", "name": "Den", "sensor": "sensor.den"}],
            "indoor_temp_source": "sensor",
            "indoor_temp_entity": "sensor.hall",
            "temp_unit": "celsius",
        },
        chart=SimpleNamespace(log=log, history=log, hvac_action=lambda: ""),
    )
    out = room_balance_inputs(fake)  # type: ignore[arg-type]
    assert out["main_entity"] == "sensor.hall" and out["unit"] == "celsius"
    # r2 has no reading yet; #1587 step 2: the room's own target, in use and its minutes outside it today
    assert out["live"] == {"r1": room_balance.LiveRoom("satisfied", 70.5, 68.0, 74.0, False, 12)}
    assert out["zone_hvac_action"] is None
    assert out["window_fn"] is log.rows_between and out["raw_fn"] is log.raw_entries
    fake.room_tracker = None  # unloaded or no rooms
    assert room_balance_inputs(fake)["live"] == {}  # type: ignore[arg-type]
