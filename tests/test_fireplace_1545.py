"""Issue #1545: a fireplace or wood stove, driven by the user's "fireplace on" signal.

Occupant story: the household lights the living-room fireplace on a cold evening. The furnace would heat against it
(the hallway thermostat reads cool while the fire room roasts), the whole-house fan might run, and the thermal models
would learn the fire's heat as the house's own. With a "fireplace on" signal (a switch, a helper toggle or a template
binary sensor): heating holds at the Away temperature, nothing cools the house, no whole-house fan runs, the furnace
blower spreads the fire's heat while the fire room is well above the main sensor (forced air with a room sensor),
learning is masked for the fire and its after-heat tail, and the household is told when the room gets hot. A helper
toggle left on is turned off after six hours, and the fireplace is turned off when everyone leaves. Climate Advisor
never turns a fireplace on and never regulates it.

Tier A where it matters: the real ClimateAdvisorCoordinator + AutomationEngine under FakeHass/FakeScheduler
(``tools/sim_harness``). Each behaviour test fails with its gate reverted (see the report's revert proofs).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from tools.sim_harness.ha_stubs import install_ha_stubs

install_ha_stubs()

from custom_components.climate_advisor import fireplace as fp  # noqa: E402
from custom_components.climate_advisor import learning_exclusion as lx  # noqa: E402
from custom_components.climate_advisor import zone_capability as zc  # noqa: E402
from custom_components.climate_advisor.ai_skills_context import (  # noqa: E402
    _NO_DEDUP,
    EVENT_RENDERERS,
    _fireplace_line,
)
from tools.sim_harness._loop import run_coro  # noqa: E402
from tools.sim_harness.build_coordinator import build_headless_coordinator, build_headless_multi_zone  # noqa: E402
from tools.sim_harness.session import make_session  # noqa: E402

T0 = datetime(2026, 11, 20, 17, 30, tzinfo=UTC)
SIGNAL = "switch.fireplace"
ROOM = "sensor.fireplace_room_temp"
HELPER = "input_boolean.fireplace"


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


# ============================================================================================ the pure module


def test_signal_domain_and_reading():
    assert fp.signal_domain("switch.x") == "switch"
    assert fp.signal_domain("input_boolean.x") == "input_boolean"
    assert fp.signal_domain("binary_sensor.x") == "binary_sensor"
    assert fp.signal_domain("sensor.x") is None and fp.signal_domain(None) is None and fp.signal_domain("bad") is None
    assert fp.signal_reading("on") is True and fp.signal_reading("off") is False
    for dark in ("unavailable", "unknown", None, "", "42"):
        assert fp.signal_reading(dark) is None


def test_signal_lifecycle_and_an_unreadable_signal_keeps_the_lockout():
    s = fp.FireplaceSession()
    assert s.note_signal(False, T0) is None and not s.active
    assert s.note_signal(True, T0) == "started" and s.active and s.on_since == T0
    assert s.note_signal(True, _at(1)) is None
    assert s.note_signal(None, _at(2)) == "lost" and s.active  # the lockout stays on
    assert s.note_signal(None, _at(3)) is None
    assert not s.signal_lost_due(_at(6)) and s.signal_lost_due(_at(7))  # 5 minutes after it went dark
    s.signal_lost_notified = True
    assert not s.signal_lost_due(_at(30))  # once
    assert s.note_signal(True, _at(31)) == "recovered" and s.active and not s.signal_lost_notified
    assert s.note_signal(False, _at(40)) == "ended" and not s.active and s.off_at == _at(40)
    # a signal that was never readable leaves the lockout off
    never = fp.FireplaceSession()
    assert never.note_signal(None, T0) == "lost" and not never.active


def test_six_hour_rule_is_for_a_manual_helper_only_and_once_per_fire():
    s = fp.FireplaceSession()
    s.start(T0)
    assert not s.auto_off_due("input_boolean", _at(359))
    assert s.auto_off_due("input_boolean", _at(360))
    assert not s.auto_off_due("switch", _at(400)) and not s.auto_off_due("binary_sensor", _at(400))
    s.auto_off_sent = True
    assert not s.auto_off_due("input_boolean", _at(500))
    s.stop(_at(501))
    s.start(_at(600))
    assert not s.auto_off_sent and s.auto_off_due("input_boolean", _at(960))


def test_learning_tail_with_and_without_a_room_sensor():
    s = fp.FireplaceSession()
    s.start(T0)
    assert s.masks_learning(_at(1), room_f=None, main_f=None, has_room_sensor=False)
    s.stop(_at(60))
    # room sensor: until the room is within 1 F of the main sensor ...
    assert s.masks_learning(_at(61), room_f=72.0, main_f=68.0, has_room_sensor=True)
    assert s.masks_learning(_at(62), room_f=None, main_f=68.0, has_room_sensor=True)  # unreadable: keep masking
    assert not s.masks_learning(_at(63), room_f=69.0, main_f=68.0, has_room_sensor=True) and s.off_at is None
    # ... or the 6 h cap
    s.start(_at(100))
    s.stop(_at(160))
    assert s.masks_learning(_at(160 + 359), room_f=75.0, main_f=68.0, has_room_sensor=True)
    assert not s.masks_learning(_at(160 + 360), room_f=75.0, main_f=68.0, has_room_sensor=True)
    # no room sensor: the fixed 4 h tail
    s.start(_at(1000))
    s.stop(_at(1060))
    assert fp.TAIL_FIXED_S == 4 * 3600
    assert s.masks_learning(_at(1060 + 239), room_f=None, main_f=None, has_room_sensor=False)
    assert not s.masks_learning(_at(1060 + 240), room_f=None, main_f=None, has_room_sensor=False)


def test_heat_notice_sequence_in_fahrenheit():
    s = fp.FireplaceSession()
    s.start(T0)
    step = lambda t, f: s.step_alerts(f, 74.0, unit="fahrenheit", now=_at(t))  # noqa: E731
    assert step(0, 73.9) == []
    assert step(1, 74.0) == [fp.ALERT_CEILING]
    assert step(2, 75.0) == []
    assert step(3, 77.0) == [fp.ALERT_MARGIN]  # ceiling + 3 F
    assert step(30, 79.0) == []  # rising, but within the hour
    assert step(63, 79.0) == [fp.ALERT_RISING]
    assert step(130, 79.2) == []  # not rising enough (0.5 F)
    assert step(131, 79.6) == [fp.ALERT_RISING]
    assert step(140, 72.9) == []  # 1 F below the ceiling: starts over
    assert step(141, 74.1) == []  # Issue #1897: said 10 minutes ago, so this crossing is not news
    assert step(150, 72.9) == []
    assert step(192, 74.1) == [fp.ALERT_CEILING]  # an hour after the last notice


def test_a_jump_past_the_margin_is_one_notice_and_the_extreme_is_said_again_only_when_clearly_hotter():
    s = fp.FireplaceSession()
    s.start(T0)
    step = lambda t, f: s.step_alerts(f, 74.0, unit="fahrenheit", now=_at(t))  # noqa: E731
    assert step(0, 78.0) == [fp.ALERT_MARGIN]
    assert step(5, 85.2) == [fp.ALERT_EXTREME]
    assert step(35, 85.6) == []  # still as hot: said once (Issue #1897, owner)
    assert step(70, 84.5) == []  # fell a little
    assert step(75, 85.1) == []  # and back: not a new alert
    assert step(80, 90.2) == [fp.ALERT_EXTREME]  # 5 F hotter
    assert step(85, 96.0) == []  # hotter again, but within 30 minutes
    assert step(111, 96.0) == [fp.ALERT_EXTREME]
    # no ceiling known: only the extreme alert runs; nothing when the fire is out or the reading missing
    t = fp.FireplaceSession()
    t.start(T0)
    assert t.step_alerts(80.0, None, unit="fahrenheit", now=T0) == []
    assert t.step_alerts(None, 74.0, unit="fahrenheit", now=T0) == []
    assert t.step_alerts(86.0, None, unit="fahrenheit", now=T0) == [fp.ALERT_EXTREME]
    t.stop(_at(1))
    assert t.step_alerts(99.0, 74.0, unit="fahrenheit", now=_at(60)) == []


def test_celsius_thresholds():
    assert fp.alert_margin_f("celsius") == pytest.approx(2.7) and fp.alert_margin_f("fahrenheit") == 3.0
    assert fp.extreme_f("celsius") == pytest.approx(85.1) and fp.extreme_f("fahrenheit") == 85.0
    c, f = fp.FireplaceSession(), fp.FireplaceSession()
    c.start(T0)
    f.start(T0)
    c.step_alerts(74.0, 74.0, unit="celsius", now=T0)
    f.step_alerts(74.0, 74.0, unit="fahrenheit", now=T0)
    assert c.step_alerts(76.8, 74.0, unit="celsius", now=_at(1)) == [fp.ALERT_MARGIN]  # 1.5 C over
    assert f.step_alerts(76.8, 74.0, unit="fahrenheit", now=_at(1)) == []  # under 3 F
    assert f.step_alerts(85.01, 74.0, unit="fahrenheit", now=_at(2)) == [fp.ALERT_EXTREME]
    assert fp.ALERT_EXTREME not in c.step_alerts(85.01, 74.0, unit="celsius", now=_at(2))  # under 29.5 C


def test_circulation_hysteresis_and_dwell():
    nxt = fp.circulation_next
    assert nxt(False, None, now=T0, changed_at=None) is False
    assert nxt(True, None, now=T0, changed_at=None) is True  # no reading (a restart, a dropout): stays as it is
    assert nxt(False, 2.9, now=T0, changed_at=None) is False
    assert nxt(False, 3.0, now=T0, changed_at=None) is True
    assert nxt(True, 1.1, now=T0, changed_at=None) is True
    assert nxt(True, 1.0, now=T0, changed_at=None) is False
    assert nxt(True, 0.5, now=_at(9), changed_at=T0) is True  # the 10-minute dwell holds it
    assert nxt(True, 0.5, now=_at(10), changed_at=T0) is False
    assert nxt(False, 5.0, now=_at(5), changed_at=T0) is False


def test_storage_round_trip_and_old_or_bad_data():
    s = fp.FireplaceSession()
    s.start(T0)
    s.set_blower(True, _at(5))
    s.step_alerts(77.5, 74.0, unit="fahrenheit", now=_at(6))
    s.note_signal(None, _at(7))
    s.signal_lost_notified = True
    s.auto_off_sent = True
    s.blower_declined = True
    back = fp.FireplaceSession.from_state(json.loads(json.dumps(s.to_state())))
    assert back == s
    for raw in (None, "x", 5, [], {}, {"active": "yes", "on_since": "garbage", "alert_level": 9}):
        old = fp.FireplaceSession.from_state(raw)
        assert old.active in (False, True) and old.on_since is None and 0 <= old.alert_level <= 2
    assert fp.FireplaceSession.from_state(None) == fp.FireplaceSession()
    naive = fp.FireplaceSession.from_state({"active": True, "on_since": "2026-11-20T17:30:00"})
    assert naive.active and naive.on_since is None  # a naive stamp is ignored


# ===================================================================== zone capability and the learning mask


def _cool(**kw: Any) -> zc.FamilyAvailability:
    base: dict[str, Any] = {
        "equipment": True,
        "season": zc.SEASON_AUTO,
        "outdoor_locked": False,
        "indoor_f": 80.0,
        "floor_f": 68.0,
        "ceiling_f": 74.0,
        "tolerance_f": 2.0,
    }
    base.update(kw)
    return zc.resolve_family("cool", **base)


def test_the_fireplace_locks_cooling_with_no_safety_release():
    locked = _cool(fireplace_locked=True, released_before=True)
    assert not locked.available and locked.reason == zc.REASON_FIREPLACE and locked.policy_locked
    assert not locked.safety_released  # 6 F past the ceiling: still locked (no release)
    assert _cool().available
    assert not _cool(equipment=False, fireplace_locked=True).available  # no equipment wins
    cap = zc.resolve_zone_capability(equipment_heat=True, equipment_cool=True, fireplace_cool_locked=True)
    assert cap.heat.available and not cap.cool.available and cap.cool.reason == zc.REASON_FIREPLACE
    svc = zc.service_from(cap)
    assert svc.cool is True and svc.heat is True  # plans and briefings still count on it: a fire is temporary


def test_the_learning_resolver_adds_the_fireplace_reason_without_blocking_fits():
    assert lx.resolve(None, T0, learning_enabled=True, recal_active=False) == frozenset()
    got = lx.resolve(None, T0, learning_enabled=True, recal_active=False, fireplace=True)
    assert got == {lx.REASON_FIREPLACE}
    assert not lx.blocks_fits(got)
    assert lx.row_field(got) == ["fireplace"]


# ================================================================================ Tier A: coordinator + engine


def _config(**extra: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "climate_entity": "climate.test_thermostat",
        "comfort_heat": 68.0,
        "comfort_cool": 74.0,
        "setback_heat": 62.0,
        "setback_cool": 80.0,
        "sleep_heat": 66.0,
        "sleep_cool": 72.0,
        "sleep_time": "23:30",
        "wake_time": "06:30",
        "initial_thermostat_mode": "heat",
        "fan_mode": "hvac_fan",
        "fan_min_runtime_per_hour": 0,
        "thermostat_hvac_modes": ["off", "heat", "cool"],
        "thermostat_fan_modes": ["auto", "on"],
        "fireplace_entity": SIGNAL,
        "fireplace_room_sensor": ROOM,
        # Issue #1892: these tests cover the #1545 hold, which is now a per-zone option (default off); the option off is
        # covered in tests/test_fireplace_heat_hold_option_1892.py
        "fireplace_heat_hold": True,
    }
    cfg.update(extra)
    return {k: v for k, v in cfg.items() if v is not None}


class Fire:
    """One zone's evening, driven event by event (times in minutes after 17:30)."""

    def __init__(self, *, day: str = "heat", signal: str | None = SIGNAL, **cfg: Any) -> None:
        config = _config(**cfg)
        self.signal_entity = config.get("fireplace_entity")
        scenario = {
            "name": "fireplace_1545_unit",
            "config": config,
            "use_coordinator": True,
            "skip_startup_coalesce": True,
            "events": [{"time": self.iso(-2), "type": "temp_update", "indoor_f": 68.0}],
        }
        self.s = make_session(scenario, engine="fakehass", use_coordinator=True)
        self.coord = self.s.coordinator
        self.engine = self.s.engine
        self.hass = self.s.fake_hass
        self.hall(-1, 68.0)
        if "fireplace_room_sensor" in config:
            self.room(-1, 67.5)
        if self.signal_entity:
            self.set_signal(-1, "off")
        cool = day == "cool"
        self.feed(
            0,
            type="classification",
            day_type="warm" if cool else "cold",
            hvac_mode="cool" if cool else "heat",
            windows_recommended=False,
            today_high=88.0 if cool else 48.0,
            today_low=66.0 if cool else 36.0,
            tomorrow_high=88.0 if cool else 48.0,
            tomorrow_low=66.0 if cool else 36.0,
        )

    @staticmethod
    def iso(minutes: float) -> str:
        return _at(minutes).replace(tzinfo=None).isoformat(timespec="seconds")

    def feed(self, minutes: float, **event: Any) -> None:
        self.s.advance_to(_at(minutes))
        self.s.feed({"time": self.iso(minutes), **event})

    def go(self, minutes: float) -> None:
        self.s.advance_to(_at(minutes))

    def hall(self, minutes: float, f: float) -> None:
        self.feed(minutes, type="temp_update", indoor_f=f, outdoor_f=40.0)

    def room(self, minutes: float, value: float, unit: str = "°F") -> None:
        self.feed(minutes, type="remote_sensor_report", entity=ROOM, value_f=value, unit=unit)

    def set_signal(self, minutes: float, state: str, entity: str | None = None) -> None:
        self.feed(minutes, type="external_entity_state_change", entity=entity or self.signal_entity, state=state)

    def calls(self, domain: str | None = None, service: str | None = None, since: float = -999) -> list[dict]:
        return [
            c
            for c in self.hass.action_log
            if (domain is None or c.get("domain") == domain)
            and (service is None or c.get("service") == service)
            and c.get("ts") is not None
            and c["ts"] >= _at(since)
        ]

    def setpoints(self, since: float) -> list[float]:
        return [float(c["data"]["temperature"]) for c in self.calls("climate", "set_temperature", since)]

    def fan_modes(self, since: float = -999) -> list[str]:
        return [c["data"]["fan_mode"] for c in self.calls("climate", "set_fan_mode", since)]

    def notices(self, since: float = -999) -> list[str]:
        return [
            c["data"]["message"]
            for c in self.calls("notify", None, since)
            if c.get("service") != "send_email" and "fireplace" in c["data"].get("title", "").lower()
        ]

    def events(self, kind: str) -> list[dict]:
        return [p for k, p, _ts in self.s.event_log if k == kind]

    def thermostat_attrs(self) -> dict:
        return dict(self.hass.states.get("climate.test_thermostat").attributes)

    def close(self) -> None:
        self.s.close()


@pytest.fixture
def fires():
    made: list[Fire] = []

    def make(**kw: Any) -> Fire:
        f = Fire(**kw)
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


def test_fire_holds_heating_at_the_away_temperature_and_the_band_returns_when_it_ends(fires):
    f = fires()
    assert f.setpoints(0)[-1] == 68.0
    f.set_signal(30, "on")
    assert f.setpoints(30) == [62.0]
    hold = f.coord.target_band.current_hold()
    assert hold is not None and hold.fireplace and hold.band.floor == 62.0 and hold.bank is None
    payload = f.coord.target_band.current_hold_payload()
    assert payload["kind"] == "fireplace" and payload["heat"] == 62.0 and "fireplace" in payload["text"]
    status = f.coord.status.automation_status()
    assert status.code == "fireplace_hold" and "62" in str(status)
    assert f.events("fireplace_on")
    f.set_signal(90, "off")
    assert f.setpoints(90) == [68.0]
    assert not f.coord.target_band.current_hold().fireplace and f.coord.target_band.current_hold_payload() is None
    assert f.events("fireplace_off")


def test_cooling_is_locked_while_the_fire_burns(fires):
    f = fires(day="cool")
    f.set_signal(30, "on")
    cap = f.engine._zone_capability()
    assert not cap.cool.available and cap.cool.reason == zc.REASON_FIREPLACE
    assert f.engine._zone_bank_allowed("cool") is False
    f.set_signal(60, "off")
    assert f.engine._zone_capability().cool.available


def test_climate_advisor_fan_starts_are_refused_and_its_own_fan_session_is_stopped(fires):
    f = fires()
    f.set_signal(30, "on")
    assert f.engine.fan_owner.fan_start_runtime_refusal() == "fireplace on"
    f.engine.fan_owner.deactivate = AsyncMock()
    f.engine.natural_vent.exit_nat_vent = AsyncMock()
    f.engine.fan_owner.active, f.engine.natural_vent.active, f.engine.fan_owner.override_active = True, False, False
    assert run_coro(f.engine.fan_owner.stop_for_fireplace()) is True
    f.engine.fan_owner.deactivate.assert_awaited_once()
    f.engine.natural_vent.active = True
    assert run_coro(f.engine.fan_owner.stop_for_fireplace()) is True
    f.engine.natural_vent.exit_nat_vent.assert_awaited_once()
    # owner ruling 2026-11-13: an occupant's whole-house fan is stopped too (the safety enforcer does it) ...
    f.engine.whf_safety.request_check = MagicMock()
    f.engine.fan_owner.override_active, f.engine.fan_owner.override_is_hvac_fan = True, False
    assert run_coro(f.engine.fan_owner.stop_for_fireplace()) is True
    f.engine.whf_safety.request_check.assert_called_with("fireplace_on")
    # ... while the occupant's own thermostat blower is left alone
    f.engine.fan_owner.override_is_hvac_fan = True
    assert run_coro(f.engine.fan_owner.stop_for_fireplace()) is False


def _whf_notices(f: Fire, since: float = -999) -> list[str]:
    return [
        c["data"]["message"]
        for c in f.calls("notify", None, since)
        if c.get("service") != "send_email" and "whole-house fan" in c["data"]["message"]
    ]


def test_an_occupant_whole_house_fan_is_stopped_at_fire_start_and_every_time_during_the_fire(fires):
    f = fires(fan_mode="whole_house_fan", fan_entity="fan.whf", fan_state_feedback=True)
    f.feed(5, type="external_fan_state_change", entity="fan.whf", state="off")
    f.feed(28, type="external_fan_state_change", entity="fan.whf", state="on")  # the occupant's own fan
    f.go(29)
    assert f.engine.fan_owner.override_active and not f.calls("fan", "turn_off")
    f.set_signal(30, "on")
    f.go(31)
    assert len(f.calls("fan", "turn_off", since=30)) == 1
    assert len(_whf_notices(f, since=30)) == 1 and "fireplace" in _whf_notices(f, since=30)[0]
    assert not f.engine.fan_owner.override_active  # no manual override (nor its grace) is held during the fire
    f.feed(32, type="external_fan_state_change", entity="fan.whf", state="off")  # the stop lands
    f.feed(40, type="external_fan_state_change", entity="fan.whf", state="on")  # pressed again during the fire
    f.go(41)
    assert len(f.calls("fan", "turn_off", since=40)) == 1
    assert len(_whf_notices(f, since=40)) == 1
    assert not f.engine.fan_owner.override_active
    f.feed(42, type="external_fan_state_change", entity="fan.whf", state="off")
    f.go(50)
    assert f.calls("climate", "set_hvac_mode", since=30)[-1]["data"]["hvac_mode"] == "heat"  # the hold heats again
    f.set_signal(60, "off")
    f.feed(70, type="external_fan_state_change", entity="fan.whf", state="on")  # the fire is out: theirs again
    f.go(71)
    assert not f.calls("fan", "turn_off", since=60) and f.engine.fan_owner.override_active


def test_the_blower_spreads_the_fires_heat_with_hysteresis(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(35, 70.5)  # 2.5 F over the hall: not yet
    assert f.fan_modes() == []
    f.room(40, 71.2)  # 3.2 F: on
    assert f.fan_modes() == ["on"] and f.coord.fireplace._session.blower_on
    assert f.engine._fireplace_circulating is True
    assert f.coord.fan.hvac_status() == "running (fireplace)"
    assert f.events("fireplace_circulation_started")[0]["gap_f"] == pytest.approx(3.2)
    f.room(45, 68.8)  # 0.8 F but inside the 10-minute dwell
    assert f.fan_modes() == ["on"]
    f.room(51, 68.9)
    assert f.fan_modes() == ["on", "auto"] and not f.coord.fireplace._session.blower_on
    f.room(70, 72.0)
    assert f.fan_modes() == ["on", "auto", "on"]
    f.set_signal(80, "off")  # the fire ends: the blower goes back off with it
    assert f.fan_modes() == ["on", "auto", "on", "auto"]
    assert not f.engine._fireplace_circulating


def test_whole_house_fan_zone_circulates_with_the_thermostat_blower_never_the_whole_house_fan(fires):
    f = fires(fan_mode="whole_house_fan", fan_entity="fan.whf")
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"]
    assert not f.calls("fan", "turn_on", since=30)
    assert not [c for c in f.calls("switch", since=30) if c["data"].get("entity_id") == "fan.whf"]


@pytest.mark.parametrize(
    "cfg",
    [{"fireplace_room_sensor": None}, {"heating_system": "radiators"}],
    ids=["no_room_sensor", "radiators"],
)
def test_no_circulation_without_a_room_sensor_or_forced_air(fires, cfg):
    f = fires(**cfg)
    f.set_signal(30, "on")
    if "fireplace_room_sensor" not in cfg:
        f.room(40, 75.0)
    f.go(60)
    assert f.fan_modes() == []
    assert f.setpoints(30) == [62.0]  # the hold still applies


def test_the_occupant_taking_the_blower_hands_it_over_until_the_fire_ends(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"]
    attrs = f.thermostat_attrs()
    attrs["fan_mode"] = "auto"  # turned back to auto at the thermostat, 4 minutes later
    f.s.advance_to(_at(44))
    f.hass.states.async_set("climate.test_thermostat", f.hass.states.get("climate.test_thermostat").state, attrs)
    f.room(45, 72.5)
    assert f.coord.fireplace._session.blower_declined and f.events("fireplace_circulation_released")
    f.room(80, 73.0)
    assert f.fan_modes() == ["on"]  # left alone
    f.set_signal(90, "off")
    assert not f.coord.fireplace._session.blower_declined


def test_learning_is_masked_for_the_fire_and_its_tail(fires):
    f = fires()
    assert "fireplace" not in f.coord.learning_pause.exclusion()
    f.set_signal(30, "on")
    assert "fireplace" in f.coord.learning_pause.exclusion()
    assert f.coord.chart.learn_excl() == ["fireplace"]
    f.room(60, 75.0)
    f.set_signal(90, "off")
    assert "fireplace" in f.coord.learning_pause.exclusion()  # the room is still 7 F over the hall
    f.room(150, 68.9)
    assert "fireplace" not in f.coord.learning_pause.exclusion()


def test_without_a_room_sensor_the_tail_lasts_four_hours(fires):
    f = fires(fireplace_room_sensor=None)
    f.set_signal(30, "on")
    f.set_signal(60, "off")
    f.go(60 + 239)
    assert "fireplace" in f.coord.learning_pause.exclusion()
    f.go(60 + 241)
    assert "fireplace" not in f.coord.learning_pause.exclusion()


def test_heat_notices_read_the_fire_room(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(35, 74.2)
    assert len(f.notices()) == 1 and "top of your comfort range" in f.notices()[0]
    assert "in the fireplace room" in f.notices()[0]
    f.room(40, 77.3)
    assert len(f.notices()) == 2 and "above your comfort range" in f.notices()[1]
    f.room(70, 78.5)
    assert len(f.notices()) == 2  # within the hour
    f.room(101, 78.6)
    assert len(f.notices()) == 3 and "still rising" in f.notices()[2]
    f.room(105, 85.4)
    assert any("very hot" in n for n in f.notices(105))
    f.room(140, 85.6)
    assert sum("very hot" in n for n in f.notices()) == 1  # said once per fire (Issue #1897, owner)
    f.room(150, 84.2)
    f.room(185, 84.3)
    f.room(190, 90.5)
    assert sum("very hot" in n for n in f.notices()) == 2  # again only when clearly hotter


def test_heat_notices_read_the_main_sensor_without_a_room_sensor(fires):
    f = fires(fireplace_room_sensor=None)
    f.set_signal(30, "on")
    f.hall(40, 74.5)
    f.go(46)  # the main sensor is read by the 5-minute tick
    assert len(f.notices()) == 1 and "in the house" in f.notices()[0]


def test_celsius_zone_uses_the_celsius_thresholds(fires):
    f = fires(temp_unit="celsius")
    f.set_signal(30, "on")
    f.room(35, 23.4, unit="°C")  # 74.1 F: at the ceiling
    assert len(f.notices()) == 1
    f.room(40, 24.9, unit="°C")  # 76.8 F: 1.5 C over (under 3 F)
    assert len(f.notices()) == 2 and "above your comfort range" in f.notices()[1]


def test_a_helper_left_on_is_turned_off_after_six_hours(fires):
    f = fires(fireplace_entity=HELPER, fireplace_room_sensor=None)
    f.set_signal(30, "on")
    f.go(30 + 355)
    assert not f.calls("input_boolean", "turn_off")
    f.go(30 + 366)
    off = f.calls("input_boolean", "turn_off")
    assert len(off) == 1 and off[0]["data"]["entity_id"] == HELPER
    assert any("6 hours" in n for n in f.notices())
    assert f.events("fireplace_turned_off")[0]["why"] == "auto_off"
    f.go(30 + 500)
    assert len(f.calls("input_boolean", "turn_off")) == 1  # once


def test_a_switch_signal_is_never_turned_off_by_the_six_hour_rule(fires):
    f = fires(fireplace_room_sensor=None)
    f.set_signal(30, "on")
    f.go(30 + 400)
    assert not f.calls("switch", "turn_off")


def test_an_unavailable_signal_keeps_the_lockout_and_tells_the_household(fires):
    f = fires()
    f.set_signal(30, "on")
    f.set_signal(40, "unavailable")
    assert f.engine._fireplace_lock is True and "fireplace" in f.coord.learning_pause.exclusion()
    assert f.coord.target_band.current_hold().fireplace
    f.go(50)  # the 5-minute tick after the 5-minute grace
    lost = [n for n in f.notices() if "can't read the fireplace signal" in n]
    assert len(lost) == 1 and "still burning" in lost[0]
    f.go(90)
    assert len([n for n in f.notices() if "can't read" in n]) == 1
    assert f.coord.fireplace.status()["signal_unavailable"] is True
    f.set_signal(95, "off")
    assert not f.engine._fireplace_lock


def _leave(f: Fire, minutes: float) -> None:
    f.feed(minutes, type="external_entity_state_change", entity="input_boolean.home", state="off")
    f.go(minutes + 10)


@pytest.mark.parametrize(
    ("signal", "off_when_away", "expect_off"),
    [(SIGNAL, None, True), (SIGNAL, False, False), ("binary_sensor.fireplace", None, False), (HELPER, None, True)],
    ids=["switch_default_on", "option_off", "binary_sensor", "helper"],
)
def test_everyone_leaving_turns_the_fireplace_off(fires, signal, off_when_away, expect_off):
    f = fires(fireplace_entity=signal, fireplace_off_when_away=off_when_away, home_toggle_entity="input_boolean.home")
    f.feed(1, type="external_entity_state_change", entity="input_boolean.home", state="on")
    f.go(10)
    f.set_signal(30, "on")
    _leave(f, 40)
    domain = signal.split(".")[0]
    sent = [c for c in f.calls(domain, "turn_off") if c["data"].get("entity_id") == signal]
    assert bool(sent) is expect_off
    assert any("Everyone left" in n for n in f.notices()) is expect_off


def test_restart_mid_fire_rebuilds_the_hold_the_blower_and_the_mask_exactly(fires, tmp_path):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 77.5)  # blower on, margin notice sent
    assert f.fan_modes() == ["on"] and len(f.notices()) == 1
    before = f.coord.fireplace._session.to_state()
    run_coro(f.coord._async_save_state())
    saved = Path(f.hass.config.config_dir)
    state_files = [p for p in saved.rglob("*.json") if "fireplace" in p.read_text(errors="ignore")]
    assert state_files, "the fireplace session is saved with the zone's state"
    cfg = dict(f.coord.config)
    co, fh, _sch, _ev = build_headless_coordinator(
        config=cfg, climate_state="heat", start_time=_at(41), config_dir=str(saved), skip_startup_coalesce=True
    )
    try:
        session = co.fireplace._session
        kept = ("active", "on_since", "blower_on", "blower_changed_at", "alert_level", "alert_temp_f", "alert_at")
        after = session.to_state()
        assert {k: after[k] for k in kept} == {k: before[k] for k in kept}  # signal and room not loaded yet
        assert co.automation_engine._fireplace_lock is True and co.automation_engine._fireplace_circulating is True
        assert "fireplace" in co.learning_pause.exclusion()
        assert co.automation_engine.fireplace_hold_active()
        assert co.automation_engine.fan_owner.fan_start_runtime_refusal() == "fireplace on"
        with _sch.installed():
            fh.states.async_set(SIGNAL, "on", {})
            fh.states.async_set(ROOM, "77.6", {"unit_of_measurement": "\u00b0F"})
            _sch.advance_to(_at(42))
        assert session.active and session.blower_on and session.signal_lost_since is None
        notices = [c for c in fh.action_log if c.get("domain") == "notify" and "fireplace" in str(c["data"]).lower()]
        assert notices == []  # nothing is announced again after the restart
    finally:
        del co, fh


def test_restored_state_from_before_the_feature_has_no_fireplace(tmp_path):
    co, _fh, _sch, _ev = build_headless_coordinator(config=_config(fireplace_entity=None), skip_startup_coalesce=True)
    assert co.fireplace._session == fp.FireplaceSession()
    assert co.fireplace.status() is None and not co.automation_engine._fireplace_lock
    assert "fireplace" not in co.learning_pause.exclusion()
    assert _fireplace_line(co) == "  fireplace: none configured"


def test_two_zones_keep_their_fireplaces_apart():
    zones, hass, scheduler = build_headless_multi_zone(
        configs=[
            {"climate_entity": "climate.zone_a", "fireplace_entity": SIGNAL},
            {"climate_entity": "climate.zone_b"},
        ]
    )
    a, b = zones["zone_0"]["coordinator"], zones["zone_1"]["coordinator"]
    for z in zones.values():  # the harness's ConfigEntry stub has no entry tasks: run them as plain tasks
        z["entry"].async_create_task = lambda hass, coro, name=None: hass.async_create_task(coro)
    with scheduler.installed():
        hass.states.async_set(SIGNAL, "on", {})
        scheduler.advance_to(scheduler.now() + timedelta(seconds=5))
        assert a.fireplace._session.active and a.automation_engine._fireplace_lock
        assert not b.fireplace._session.active and not b.automation_engine._fireplace_lock
        assert "fireplace" in a.learning_pause.exclusion() and "fireplace" not in b.learning_pause.exclusion()
        assert b.fireplace.status() is None


def test_status_api_ai_and_activity_surfaces(fires):
    f = fires()
    assert "fireplace: off" in _fireplace_line(f.coord)
    f.set_signal(30, "on")
    f.room(40, 72.0)
    st = f.coord.fireplace.status()
    assert st["on"] and st["hold"] and st["circulating"] and st["learning_masked"]
    line = _fireplace_line(f.coord)
    assert "heating held at the Away range" in line and "blower circulating" in line
    from custom_components.climate_advisor import api

    assert api._fireplace_payload(f.coord) == st
    names = {
        "fireplace_on",
        "fireplace_off",
        "fireplace_turned_off",
        "fireplace_circulation_started",
        "fireplace_circulation_stopped",
        "fireplace_circulation_released",
    }
    assert names <= set(EVENT_RENDERERS) and names <= _NO_DEDUP
    for name in names:
        label, _detail = EVENT_RENDERERS[name]({"why": "away_off", "sent": True, "fan_stopped": True}, "fahrenheit")
        assert str(label)
    f.set_signal(60, "off")
    assert f.coord.fireplace.status()["on"] is False


def test_no_fireplace_configured_changes_nothing(fires):
    f = fires(fireplace_entity=None, fireplace_room_sensor=None)
    assert f.coord.fireplace.status() is None
    f.feed(30, type="external_entity_state_change", entity=SIGNAL, state="on")
    assert not f.engine._fireplace_lock and f.setpoints(30) == []


def test_dst_nights_count_real_time_for_the_helper_turn_off_and_the_blower_dwell():
    """Issue #1244 / #1545: on a DST night the 6-hour helper rule and the blower dwell count real elapsed time.

    Wall-clock subtraction of two local times is an hour off across the change: the helper would stay on 7 real hours
    on the autumn night, and the blower could change again 5 real minutes after the last change in spring.
    """
    from zoneinfo import ZoneInfo

    la = ZoneInfo("America/Los_Angeles")
    # Autumn (2026-11-01, 02:00 PDT -> 01:00 PST): lit 00:30 PDT, 6 real hours later is 05:30 PST (5 wall hours).
    s = fp.FireplaceSession()
    s.start(datetime(2026, 11, 1, 0, 30, tzinfo=la))
    assert not s.auto_off_due("input_boolean", datetime(2026, 11, 1, 4, 45, tzinfo=la))  # 5 h 15 min real
    assert s.auto_off_due("input_boolean", datetime(2026, 11, 1, 5, 30, tzinfo=la))  # 6 h real
    # Spring (2026-03-08, 02:00 PST -> 03:00 PDT): the blower changed at 01:55 PST; 03:00 PDT is 5 real minutes later.
    changed = datetime(2026, 3, 8, 1, 55, tzinfo=la)
    assert fp.circulation_next(False, 5.0, now=datetime(2026, 3, 8, 3, 0, tzinfo=la), changed_at=changed) is False
    assert fp.circulation_next(False, 5.0, now=datetime(2026, 3, 8, 3, 5, tzinfo=la), changed_at=changed) is True


def test_a_naive_clock_never_raises_and_errs_on_the_safe_side():
    naive = T0.replace(tzinfo=None)
    assert fp.circulation_next(False, 5.0, now=naive, changed_at=T0) is True  # the change is not held
    s = fp.FireplaceSession()
    s.start(T0)
    s.note_signal(None, T0)
    assert not s.signal_lost_due(naive)
    assert not s.auto_off_due("input_boolean", naive)
    s.alert_level, s.alert_temp_f, s.alert_at = 2, 77.0, T0
    assert not s._rising_due(80.0, naive)
    s.alert_temp_f = None
    assert not s._rising_due(80.0, T0)
    s.extreme_at, s.extreme_temp_f = T0, 86.0
    assert s._step_extreme(86.0, "fahrenheit", naive) == []
    assert not s.set_blower(False, T0) and s.set_blower(True, T0) and not s.set_blower(True, T0)
    s.stop(T0)
    assert s.masks_learning(naive, room_f=None, main_f=None, has_room_sensor=False)  # keeps masking


# ============================================================================== review round (gates, safety, retries)


def test_no_pre_heat_or_pre_cool_bank_while_the_fire_burns(fires):
    f = fires()
    assert f.engine._zone_bank_allowed(zc.FAMILY_HEAT) is True
    f.set_signal(30, "on")
    assert f.engine._zone_bank_allowed(zc.FAMILY_HEAT) is False  # the hold owns heating
    assert f.engine._zone_bank_allowed(zc.FAMILY_COOL) is False
    f.set_signal(60, "off")
    assert f.engine._zone_bank_allowed(zc.FAMILY_HEAT) is True


def test_activate_fan_itself_refuses_a_start_while_the_fire_burns(fires):
    from custom_components.climate_advisor.automation import FanCommandResult

    f = fires(fan_mode="whole_house_fan", fan_entity="fan.whf", fan_state_feedback=True)
    f.feed(5, type="external_fan_state_change", entity="fan.whf", state="off")
    f.set_signal(30, "on")
    assert run_coro(f.engine.fan_owner.activate(reason="test start")) is FanCommandResult.SUPPRESSED
    assert not f.calls("fan", "turn_on", since=30)


def test_fire_start_ends_climate_advisors_fan_session(fires):
    f = fires()
    f.engine.fan_owner.stop_for_fireplace = AsyncMock(return_value=True)
    f.set_signal(30, "on")
    f.engine.fan_owner.stop_for_fireplace.assert_awaited_once()
    assert f.events("fireplace_on")[0]["fan_stopped"] is True


def test_the_fan_reconcile_leaves_the_fireplace_circulation_alone(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"]
    f.go(45)  # past the fresh-command window: the reconcile would judge the running blower
    run_coro(
        f.engine.fan_owner.reconcile(
            indoor=68.0, outdoor=40.0, thermostat_fan_running=True, any_sensor_open=False, trigger="test"
        )
    )
    assert f.fan_modes() == ["on"] and f.engine._fireplace_circulating
    assert not f.engine.fan_owner.active  # not adopted as a Climate Advisor fan session (its backstop would end it)


def _thermostat(f: Fire, minutes: float, state: str, fan_mode: str | None = None) -> None:
    attrs: dict[str, Any] = {}
    if state != "unavailable":
        attrs = {"fan_modes": ["auto", "on"], "fan_mode": fan_mode or "auto", "hvac_modes": ["off", "heat", "cool"]}
    f.feed(
        minutes, type="external_entity_state_change", entity="climate.test_thermostat", state=state, attributes=attrs
    )


def test_a_blower_off_that_cannot_be_sent_is_kept_and_sent_when_the_thermostat_is_back(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"]
    _thermostat(f, 50, "unavailable")  # the cloud thermostat drops out ...
    f.set_signal(55, "off")  # ... and the fire goes out meanwhile
    session = f.coord.fireplace._session
    assert f.fan_modes() == ["on"] and session.blower_off_pending and not session.blower_on
    assert session.to_state()["blower_off_pending"] is True  # survives a restart
    _thermostat(f, 70, "heat", fan_mode="on")  # back, still circulating: the owed off goes out at once
    assert f.fan_modes() == ["on", "auto"]
    f.go(80)
    assert f.fan_modes() == ["on", "auto"] and not session.blower_off_pending  # settled


def test_a_blower_off_owed_is_dropped_when_the_blower_already_reads_off(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    _thermostat(f, 50, "unavailable")
    f.set_signal(55, "off")
    _thermostat(f, 70, "heat", fan_mode="auto")
    assert f.fan_modes() == ["on"] and not f.coord.fireplace._session.blower_off_pending


def test_restart_after_the_fire_went_out_while_home_assistant_was_down(fires):
    """Reviewer probe: restart mid-fire, the fire went out while HA was down, the thermostat loads late."""
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    run_coro(f.coord._async_save_state())
    saved = str(Path(f.hass.config.config_dir))
    co, fh, sch, _ev = build_headless_coordinator(
        config=dict(f.coord.config),
        climate_state="heat",
        start_time=_at(120),
        config_dir=saved,
        skip_startup_coalesce=True,
    )
    try:
        thermostat = "climate.test_thermostat"
        with sch.installed():
            fh.states.async_set(thermostat, "unavailable", {})
            fh.states.async_set(SIGNAL, "off", {})
            sch.advance_to(_at(121))
            session = co.fireplace._session
            assert not session.active and session.blower_off_pending
            fh.states.async_set(thermostat, "heat", {"fan_modes": ["auto", "on"], "fan_mode": "on"})
            sch.advance_to(_at(135))
        sent = [c["data"]["fan_mode"] for c in fh.action_log if c.get("service") == "set_fan_mode"]
        assert sent == ["auto"] and not session.blower_off_pending
    finally:
        del co, fh


def test_clearing_the_fireplace_in_settings_while_circulating_turns_the_blower_off(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.coord.fireplace._session.blower_on
    run_coro(f.coord._async_save_state())
    saved = str(Path(f.hass.config.config_dir))
    cfg = dict(f.coord.config)
    cfg.pop("fireplace_entity")
    co, fh, sch, _ev = build_headless_coordinator(
        config=cfg, climate_state="heat", start_time=_at(41), config_dir=saved, skip_startup_coalesce=True
    )
    try:
        session = co.fireplace._session
        assert not session.active and not session.blower_on and session.blower_off_pending
        assert not co.automation_engine._fireplace_lock
        with sch.installed():
            fh.states.async_set("climate.test_thermostat", "heat", {"fan_modes": ["auto", "on"], "fan_mode": "on"})
            sch.advance_to(_at(55))
        sent = [c["data"]["fan_mode"] for c in fh.action_log if c.get("service") == "set_fan_mode"]
        assert sent == ["auto"] and not session.blower_off_pending
    finally:
        del co, fh


def test_comfort_kept_promise_excuses_the_fireplace_hold():
    from custom_components.climate_advisor.invariant_watchdog import PromiseConfig, check_p7_comfort_kept
    from custom_components.climate_advisor.promise_journal import PromiseJournal, Reading

    cfg = PromiseConfig.from_config({"comfort_heat": 68, "comfort_cool": 76})

    def hits(hold: bool | None) -> list:
        j = PromiseJournal()
        for m in range(5, 161, 5):  # held at the Away floor 62 F, the room at 64 F: 4 F under the home floor
            j.record_reading(
                Reading(
                    ts=_at(m),
                    hvac_mode="heat",
                    hvac_action="idle",
                    indoor_f=64.0,
                    outdoor_f=30.0,
                    forecast_high_f=40.0,
                    setpoint_f=62.0,
                    occupancy="home",
                    fireplace_hold=hold,
                )
            )
        return check_p7_comfort_kept(j.window(_at(160)), cfg)

    assert hits(True) == []
    assert len(hits(False)) == 1 and len(hits(None)) == 1  # the control: the same hours without a fire are a miss


def test_the_promise_reading_carries_the_fireplace_hold(fires):
    f = fires()
    assert f.coord.watch._reading_now(_at(20)).fireplace_hold is False
    f.set_signal(30, "on")
    assert f.coord.watch._reading_now(_at(31)).fireplace_hold is True


def test_two_zones_sharing_one_signal_send_one_turn_off_and_one_notice():
    zones, hass, scheduler = build_headless_multi_zone(
        configs=[
            {"climate_entity": "climate.zone_a", "fireplace_entity": HELPER},
            {"climate_entity": "climate.zone_b", "fireplace_entity": HELPER},
        ]
    )
    for z in zones.values():
        z["entry"].async_create_task = lambda hass, coro, name=None: hass.async_create_task(coro)
    a, b = zones["zone_0"]["coordinator"], zones["zone_1"]["coordinator"]
    with scheduler.installed():
        hass.states.async_set(HELPER, "on", {})
        scheduler.advance_to(scheduler.now() + timedelta(seconds=5))
        assert a.fireplace._session.active and b.fireplace._session.active
        for co in (a, b):  # everyone leaves: both zones see it
            run_coro(co.fireplace.everyone_left())
    offs = [c for c in hass.action_log if c.get("domain") == "input_boolean" and c.get("service") == "turn_off"]
    notes = [
        c
        for c in hass.action_log
        if c.get("domain") == "notify" and c.get("service") != "send_email" and "fireplace" in str(c["data"]).lower()
    ]
    assert len(offs) == 1 and len(notes) == 1


def test_two_zones_sharing_one_signal_send_one_signal_lost_notice():
    zones, hass, scheduler = build_headless_multi_zone(
        configs=[
            {"climate_entity": "climate.zone_a", "fireplace_entity": SIGNAL},
            {"climate_entity": "climate.zone_b", "fireplace_entity": SIGNAL},
        ]
    )
    for z in zones.values():
        z["entry"].async_create_task = lambda hass, coro, name=None: hass.async_create_task(coro)
    a, b = zones["zone_0"]["coordinator"], zones["zone_1"]["coordinator"]
    with scheduler.installed():
        hass.states.async_set(SIGNAL, "on", {})
        scheduler.advance_to(scheduler.now() + timedelta(seconds=5))
        hass.states.async_set(SIGNAL, "unavailable", {})
        scheduler.advance_to(scheduler.now() + timedelta(minutes=6))
        for co in (a, b):  # both zones reach the 5-minute mark
            run_coro(co.fireplace._async_update("test"))
        assert a.fireplace._session.signal_lost_notified and b.fireplace._session.signal_lost_notified
    lost = [
        c
        for c in hass.action_log
        if c.get("domain") == "notify" and c.get("service") != "send_email" and "read the fireplace" in str(c["data"])
    ]
    assert len(lost) == 1


def test_observe_only_logs_a_pending_blower_off_once(fires, caplog):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"]
    f.engine.dry_run = True  # observe-only from here
    with caplog.at_level("INFO"):
        f.set_signal(55, "off")
        session = f.coord.fireplace._session
        assert session.blower_off_pending
        for m in range(60, 180, 5):  # many steps while the off stays owed
            run_coro(f.coord.fireplace._async_update("tick"))
            f.go(m)
    dry = [r for r in caplog.records if "[DRY RUN] Would set the blower" in r.getMessage()]
    assert session.blower_off_pending and len(dry) == 1


def test_whf_safety_decision_stops_a_running_whole_house_fan_while_a_fire_burns():
    from custom_components.climate_advisor.whf_safety_decision import (
        WhfSafetyAction,
        WhfSafetyInputs,
        decide_whf_safety,
    )

    def decide(**kw: Any) -> WhfSafetyAction:
        base: dict[str, Any] = {
            "fan_mode": "whole_house_fan",
            "fan_on": True,
            "fan_believed_on": True,
            "fan_on_for_s": 60.0,
            "sensors": (),
            "sealed_confirmed": False,
            "thermostat_mode": "heat",
            "occupant_fan_on_at": None,
            "occupant_hvac_on_at": None,
            "whf_owns_hvac": False,
        }
        base.update(kw)
        return decide_whf_safety(WhfSafetyInputs(**base)).action

    assert decide(fireplace_on=True) is WhfSafetyAction.STOP_FIREPLACE
    assert decide(fireplace_on=True, occupant_fan_on_at=_at(0)) is WhfSafetyAction.STOP_FIREPLACE  # theirs too
    assert decide(fireplace_on=True, fan_on_for_s=3.0) is WhfSafetyAction.DEFER  # the 10 s settle
    assert decide(fireplace_on=True, fan_on=False) is WhfSafetyAction.NONE
    assert decide(fireplace_on=True, fan_mode="hvac_fan") is WhfSafetyAction.NONE
    assert decide(fireplace_on=False) is WhfSafetyAction.NONE  # the control: no fire, no stop


def test_activity_and_ai_say_the_held_temperature_and_name_the_whole_house_fan_only_where_there_is_one(fires):
    from custom_components.climate_advisor import i18n

    render = EVENT_RENDERERS["fireplace_on"]
    home = i18n.render_en(render({"held_f": 62.0, "whf": False, "fan_stopped": False}, "fahrenheit")[0])
    assert "62" in home and "held" in home and "whole-house" not in home
    away = i18n.render_en(render({"held_f": None, "whf": True, "fan_stopped": False}, "fahrenheit")[0])
    assert "held" not in away and "nobody home" in away and "whole-house fan" in away
    f = fires()
    f.set_signal(30, "on")
    assert f.events("fireplace_on")[0]["held_f"] == pytest.approx(62.0) and f.events("fireplace_on")[0]["whf"] is False
    line = _fireplace_line(f.coord)
    assert "62" in line and "whole-house" not in line


# ================================================================== merge with #1838 (remote main sensor steering)


def test_a_remote_main_sensor_never_lifts_the_fire_hold_above_the_away_temperature():
    """Issue #1838 x #1545: the remote-sensor loop stands down while the fire hold is on (the hold is a ceiling)."""
    from tests.test_remote_main_sensor_1838 import REMOTE_CFG, Zone

    z = Zone(
        config={**REMOTE_CFG, "setback_heat": 62.0, "setback_cool": 80.0, "fireplace_heat_hold": True}, room_f=59.0
    )  # main sensor reads cold
    z.engine.set_fireplace_state(lock=True, circulating=False)
    assert z.engine.fireplace_hold_active()
    gate, reason = z.engine.steering._remote_offset_gate_and_reason()
    assert reason == "fireplace" and gate.name == "CLOSED"
    z.write(62.0)  # the fire hold: heating at the Away temperature
    for _ in range(6):
        z.check()
        z.advance(900)
    assert z.sp() and max(z.sp()) <= 62.0, z.sp()
    assert not z.engine.steering._remote_offset_applied_f  # no offset in force (None or 0)
    z.engine.set_fireplace_state(lock=False, circulating=False)  # the control: no fire, the loop steers again
    z.write(68.0)
    z.check()
    assert max(z.sp()) > 68.0


def test_fireplace_status_reports_temperatures_in_the_display_unit(fires):
    f = fires(temp_unit="celsius")
    f.set_signal(30, "on")
    f.room(40, 71.6)  # 22 C
    st = f.coord.fireplace.status()
    assert st["unit"] == "celsius" and st["room"] == pytest.approx(22.0, abs=0.1)
    assert st["held"] == pytest.approx((62.0 - 32) / 1.8, abs=0.1)  # the Away floor, 16.7 C
    assert "held_f" not in st and "room_f" not in st
    assert "16.7°C" in _fireplace_line(f.coord)


# ------------------------------------------------------------------------- removal, unreadable signal, display guards


def test_removing_the_fireplace_mid_fire_ends_the_hold_and_turns_the_blower_off(fires):

    f = fires()
    f.set_signal(30, "on")
    f.room(40, 71.2)
    assert f.coord.fireplace._session.blower_on and f.fan_modes() == ["on"]
    f.coord.config.pop("fireplace_entity")  # removed in the options while the fire burns
    run_coro(f.coord.fireplace._step("options"))
    session = f.coord.fireplace._session
    assert not session.active and not session.blower_on
    assert f.fan_modes() == ["on", "auto"] and not f.engine._fireplace_lock


def test_a_listener_refresh_without_a_fireplace_clears_a_left_over_session(fires):
    f = fires()
    f.set_signal(30, "on")
    assert f.engine._fireplace_lock
    f.coord.config.pop("fireplace_entity")
    f.coord.config.pop("fireplace_room_sensor")
    run_coro(f.coord.fireplace.async_start())
    assert not f.coord.fireplace._session.active and not f.engine._fireplace_lock


def test_an_unloaded_zone_no_longer_follows_the_signal(fires):
    f = fires()
    f.coord.fireplace.stop()
    f.set_signal(30, "on")
    assert not f.coord.fireplace.burning and not f.engine._fireplace_lock
    f.coord.fireplace.stop()  # a second call is harmless


def test_a_blower_left_on_after_the_fire_is_turned_off_at_the_next_step(fires):

    f = fires()
    f.go(30)
    f.coord.fireplace._session.blower_on = True  # e.g. restored on, the fire already out
    run_coro(f.coord.fireplace._step("tick"))
    assert f.fan_modes() == ["auto"] and not f.coord.fireplace._session.blower_on


def test_leaving_with_an_unreadable_signal_sends_no_turn_off_and_a_failure_is_only_logged(fires, caplog):

    f = fires(home_toggle_entity="input_boolean.home")
    f.set_signal(30, "on")
    f.set_signal(35, "unavailable")  # the lockout stays; the switch cannot be read
    run_coro(f.coord.fireplace.everyone_left())
    assert f.calls("switch", "turn_off") == []

    async def boom(why):
        raise RuntimeError("service gone")

    f.set_signal(40, "on")
    f.coord.fireplace._turn_off = boom
    with caplog.at_level("WARNING"):
        run_coro(f.coord.fireplace.everyone_left())  # does not raise
    assert any("Fireplace turn-off on leaving failed" in r.getMessage() for r in caplog.records)


def test_the_chart_draws_the_schedule_band_without_a_classification_or_when_the_hold_cannot_be_read(fires, monkeypatch):
    f = fires()
    f.set_signal(30, "on")
    now = _at(31)
    band = [{"ts": now.replace(minute=0).isoformat(), "lower": 68.0, "upper": 74.0}]
    drawn = f.coord.fireplace.chart_band(band, now)
    assert drawn != band  # the fire hold is drawn for the hour in force
    classification = f.coord._current_classification
    f.coord._current_classification = None
    assert f.coord.fireplace.chart_band(band, now) is band
    f.coord._current_classification = classification

    def boom(*a, **k):
        raise RuntimeError("band")

    monkeypatch.setattr(f.engine, "_resolved_comfort_band", boom)
    assert f.coord.fireplace.chart_band(band, now) is band


def test_status_says_the_fire_burns_in_an_empty_house_when_the_fireplace_stays_on(fires):
    f = fires(fireplace_off_when_away=False, home_toggle_entity="input_boolean.home")
    f.feed(1, type="external_entity_state_change", entity="input_boolean.home", state="on")
    f.go(10)
    f.set_signal(30, "on")
    assert f.coord.status.automation_status().code == "fireplace_hold"
    _leave(f, 40)
    assert f.coord.fireplace._session.active
    assert f.coord.status.automation_status().code == "fireplace_away"


# ------------------------------------------------------------------------------- security review (wave 3) M1 and M2


def _turn_offs(hass, entity: str) -> list[dict]:
    return [c for c in hass.action_log if c.get("service") == "turn_off" and c["data"].get("entity_id") == entity]


def test_an_observe_only_zone_sharing_the_signal_never_stops_the_live_zone_turning_it_off():
    zones, hass, scheduler = build_headless_multi_zone(
        configs=[
            {"climate_entity": "climate.zone_a", "fireplace_entity": SIGNAL},
            {"climate_entity": "climate.zone_b", "fireplace_entity": SIGNAL},
        ]
    )
    observing, live = zones["zone_0"]["coordinator"], zones["zone_1"]["coordinator"]
    observing.automation_engine.dry_run = True
    with scheduler.installed():
        hass.states.async_set(SIGNAL, "on", {})
        assert run_coro(observing.fireplace._turn_off("away_off")) is False  # observe-only: nothing sent
        assert run_coro(live.fireplace._turn_off("away_off")) is True, "the observe-only zone took the turn-off"
        assert len(_turn_offs(hass, SIGNAL)) == 1
        assert run_coro(observing.fireplace._turn_off("away_off")) is False  # stands aside once the live zone sent it


@pytest.mark.parametrize(
    ("signal", "own", "other"),
    [
        ("input_boolean.home", {"home_toggle_entity": "input_boolean.home"}, {}),
        ("switch.whf", {"fan_mode": "whole_house_fan", "fan_entity": "switch.whf"}, {}),
        ("switch.attic_fan", {}, {"fan_mode": "whole_house_fan", "fan_entity": "switch.attic_fan"}),
    ],
    ids=["own_home_toggle", "own_whole_house_fan", "other_zones_whole_house_fan"],
)
def test_a_fireplace_signal_that_is_a_control_entity_is_never_turned_off(signal, own, other):
    zones, hass, scheduler = build_headless_multi_zone(
        configs=[
            {"climate_entity": "climate.zone_a", "fireplace_entity": signal, **own},
            {"climate_entity": "climate.zone_b", **other},
        ]
    )
    coord = zones["zone_0"]["coordinator"]
    with scheduler.installed():
        hass.states.async_set(signal, "on", {})
        before = len(_turn_offs(hass, signal))  # (a fan as the signal: the fire's own whole-house-fan stop may run)
        assert run_coro(coord.fireplace._turn_off("auto_off")) is False
    assert len(_turn_offs(hass, signal)) == before
