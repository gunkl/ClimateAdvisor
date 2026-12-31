"""The window advice part (``window_advice_live.py``) when something around it is missing or fails (Issue #2122).

Occupant view: a sensor, a schedule or the engine that cannot be read never breaks the zone's 5-minute check, never
sends a wrong "close the windows" notice, and never promises a fan start that cannot happen.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import window_advice_live as wal
from custom_components.climate_advisor.const import FAN_MODE_WHOLE_HOUSE
from custom_components.climate_advisor.humidity_facts import HumidAirVerdict

NOW = datetime(2026, 7, 15, 21, 30, tzinfo=UTC)
CROSSING = NOW + timedelta(hours=1)


def _broken(*_a, **_k):
    raise RuntimeError("cannot be read")


@pytest.fixture
def zone() -> SimpleNamespace:
    engine = MagicMock()
    engine._grace_active = False
    engine.fan_owner.off_hold_until = None
    engine.natural_vent.active = False
    engine.fan_limits.outdoor_air_blocked = lambda: False
    engine.fan_limits.humid_air_verdict = lambda **_k: SimpleNamespace(blocks=False)
    coordinator = SimpleNamespace(
        automation_engine=engine,
        config={"fan_mode": FAN_MODE_WHOLE_HOUSE, "wake_time": "06:30", "sleep_time": "22:30"},
        zone_label="Upstairs",
        _zone_log_id=lambda: "Upstairs",
        _current_classification=SimpleNamespace(tomorrow_low=50.0, today_low=52.0, windows_recommended=True),
        _occupancy_mode="home",
        _startup_coalesce_active=False,
        weather=SimpleNamespace(hourly=[], points=list),
        predictions=SimpleNamespace(control_predicted_indoor=lambda: [{"ts": NOW.isoformat(), "temp": 76.0}]),
        openings=SimpleNamespace(any_open=lambda: True, any_open_and_settled=lambda: True),
        outdoor_air=SimpleNamespace(humid_blocks=lambda _now=None: None),
        _thermostat_hvac_mode=lambda: "cool",
        sources=SimpleNamespace(router=None),
        readings=SimpleNamespace(),
        _emit_event=MagicMock(),
        _notify_in_background=MagicMock(),
        engine_facts=lambda now: None,
    )
    coordinator.part = wal.WindowAdviceLive(coordinator)
    return coordinator


# ── the predicted fan start ──────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def scan(zone, monkeypatch) -> list:
    """The forecast scan's calls: ``(comparator, after)``; it finds no start."""
    calls: list = []
    monkeypatch.setattr(wal, "find_temperature_crossing", lambda _i, _o, fn, after: calls.append((fn, after)))
    monkeypatch.setattr("custom_components.climate_advisor.zone_part.decide_sync", lambda _c, fn, *a, **k: fn(*a, **k))
    monkeypatch.setattr("custom_components.climate_advisor.zone_part._build_future_forecast_outdoor", lambda *_a: [])
    return calls


def test_the_scan_waits_for_the_end_of_a_pause_after_a_change(zone, scan, monkeypatch):
    until = NOW + timedelta(minutes=40)
    monkeypatch.setattr(wal.dt_util, "parse_datetime", datetime.fromisoformat)
    zone.automation_engine._grace_active = True
    zone.automation_engine._grace_end_time = until.isoformat()
    zone.part.predict_nat_vent_start(NOW, None)
    assert [after for _fn, after in scan] == [until]


@pytest.mark.parametrize(
    "state",
    [
        {"_grace_active": True, "_grace_end_time": "2026-07-15T22:00:00"},  # no time zone: cannot be ordered
        {"_grace_active": True, "_grace_end_time": None},
        {"off_hold_until": datetime(2026, 7, 15, 22, 0)},  # noqa: DTZ001 - the case under test
    ],
)
def test_no_fan_start_is_promised_while_the_end_of_a_pause_is_unknown(zone, scan, monkeypatch, state):
    monkeypatch.setattr(wal.dt_util, "parse_datetime", datetime.fromisoformat)
    for name, value in state.items():
        owner = zone.automation_engine.fan_owner if name == "off_hold_until" else zone.automation_engine
        setattr(owner, name, value)
    assert zone.part.predict_nat_vent_start(NOW, None) == (None, None)
    assert scan == []


def test_at_night_the_start_is_judged_by_the_bedroom(zone, scan, monkeypatch):
    zone.config["sleep_indoor_temp_entity"] = "sensor.bedroom"
    zone.automation_engine.sleep_comfort_temp_f = lambda: 73.0
    zone.readings.indoor_reading = lambda: SimpleNamespace(primary_value=76.0)
    zone.part.predict_nat_vent_start(NOW, None)
    judged: list[float] = []

    def _start(*_a, indoor, **_k):
        judged.append(indoor)
        return SimpleNamespace(to_state=None, fan_should_be_active=False)

    zone.automation_engine.natural_vent.nat_vent_start_decision = _start
    judge = scan[0][0]
    asleep = {"now": True}
    monkeypatch.setattr(wal, "_in_sleep_window", lambda *_a: asleep["now"])
    assert judge(CROSSING, 60.0, 75.0) is False
    asleep["now"] = False
    judge(CROSSING, 60.0, 75.0)
    assert judged == [72.0, 75.0]


# ── the notices ──────────────────────────────────────────────────────────────────────────────────────────────────
HUMID = HumidAirVerdict(blocks=True, reason="ceiling", outdoor_dp_f=67.0, indoor_dp_f=55.0, ceiling_f=65.0)
COLD_NIGHT = SimpleNamespace(close_before_bed=True, projected_wake_f=61.0, hours_to_floor=3.0, outcome="close")


def _nothing_said(zone) -> bool:
    return not zone._emit_event.called and not zone._notify_in_background.called


def test_the_humid_notice_waits_while_another_close_notice_is_fresh(zone, monkeypatch):
    zone.outdoor_air.humid_blocks = lambda _now=None: HUMID
    monkeypatch.setattr(wal, "close_windows_notice_refusal", lambda *_a: "recent")
    zone.part._tick_humid_notice(NOW)
    assert _nothing_said(zone) and zone.part._humid_notice_episode is False
    monkeypatch.setattr(wal, "close_windows_notice_refusal", lambda *_a: None)
    zone.part._tick_humid_notice(NOW)
    assert zone._emit_event.call_args.args[0] == "humid_windows_close_notice"
    assert zone._notify_in_background.call_args.args[2] == "door_window_pause"
    assert zone._notify_in_background.call_args.kwargs == {"email": False}


def test_the_bedtime_notice_waits_while_another_close_notice_is_fresh(zone, monkeypatch):
    monkeypatch.setattr(wal, "_in_sleep_window", lambda *_a: False)
    monkeypatch.setattr(wal, "next_schedule_event", lambda *_a: NOW + timedelta(hours=9))
    monkeypatch.setattr(zone.part, "bedtime_advice", lambda *_a: COLD_NIGHT)
    monkeypatch.setattr(wal, "close_windows_notice_refusal", lambda *_a: "recent")
    zone.part._tick_bedtime_notice(NOW)
    assert _nothing_said(zone) and zone.part._bedtime_notice_night is None
    monkeypatch.setattr(wal, "close_windows_notice_refusal", lambda *_a: None)
    zone.automation_engine.sleep_comfort_temp_f = lambda: 69.0
    zone.part._tick_bedtime_notice(NOW)
    zone.part._tick_bedtime_notice(NOW + timedelta(minutes=5))
    assert [c.args[0] for c in zone._emit_event.call_args_list] == ["bedtime_close_windows_advised"], "once per night"
    assert zone._notify_in_background.call_args.kwargs == {"email": False}


def test_a_failing_sensor_read_never_breaks_the_five_minute_check(zone):
    zone.outdoor_air.humid_blocks = _broken
    zone.openings.any_open_and_settled = _broken
    zone.part.tick()
    assert _nothing_said(zone)


def test_the_humid_notice_only_promises_cooling_it_is_sure_of(zone):
    zone.automation_engine._get_thermostat_capabilities = lambda: None
    assert zone.part._humid_notice_cools() is True
    zone.automation_engine._get_thermostat_capabilities = _broken
    assert zone.part._humid_notice_cools() is False
    zone.automation_engine = None
    assert zone.part._humid_notice_cools() is False


def test_the_notice_is_recorded_without_an_engine(zone):
    zone.automation_engine = None
    zone.part._send_close_windows_notice("humid", NOW, title=None, message=None, event_type="x", payload={"a": 1})
    zone._emit_event.assert_called_once_with("x", {"a": 1})


# ── before bed ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_no_bedtime_advice_without_a_wake_up_time(zone, monkeypatch):
    monkeypatch.setattr(wal, "next_schedule_event", lambda *_a: None)
    assert zone.part.bedtime_advice(NOW) is None
    assert zone.part.bedtime_advice_holds_at(NOW) is False


# ── the plan ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_without_a_plan_the_engine_gets_no_cutoff(zone):
    assert zone.part.plan is None and zone.part.cutoff is None and zone.part.cutoff_already_reached is False
    zone.part._plan = {"nat_vent_cutoff": CROSSING, "nat_vent_cutoff_already_reached": True}
    assert zone.part.cutoff == CROSSING and zone.part.cutoff_already_reached is True
    zone.predictions.control_predicted_indoor = lambda: []
    zone.part.compute_plan()
    assert zone.part.plan is None, "no predicted temperatures: an old plan is not kept"
