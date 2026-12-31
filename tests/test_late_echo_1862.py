"""Issue #1862: Climate Advisor's own setpoint, shown after the 180 s echo window, is not a manual change.

Occupant story (#1859, ecobee3 lite): at 01:42 Climate Advisor sent the bedtime ceiling 72 F while the thermostat showed
70. HA's ecobee integration reads the cloud right after a write (the old value comes back) and then at most once per
180 s, so the thermostat first showed 72 about 4 minutes after the write. The read-back had already logged
``setpoint_rejected`` at the end of the 180 s window, and the late 72 was read as the person turning the dial: an
``override_detected``, a 30-minute manual grace, and a bedroom that drifted from 73.2 to 75.2 F.

Now the first setpoint change the thermostat reports after Climate Advisor's latest write, landing on that write's
value, is Climate Advisor's own late echo however late it is, and it ends the rejection episode (no retry over it). A
change to any other value, a newer CA write, or a value changed away and back is still the occupant's.

Real coordinator + real engine, headless, virtual clock; the thermostat's answers are delivered by hand at the delay
the test names (the harness's instant feedback is off), exactly like ``tests/test_setpoint_echo_by_value_1232.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import OWN_WRITE_ECHO_WINDOW_S
from custom_components.climate_advisor.learning import DailyRecord
from custom_components.climate_advisor.own_write_echo import OwnSetpointWrite
from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_coordinator import build_headless_coordinator
from tools.sim_harness.fake_hass import FakeEvent, FakeState
from tools.sim_harness.ha_stubs import install_ha_stubs

install_ha_stubs()

FAN_MODES = ["whole_house_fan", "hvac_fan"]
_FAN_CONFIG = {
    "whole_house_fan": {"fan_mode": "whole_house_fan", "fan_entity": "fan.whf"},
    "hvac_fan": {"fan_mode": "hvac_fan"},
}
#: #1859: the ecobee showed CA's 72 F 237 s after the write (180 s read throttle plus the next 60 s poll).
ECOBEE_ECHO_S = 237
#: (mode, thermostat before, CA's write): the reporter's cool bedtime ceiling, and the heat mirror.
SCENARIOS = {"cool": (70.0, 72.0), "heat": (70.0, 72.0)}


class _House:
    """A headless coordinator + engine; the thermostat shows ``before`` in ``mode``; classification wants ``mode``."""

    def __init__(self, fan_mode: str, mode: str = "cool", *, before: float = 70.0, attrs: dict | None = None) -> None:
        self.attrs = {
            "current_temperature": 73.0 if mode == "cool" else 68.0,
            "temperature": before,
            "hvac_action": "idle",
            "fan_mode": "auto",
            "fan_modes": ["auto", "on"],
            "hvac_modes": ["off", "heat", "cool", "heat_cool"],
            "target_temp_step": 0.5,  # the reporter's ecobee
        }
        self.attrs.update(attrs or {})
        cfg = {"comfort_heat": 64, "comfort_cool": 75, "temp_unit": "fahrenheit", **_FAN_CONFIG[fan_mode]}
        self.co, self.fh, self.sch, self.ev = build_headless_coordinator(
            config=cfg, climate_state=mode, climate_attributes=dict(self.attrs), skip_startup_coalesce=True
        )
        self.ce = self.co.config["climate_entity"]
        self.ae = self.co.automation_engine
        hot = mode == "cool"
        self.co._current_classification = DayClassification(
            day_type="hot" if hot else "cold",
            trend_direction="stable",
            trend_magnitude=0,
            today_high=90 if hot else 40,
            today_low=70 if hot else 25,
            tomorrow_high=90 if hot else 40,
            tomorrow_low=70 if hot else 25,
            hvac_mode=mode,
        )
        self.co.day_record.record = DailyRecord(date="2024-01-15", day_type="hot", trend_direction="stable")
        self.fh.services._apply_state_feedback = lambda *a, **k: None  # the test delivers every answer
        self.state = FakeState(state=mode, attributes=dict(self.attrs))
        self.fh.states.set(self.ce, self.state)
        self.mode = mode
        self.events: list[tuple[str, dict]] = []
        original = self.ae._emit_event_callback

        def record(name, data):
            self.events.append((name, data))
            if original:
                original(name, data)

        self.ae._emit_event_callback = record

    def ca_writes(self, temperature_f: float, mode: str | None = None) -> None:
        run_coro(self.ae._set_temperature(temperature_f, reason="bedtime_setback", mode=mode or self.mode))

    def wait(self, seconds: float) -> None:
        self.sch.advance_by(int(timedelta(seconds=seconds).total_seconds()))

    def thermostat_reports(self, state: str | None = None, context=None, **attrs) -> None:
        old = self.state
        new_attrs = dict(old.attributes)
        new_attrs.update(attrs)
        new = FakeState(state=state or old.state, attributes=new_attrs)
        self.fh.states.set(self.ce, new)
        self.state = new
        event = FakeEvent(
            event_type="state_changed", data={"entity_id": self.ce, "old_state": old, "new_state": new}, context=context
        )
        run_coro(self.co._async_thermostat_changed(event))

    @property
    def overrides(self) -> int:
        return self.co.day_record.record.manual_overrides

    @property
    def override_state(self) -> tuple[bool, bool, bool]:
        return (
            bool(self.ae._manual_override_active),
            bool(self.ae._override_confirm_pending),
            bool(self.ae._grace_active),
        )

    def names(self) -> list[str]:
        return [n for n, _ in self.events] + [e[0] for e in self.ev]

    def setpoint_writes(self) -> list[float]:
        return [a["data"].get("temperature") for a in self.fh.action_log if a["service"] == "set_temperature"]


def _reject_then_late_echo(house: _House, before: float, new: float) -> None:
    """#1859: CA writes ``new`` while the thermostat shows ``before``; the read-back still shows ``before`` at 10 s and
    at the end of the echo window (``setpoint_rejected``); the thermostat first shows ``new`` 237 s after the write."""
    house.ca_writes(new)
    house.wait(10)
    assert house.fh.states.get(house.ce).attributes["temperature"] == before, "precondition: not answered at 10 s"
    house.wait(OWN_WRITE_ECHO_WINDOW_S + 5 - 10)
    assert "setpoint_rejected" in house.names(), "precondition: the read-back logged the rejection (as in #1859)"
    assert house.ae._setpoint_reject_streak == 1
    house.wait(ECOBEE_ECHO_S - OWN_WRITE_ECHO_WINDOW_S - 5)
    house.thermostat_reports(temperature=new)


# --- the #1859 sequence ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fan_mode", FAN_MODES)
@pytest.mark.parametrize("mode", list(SCENARIOS))
def test_late_echo_after_a_rejection_is_not_an_override(fan_mode, mode):
    before, new = SCENARIOS[mode]
    house = _House(fan_mode, mode, before=before)
    with house.sch.installed():
        _reject_then_late_echo(house, before, new)
        assert house.overrides == 0, "CA's own late echo was counted as the occupant's change"
        assert house.override_state == (False, False, False)
        assert "override_detected" not in house.names()
        house.wait(20 * 60)  # past the 15-minute retry and the 10-minute override confirmation
        assert house.override_state == (False, False, False), "a false override started the manual grace"
        assert "grace_started" not in house.names()


@pytest.mark.parametrize("fan_mode", FAN_MODES)
@pytest.mark.parametrize("mode", list(SCENARIOS))
def test_late_echo_ends_the_rejection_and_no_retry_is_sent_over_it(fan_mode, mode):
    before, new = SCENARIOS[mode]
    house = _House(fan_mode, mode, before=before)
    with house.sch.installed():
        _reject_then_late_echo(house, before, new)
        sent = len(house.setpoint_writes())
        assert house.ae._setpoint_reject_streak == 0, "the rejection episode did not end"
        assert house.ae._setpoint_rejected_seq is None
        house.wait(20 * 60)
        assert house.setpoint_writes()[sent:] == [], "a retry/nudge was sent over the value the thermostat shows"
        assert "setpoint_nudge" not in house.names()
        # The thermostat is now holding CA's setpoint (#1397): a small drift later is still not the occupant.
        house.thermostat_reports(temperature=new + 0.5)
        assert house.overrides == 0


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_late_echo_without_a_rejection_is_not_an_override(fan_mode):
    """The echo lands after the window but before the read-back re-check judged it: no override, then confirmed."""
    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(OWN_WRITE_ECHO_WINDOW_S + 0.5)
        house.thermostat_reports(temperature=72.0)
        house.wait(20 * 60)
    assert house.overrides == 0
    assert house.override_state == (False, False, False)


# --- the occupant who really changes it is still caught -------------------------------------------------------------


@pytest.mark.parametrize("fan_mode", FAN_MODES)
@pytest.mark.parametrize("delay_s", [60, ECOBEE_ECHO_S, 3600])
def test_a_different_value_is_an_override_during_and_after_the_window(fan_mode, delay_s):
    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(delay_s)
        house.thermostat_reports(temperature=74.0)  # not what CA wrote: the occupant
    assert house.overrides == 1
    assert any(house.override_state[:2])


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_after_a_rejection_a_different_value_is_still_an_override(fan_mode):
    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(OWN_WRITE_ECHO_WINDOW_S + 5)
        assert "setpoint_rejected" in house.names()
        house.wait(52)
        house.thermostat_reports(temperature=68.0)
    assert house.overrides == 1
    assert any(house.override_state[:2])


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_a_newer_write_supersedes_the_older_value(fan_mode):
    """CA wrote 72, then 74; the thermostat first shows 72 after the window: an older value, judged as the occupant."""
    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(60)
        house.ca_writes(74.0)
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(temperature=72.0)
    assert house.overrides == 1


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_a_newer_write_late_echo_is_recognised(fan_mode):
    """CA wrote 72, then 74; the thermostat first shows 74, after the newer write's window: CA's own."""
    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(60)
        house.ca_writes(74.0)
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(temperature=74.0)
    assert house.overrides == 0


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_a_value_changed_away_and_back_is_an_override(fan_mode):
    """After CA's write the thermostat shows another value first (the occupant), then CA's value: both are theirs."""
    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(temperature=71.0)
        first = house.overrides
        house.wait(60)
        house.thermostat_reports(temperature=72.0)
    assert first == 1
    assert house.overrides == 2, "the occupant's return to CA's value was swallowed as CA's late echo"


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_after_the_echo_arrived_a_later_return_to_cas_value_is_an_override(fan_mode):
    """The late echo answers the write once: the occupant moving away and back afterwards is the occupant."""
    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(temperature=72.0)  # CA's late echo
        assert house.overrides == 0
        house.wait(60)
        house.thermostat_reports(temperature=70.0)
        house.wait(60)
        house.thermostat_reports(temperature=72.0)
    assert house.overrides == 2


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_a_signed_in_person_is_never_the_late_echo(fan_mode):
    from homeassistant.core import Context

    house = _House(fan_mode)
    with house.sch.installed():
        house.ca_writes(72.0)
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(context=Context(user_id="user-123"), temperature=72.0)
    assert house.overrides == 1


# --- dual setpoint (heat_cool) and the mode mirror ------------------------------------------------------------------


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_heat_cool_single_write_reported_late_on_a_band_edge_is_not_an_override(fan_mode):
    house = _House(fan_mode, "cool", attrs={"target_temp_low": 66.0, "target_temp_high": 76.0})
    house.state = FakeState(state="heat_cool", attributes=dict(house.state.attributes))
    house.fh.states.set(house.ce, house.state)
    with house.sch.installed():
        house.ca_writes(74.0, mode="cool")
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(target_temp_high=74.0)
    assert house.overrides == 0


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_heat_cool_band_write_echoed_late_edge_by_edge_is_not_an_override(fan_mode):
    house = _House(fan_mode, "cool", attrs={"target_temp_low": 66.0, "target_temp_high": 76.0})
    house.state = FakeState(state="heat_cool", attributes=dict(house.state.attributes))
    house.fh.states.set(house.ce, house.state)
    with house.sch.installed():
        run_coro(
            house.ae._call_climate(
                "set_temperature", {"entity_id": house.ce, "target_temp_low": 67.0, "target_temp_high": 77.0}, "band"
            )
        )
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(target_temp_low=67.0)
        house.wait(30)
        house.thermostat_reports(target_temp_high=77.0)
        assert house.overrides == 0
        house.wait(60)
        house.thermostat_reports(target_temp_high=80.0)  # the occupant
    assert house.overrides == 1


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_late_mode_echo_of_cas_last_mode_is_not_an_override(fan_mode):
    """Mode mirror (#1246): CA switches heat -> cool; the thermostat first shows cool after the window. CA's LAST
    commanded mode is never a plain mode override (compared with no time limit), so no late-echo record is needed."""
    house = _House(fan_mode, "cool", before=70.0)
    house.state = FakeState(state="heat", attributes=dict(house.state.attributes))
    house.fh.states.set(house.ce, house.state)
    with house.sch.installed():
        house.ca_writes(72.0, mode="cool")
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(state="cool", temperature=72.0)
        house.wait(20 * 60)
    assert house.overrides == 0
    assert house.override_state == (False, False, False)


@pytest.mark.parametrize("fan_mode", FAN_MODES)
def test_late_mode_only_echo_is_not_an_override(fan_mode):
    """Control for the mode mirror: the setpoint is unchanged, only the mode is shown late (passes before #1862 too)."""
    house = _House(fan_mode, "cool", before=72.0)
    house.state = FakeState(state="heat", attributes=dict(house.state.attributes))
    house.fh.states.set(house.ce, house.state)
    with house.sch.installed():
        house.ca_writes(72.0, mode="cool")
        house.wait(ECOBEE_ECHO_S)
        house.thermostat_reports(state="cool")
        house.wait(20 * 60)
    assert house.overrides == 0
    assert house.override_state == (False, False, False)


# --- the pure rule --------------------------------------------------------------------------------------------------

_T0 = datetime(2026, 12, 9, 6, 42, tzinfo=UTC)


def _w(value: float, attribute: str = "temperature", ctx: str | None = "c1") -> OwnSetpointWrite:
    return OwnSetpointWrite("climate.x", attribute, value, _T0, ctx)


def test_pure_late_echo_matches_the_latest_write_on_step_and_tolerance():
    from custom_components.climate_advisor.own_write_echo import decide_late_setpoint_echo

    kw = {"step": 0.5, "hold_tolerance": 0.5}
    assert decide_late_setpoint_echo(unanswered=[_w(72.0)], observed={"temperature": 72.0}, **kw).recognised
    assert decide_late_setpoint_echo(unanswered=[_w(72.0)], observed={"temperature": 72.4}, **kw).recognised
    assert not decide_late_setpoint_echo(unanswered=[_w(72.0)], observed={"temperature": 73.0}, **kw).recognised
    assert not decide_late_setpoint_echo(unanswered=[], observed={"temperature": 72.0}, **kw).recognised
    assert not decide_late_setpoint_echo(
        unanswered=[_w(72.0)], observed={"temperature": 72.0}, event_context_user_id="u", **kw
    ).recognised
    # a temperature write accounts for a band edge; a band write only for its own edge
    assert decide_late_setpoint_echo(unanswered=[_w(72.0)], observed={"target_temp_high": 72.0}, **kw).recognised
    band = [_w(67.0, "target_temp_low"), _w(77.0, "target_temp_high")]
    assert not decide_late_setpoint_echo(unanswered=band, observed={"target_temp_high": 67.0}, **kw).recognised
    verdict = decide_late_setpoint_echo(
        unanswered=band, observed={"target_temp_low": 67.0, "target_temp_high": 77.0}, **kw
    )
    assert verdict.recognised and verdict.reason == "late" and set(verdict.consumed) == set(band)


def test_pure_unanswered_after_change():
    from custom_components.climate_advisor.own_write_echo import unanswered_after_change

    band = (_w(67.0, "target_temp_low"), _w(77.0, "target_temp_high"))
    kw = {"step": 0.5}
    assert unanswered_after_change(band, observed={"target_temp_low": 70.0}, recognised=False, **kw) == ()
    assert unanswered_after_change(band, observed={"target_temp_low": 67.0}, recognised=True, **kw) == (band[1],)
    # an older write's in-window echo leaves the latest write waiting
    latest = (_w(72.0, ctx="new"),)
    assert unanswered_after_change(latest, observed={"temperature": 71.0}, recognised=True, **kw) == latest
    # a Context-matched echo the thermostat rounded answers its own write
    assert unanswered_after_change(latest, observed={"temperature": 73.0}, recognised=True, answered=latest, **kw) == ()


# --- the second thermostat of a two-source zone (Issue #1546) ---------------------------------------------------------


def _both_zone(sec: str = "heat"):
    from tests.test_heat_sources_1546 import _coordinator

    coord, hass, scheduler, _ = _coordinator(selection="both", main="heat", sec=sec)
    return coord, hass, scheduler


def _other_source_reports(coord, hass, scheduler, entity: str, state: str | None = None, **attrs) -> None:
    current = hass.states.get(entity)
    with scheduler.installed():
        hass.states.async_set(entity, state or current.state, {**current.attributes, **attrs})
        scheduler.advance_by(1)


def test_second_source_setpoint_echoed_late_is_not_a_manual_change():
    """Both: CA's copy of the setpoint reaches the second thermostat; it first shows it 237 s later (past the
    router's 120 s window): Climate Advisor's own, so the source is not left alone for the manual grace."""
    from tests.test_heat_sources_1546 import SECOND

    coord, hass, scheduler = _both_zone()
    engine, router = coord.automation_engine, coord.automation_engine.source_router
    assert engine.climate_entity != SECOND, "precondition: the second thermostat is not the engine's own"
    hass.services._apply_state_feedback = lambda *a, **k: None
    with scheduler.installed():
        run_coro(engine._set_temperature(72.0, reason="t", mode="heat"))
        scheduler.advance_by(ECOBEE_ECHO_S)
    assert any(a["data"].get("entity_id") == SECOND and a["data"].get("temperature") == 72.0 for a in hass.action_log)
    _other_source_reports(coord, hass, scheduler, SECOND, temperature=72.0)
    assert not router.in_grace(SECOND, scheduler.now())


def test_second_source_other_value_late_is_still_a_manual_change():
    from tests.test_heat_sources_1546 import SECOND

    coord, hass, scheduler = _both_zone()
    engine, router = coord.automation_engine, coord.automation_engine.source_router
    hass.services._apply_state_feedback = lambda *a, **k: None
    with scheduler.installed():
        run_coro(engine._set_temperature(72.0, reason="t", mode="heat"))
        scheduler.advance_by(ECOBEE_ECHO_S)
    _other_source_reports(coord, hass, scheduler, SECOND, temperature=75.0)
    assert router.in_grace(SECOND, scheduler.now())


def test_second_source_off_echoed_late_is_not_a_manual_change():
    """Main -> Second: CA turns the main source off; it first shows Off 237 s later: CA's own, no grace."""
    from tests.test_heat_sources_1546 import MAIN, _coordinator

    coord, hass, scheduler, _ = _coordinator(main="heat")
    router = coord.automation_engine.source_router
    hass.services._apply_state_feedback = lambda *a, **k: None
    with scheduler.installed():
        coord.sources.apply_heat_source("second")
        scheduler.advance_by(ECOBEE_ECHO_S)
    assert any(a["data"].get("entity_id") == MAIN and a["data"].get("hvac_mode") == "off" for a in hass.action_log)
    assert coord.automation_engine.climate_entity != MAIN, "precondition: the main source is the one not in use"
    _other_source_reports(coord, hass, scheduler, MAIN, state="off")
    assert not router.in_grace(MAIN, scheduler.now())


def test_second_source_mode_changed_away_and_back_is_a_manual_change():
    from tests.test_heat_sources_1546 import MAIN, _coordinator

    coord, hass, scheduler, _ = _coordinator(main="heat")
    router = coord.automation_engine.source_router
    hass.services._apply_state_feedback = lambda *a, **k: None
    with scheduler.installed():
        coord.sources.apply_heat_source("second")
        scheduler.advance_by(ECOBEE_ECHO_S)
    _other_source_reports(coord, hass, scheduler, MAIN, state="cool")  # the occupant
    assert router.in_grace(MAIN, scheduler.now())
    router._grace_until.clear()
    _other_source_reports(coord, hass, scheduler, MAIN, state="off")  # ...then Off by hand
    assert router.in_grace(MAIN, scheduler.now())
