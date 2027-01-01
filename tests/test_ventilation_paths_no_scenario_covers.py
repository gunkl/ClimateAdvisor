"""Natural-ventilation paths that neither a simulator scenario nor an older test runs, pinned as they are today.

Written before this code moved out of the engine. Each test drives a whole engine through one of its public checks and
looks at what the house notices: the commands sent, the timers armed, the state kept and the events recorded.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.i18n import Msg, render_en
from custom_components.climate_advisor.nat_vent_lifecycle import NatVentLifecycleState

MAIN, SECOND, FAN = "climate.main", "climate.second", "switch.attic_fan"
NOON = datetime(2026, 7, 15, 14, 0, tzinfo=UTC)
FAN_ON, FAN_OFF = (FAN, "turn_on"), (FAN, "turn_off")
HVAC_OFF, HVAC_COOL = (MAIN, "off"), (MAIN, "cool")


class House:
    """A real engine with a clock, thermostats and a fan that obey, its timers, its commands and its events."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, mode: str = "cool", **config: Any) -> None:
        self.now = NOON
        self.window = True
        self.timers: list[tuple[float, Any]] = []
        self.sent: list[tuple[str, str]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.states = {
            MAIN: self._thermostat(mode),
            FAN: SimpleNamespace(state="off", attributes={}, last_changed=self.now),
        }
        monkeypatch.setattr(dt_util, "now", lambda *_a: self.now)
        monkeypatch.setattr(dt_util, "utcnow", lambda: self.now)
        monkeypatch.setattr(dt_util, "parse_datetime", datetime.fromisoformat)
        for name, module in list(sys.modules.items()):  # wherever the package arms a timer
            if name.startswith("custom_components.climate_advisor.") and hasattr(module, "async_call_later"):
                monkeypatch.setattr(module, "async_call_later", self._later)
        hass = MagicMock()
        hass.states.get = self.states.get
        hass.services.async_call = AsyncMock(side_effect=self._call)
        hass.async_create_task = lambda coro, *_a, **_k: asyncio.get_running_loop().create_task(coro)
        base = {"comfort_heat": 68, "comfort_cool": 76, "setback_heat": 60, "setback_cool": 82}
        self.engine = AutomationEngine(
            hass=hass,
            climate_entity=MAIN,
            weather_entity="weather.home",
            door_window_sensors=["binary_sensor.window"],
            notify_service="notify.notify",
            config=base | {"fan_mode": "whole_house_fan", "fan_entity": FAN} | config,
        )
        self.engine._emit_event_callback = lambda name, payload: self.events.append((name, payload))
        self.engine._sensor_check_callback = lambda: self.window
        self.engine._sensor_debounce_pending_callback = lambda: False

    @staticmethod
    def _thermostat(mode: str, **attributes: Any) -> SimpleNamespace:
        shown = {"hvac_modes": ["off", "heat", "cool"], "fan_modes": ["auto", "on"], "fan_mode": "auto"}
        return SimpleNamespace(state=mode, attributes=shown | attributes)

    def _later(self, _hass: Any, delay: float, fn: Any) -> Any:
        timer = (delay, fn)
        self.timers.append(timer)
        return lambda: self.timers.remove(timer) if timer in self.timers else None

    async def _call(self, domain: str, service: str, data: dict[str, Any], **_kw: Any) -> None:
        entity = data.get("entity_id")
        if entity not in self.states:
            return
        if service == "set_hvac_mode":
            self.states[entity].state = data["hvac_mode"]
            self.sent.append((entity, data["hvac_mode"]))
        elif service in ("turn_on", "turn_off"):
            self.states[entity] = SimpleNamespace(state=service[5:], attributes={}, last_changed=self.now)
            self.sent.append((entity, service))
        else:
            self.sent.append((entity, service))

    def run(self, coro: Any) -> Any:
        async def go() -> Any:
            out = await coro
            for _ in range(3):
                await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))
            return out

        return asyncio.run(go())

    def weather(self, *, indoor: float | None = None, outdoor: float, minutes: float = 0) -> None:
        self.now += timedelta(minutes=minutes)
        if indoor is not None:
            self.states[MAIN].attributes["current_temperature"] = indoor
        self.engine._last_outdoor_temp = outdoor

    def check(self) -> None:
        self.run(self.engine.natural_vent.check_natural_vent_conditions())

    def quick_check(self) -> None:
        indoor = self.states[MAIN].attributes["current_temperature"]
        self.run(self.engine.natural_vent.nat_vent_temperature_check(indoor, outdoor=self.engine._last_outdoor_temp))

    def fan_check(self) -> None:
        indoor = self.states[MAIN].attributes["current_temperature"]
        self.run(
            self.engine.natural_vent.fan_thermostat_check(
                indoor=indoor, outdoor=self.engine._last_outdoor_temp, trigger="t"
            )
        )

    def ventilating(self, *, minutes: float = 10) -> None:
        """A session that started a while ago in the ordinary way; its commands and events are forgotten."""
        self.weather(indoor=75.0, outdoor=65.0)
        self.check()
        assert self.engine.natural_vent.active and self.sent == [HVAC_OFF, FAN_ON]
        self.now += timedelta(minutes=minutes)
        self.forget()

    def forget(self) -> None:
        self.sent.clear()
        self.events.clear()
        self.timers.clear()

    def payloads(self, name: str) -> list[dict[str, Any]]:
        return [p for n, p in self.events if n == name]


def _past_the_peak(house: House) -> None:
    """Outdoor equals indoor to a degree on an afternoon that has cooled a lot: only a soft start is allowed."""
    house.engine.inputs.today_peak = 90.0
    house.engine.inputs.today_sample_count = 5
    house.weather(indoor=77.0, outdoor=76.5)


def _pause(house: House) -> None:
    house.engine._paused_by_door = True
    house.engine._paused_entity = "binary_sensor.window"
    house.engine._paused_since = house.now
    house.engine._pre_pause_mode = "cool"


def _occupant_sets_heat(house: House) -> None:
    house.engine._manual_override_active = True
    house.engine._manual_override_mode = "heat"
    house.states[MAIN].state = "heat"
    house.sent.clear()


def _text(value: Any) -> str:
    return render_en(value.msg if hasattr(value, "msg") else value) if not isinstance(value, str) else str(value)


SOFT_ROW = {
    "outdoor": 76.5,
    "indoor": 77.0,
    "outdoor_today_peak": 90.0,
    "comfort_heat": 71.0,  # the restart floor: a fan does not start just above the comfort floor
    "decline_margin_f": 1.0,
}

# ---- the half-hourly check: soft start


def test_an_open_window_soft_starts_the_fan_once_the_afternoon_cools(monkeypatch):
    house = House(monkeypatch)
    _past_the_peak(house)
    house.check()
    assert house.sent == [HVAC_OFF, FAN_ON]
    assert house.engine.natural_vent.nat_vent_lifecycle_state is NatVentLifecycleState.ACTIVE_SOFT_START
    assert house.payloads("nat_vent_soft_start_entered") == [SOFT_ROW]


def test_a_refused_soft_start_records_no_session(monkeypatch):
    house = House(monkeypatch)
    _past_the_peak(house)
    house.engine._fireplace_lock = True
    house.check()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is False


def test_observe_only_records_no_soft_start(monkeypatch):
    house = House(monkeypatch)
    _past_the_peak(house)
    house.engine.dry_run = True
    house.check()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is False


def test_a_soft_start_keeps_a_recorded_pause(monkeypatch):
    house = House(monkeypatch, mode="off")
    _pause(house)
    house.engine._paused_with_hvac_already_off = True  # nothing was running when the window opened
    _past_the_peak(house)
    house.check()
    assert house.engine.natural_vent.active is True and house.engine.is_paused_by_door is True


def test_a_soft_start_ends_the_window_pause_and_says_so(monkeypatch):
    house = House(monkeypatch, mode="off")
    _pause(house)
    _past_the_peak(house)
    house.check()
    assert house.sent == [HVAC_OFF, FAN_ON]
    assert house.engine.natural_vent.nat_vent_lifecycle_state is NatVentLifecycleState.ACTIVE_SOFT_START
    assert house.engine.is_paused_by_door is False
    assert (house.engine._paused_entity, house.engine._paused_since) == (None, None)
    assert house.payloads("nat_vent_reactivated_while_paused") == [{"outdoor": 76.5, "indoor": 77.0, "threshold": 79.0}]
    assert house.payloads("nat_vent_soft_start_entered") == [SOFT_ROW]


def test_a_refused_soft_start_keeps_the_window_pause(monkeypatch):
    house = House(monkeypatch, mode="off")
    _pause(house)
    _past_the_peak(house)
    house.engine._fireplace_lock = True
    house.check()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is False and house.engine.is_paused_by_door is True


@pytest.mark.parametrize(("indoor", "outdoor"), [(75.0, 65.0), (77.0, 76.5)], ids=["cool outside", "soft start"])
def test_a_pause_kept_by_a_dark_sensor_does_not_start_the_fan(monkeypatch, indoor, outdoor):
    house = House(monkeypatch, mode="off")
    _pause(house)
    _past_the_peak(house)
    house.weather(indoor=indoor, outdoor=outdoor)
    house.engine._sensor_open_settled_callback = lambda: False
    house.check()
    assert house.sent == [] and house.events == []
    assert house.engine.is_paused_by_door is True and house.engine.natural_vent.active is False
    house.engine._sensor_open_settled_callback = lambda: True
    house.check()
    assert house.sent == [HVAC_OFF, FAN_ON]


# ---- a session ends


CHECKS = pytest.mark.parametrize("check", ["check", "quick_check"])


@pytest.mark.parametrize(
    ("check", "source"),
    [("check", {}), ("quick_check", {"source": "temp_check"}), ("fan_check", {"source": "fan_thermostat_check"})],
)
def test_the_occupants_heat_ends_the_session_and_stays(monkeypatch, check, source):
    house = House(monkeypatch)
    house.ventilating(minutes=1)  # sooner than the fan may normally be switched again
    _occupant_sets_heat(house)
    getattr(house, check)()
    assert house.sent == [FAN_OFF]
    assert house.states[MAIN].state == "heat"
    assert house.engine.natural_vent.active is False
    ((name, row),) = house.events
    assert name == "nat_vent_manual_override_exit"
    assert row.pop("fan_device") and row.pop("fan_mode_change")
    assert row == {"indoor_temp": 75.0, "override_mode": "heat"} | source


def _too_warm_while_away(house: House, check: str) -> None:
    house.engine._occupancy_mode = "away"
    house.weather(indoor=76.0, outdoor=65.0)
    getattr(house, check)()
    assert house.sent == [] and house.engine.natural_vent.active is True, "one warm reading is not enough"
    house.weather(indoor=76.0, outdoor=65.0, minutes=2)


def _starts_again_only_after_the_wait(house: House) -> None:
    """Twenty minutes here, so that the five minutes between two switches of a fan are over long before."""
    house.weather(indoor=75.0, outdoor=65.0, minutes=10)
    house.forget()
    house.check()
    assert house.sent == [] and house.engine.natural_vent.active is False
    house.weather(indoor=75.0, outdoor=65.0, minutes=11)
    house.check()
    assert house.engine.natural_vent.active is True


@CHECKS
def test_away_too_warm_with_the_window_open_pauses(monkeypatch, check):
    house = House(monkeypatch, nat_vent_reactivation_lockout_s=1200)
    house.ventilating()
    _too_warm_while_away(house, check)
    getattr(house, check)()
    assert house.sent == [FAN_OFF]
    assert house.states[MAIN].state == "off"
    assert house.engine.natural_vent.active is False and house.engine.is_paused_by_door is True
    (row,) = house.payloads("nat_vent_away_ceiling_exit")
    assert (row["indoor"], row["comfort_cool"]) == (76.0, 76.0)
    assert row.get("source") == ("temp_check" if check == "quick_check" else None)
    _starts_again_only_after_the_wait(house)


def _blower_session(house: House) -> None:
    house.weather(indoor=75.0, outdoor=65.0)
    house.check()
    assert house.engine.natural_vent.active is True
    house.window = False


@CHECKS
def test_away_too_warm_with_the_window_shut_waits_for_the_five_minute_rule(monkeypatch, check):
    house = House(monkeypatch, fan_mode="hvac_fan", nat_vent_reactivation_lockout_s=1200)
    _blower_session(house)
    house.forget()
    house.engine.heat_or_cool._comfort_mode_family = "heating"
    _too_warm_while_away(house, check)
    getattr(house, check)()
    (row,) = house.payloads("nat_vent_away_ceiling_exit")
    assert _text(row["fan_mode_change"]).startswith("deferred")
    assert house.engine.natural_vent.active is True, "the blower still runs, so the session goes on"
    getattr(house, check)()
    assert len(house.payloads("nat_vent_away_ceiling_exit")) == 1, "a repeat is not reported again"
    house.weather(indoor=76.0, outdoor=65.0, minutes=5)
    getattr(house, check)()
    assert (MAIN, "set_fan_mode") in house.sent
    assert house.engine.natural_vent.active is False
    assert "fan_mode_change" not in house.payloads("nat_vent_away_ceiling_exit")[1]
    assert house.engine.heat_or_cool._comfort_mode_family == "cooling"
    house.window = True
    _starts_again_only_after_the_wait(house)


@CHECKS
def test_observe_only_keeps_the_session_when_too_warm_while_away(monkeypatch, check):
    house = House(monkeypatch, fan_mode="hvac_fan")
    _blower_session(house)
    house.now += timedelta(minutes=10)
    house.forget()
    house.engine.dry_run = True
    _too_warm_while_away(house, check)
    getattr(house, check)()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is True


def test_observe_only_keeps_the_session_when_the_occupant_sets_heat(monkeypatch):
    house = House(monkeypatch)
    house.ventilating()
    _occupant_sets_heat(house)
    house.engine.dry_run = True
    house.quick_check()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is True


# ---- a timed press of the fan's remote


def test_a_timed_fan_press_is_not_cut_short(monkeypatch):
    house = House(monkeypatch)
    house.ventilating()
    house.engine.fan_owner.override_active = True
    house.engine.fan_owner.remote_timer_hours = 4
    house.weather(indoor=66.0, outdoor=80.0)
    house.fan_check()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is True


# ---- observe-only: a stop that is not sent ends nothing


def test_observe_only_with_the_window_open_keeps_the_session(monkeypatch):
    house = House(monkeypatch)
    house.ventilating()
    house.engine.dry_run = True
    house.weather(indoor=75.0, outdoor=80.0)
    house.fan_check()
    assert house.sent == [] and house.events == [] and house.timers == []
    assert house.engine.natural_vent.active is True and house.engine.is_paused_by_door is False


def test_observe_only_with_the_window_shut_asks_again_every_five_minutes(monkeypatch):
    house = House(monkeypatch)
    house.ventilating()
    house.engine.dry_run = True
    house.window = False
    house.quick_check()
    assert house.sent == [] and house.engine.natural_vent.active is True
    ((delay, retry),) = house.timers
    assert delay == 300.0
    house.engine.dry_run = False
    house.now += timedelta(minutes=5)
    house.forget()

    async def due() -> None:
        retry(house.now)

    house.run(due())
    assert house.sent == [FAN_OFF, HVAC_COOL]
    assert house.engine.natural_vent.active is False


def test_observe_only_records_no_pause_over_a_running_thermostat(monkeypatch):
    house = House(monkeypatch)
    house.ventilating()
    house.weather(indoor=71.0, outdoor=65.0, minutes=5)
    house.quick_check()
    assert house.sent == [FAN_OFF] and house.engine.natural_vent.active is True, "the fan rests, the session goes on"
    house.states[MAIN].state = "cool"
    house.engine.dry_run = True
    house.forget()
    house.weather(indoor=71.0, outdoor=80.0)
    house.fan_check()
    assert house.sent == [] and house.states[MAIN].state == "cool"
    assert house.engine.natural_vent.active is False and house.engine.is_paused_by_door is False


def test_observe_only_keeps_the_session_over_the_occupants_change(monkeypatch):
    house = House(monkeypatch)
    house.ventilating()
    house.engine._manual_override_active = True
    house.engine._manual_override_mode = "off"
    house.engine.dry_run = True
    house.weather(indoor=75.0, outdoor=80.0)
    house.fan_check()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is True


# ---- a cool night: the session starts with the fan at rest


def _cool_night(house: House, *, indoor: float = 67.1) -> None:
    house.engine.config |= {"sleep_heat": 66.0, "sleep_cool": 74.0, "sleep_time": "22:00", "wake_time": "07:00"}
    house.now = NOON.replace(hour=23, minute=30)
    house.weather(indoor=indoor, outdoor=57.0)


def test_on_a_cool_night_the_session_starts_and_the_fan_waits(monkeypatch):
    house = House(monkeypatch)
    _cool_night(house)
    house.check()
    assert house.sent == [HVAC_OFF]
    assert house.engine.natural_vent.active is True
    (row,) = house.payloads("sensor_opened")
    assert row["fan_starts_at"] == 68.0


@pytest.mark.parametrize("why", ["fireplace", "observe only", "shut down"])
def test_a_night_start_the_fan_could_not_make_is_not_recorded(monkeypatch, why):
    house = House(monkeypatch)
    _cool_night(house)
    if why == "fireplace":
        house.engine._fireplace_lock = True
    elif why == "observe only":
        house.engine.dry_run = True
    else:
        house.engine.cleanup()
    house.check()
    assert house.sent == [] and house.events == []
    assert house.engine.natural_vent.active is False


def test_a_night_start_takes_over_a_fan_that_already_runs(monkeypatch):
    house = House(monkeypatch)
    _cool_night(house)
    house.engine.fan_owner.active = True
    house.states[FAN].state = "on"
    house.check()
    assert house.sent == []
    assert house.engine.natural_vent.active is True
    (row,) = house.payloads("sensor_opened")
    assert "fan_starts_at" not in row


# ---- what may veto a start


def _broken(*_a: Any) -> bool:
    raise RuntimeError("no advice today")


@pytest.mark.parametrize(("advice", "sent"), [(lambda _now: True, [HVAC_OFF]), (_broken, [HVAC_OFF, FAN_ON])])
def test_the_bedtime_advice_stops_a_start_only_when_it_can_answer(monkeypatch, advice, sent):
    house = House(monkeypatch)
    _cool_night(house, indoor=70.0)
    house.engine.set_bedtime_advice_provider(advice)
    house.run(house.engine.handle_door_window_open("binary_sensor.window"))
    assert house.sent == sent
    assert house.engine.natural_vent.active is (FAN_ON in sent)
    assert house.engine.is_paused_by_door is (FAN_ON not in sent)


def test_an_outdoor_air_entity_that_cannot_be_read_does_not_stop_a_start(monkeypatch):
    house = House(monkeypatch, outdoor_air_block_entity="binary_sensor.smoke")
    known = house.engine.hass.states.get

    def read(entity: str) -> Any:
        if entity == "binary_sensor.smoke":
            raise RuntimeError("not ready")
        return known(entity)

    house.engine.hass.states.get = read
    house.weather(indoor=75.0, outdoor=65.0)
    house.check()
    assert house.sent == [HVAC_OFF, FAN_ON]


def test_a_damaged_heating_record_is_left_out(monkeypatch):
    house = House(monkeypatch)
    hour_ago, half_ago = ((house.now - timedelta(minutes=m)).isoformat() for m in (60, 30))
    house.engine.radiator._heating_runs = [["damaged", half_ago], [hour_ago, "damaged"], [hour_ago, half_ago]]
    assert house.engine.radiator.heating_minutes_in_window(house.now) == 30.0


@pytest.mark.parametrize(("second", "named"), [("cooling", True), ("idle", False)])
def test_a_second_thermostat_that_cools_is_named_as_a_reason_not_to_ventilate(monkeypatch, caplog, second, named):
    house = House(monkeypatch, mode="off")
    house.engine._source_router = SimpleNamespace(lead=MAIN, main=MAIN, second=SECOND, sources=(MAIN, SECOND))
    house.states[SECOND] = house._thermostat("cool", hvac_action=second)
    house.window = False
    house.weather(indoor=75.0, outdoor=65.0)
    with caplog.at_level("INFO"):
        house.check()
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Nat-vent evaluation skipped")]
    assert ("hvac_calling" in line) is named
    assert house.sent == []


@pytest.mark.parametrize(("reads_open", "told"), [(False, True), (True, False)], ids=["dark sensor", "open window"])
def test_a_window_pause_is_announced_unless_the_fan_takes_over(monkeypatch, reads_open, told):
    house = House(monkeypatch)
    house.weather(indoor=75.0, outdoor=65.0)
    house.engine._sensor_open_settled_callback = lambda: reads_open
    house.engine._notify = AsyncMock()
    house.run(house.engine.async_sync_after_planned_window_exit())
    assert house.sent == [HVAC_OFF] and house.engine.is_paused_by_door is True
    assert house.engine._notify.await_count == int(told)


# ---- a fan that runs without a ventilation session


def test_a_whole_house_fan_cycle_stops_at_the_comfort_floor(monkeypatch):
    house = House(monkeypatch)
    house.weather(indoor=68.0, outdoor=60.0)
    house.engine.fan_owner.active = True
    house.states[FAN].state = "on"
    house.fan_check()
    assert house.sent == [FAN_OFF, HVAC_OFF]
    (row,) = house.payloads("fan_deactivated")
    assert row["fan_mode"] == "whole_house_fan" and "68" in _text(row["reason"])
    assert house.payloads("nat_vent_comfort_floor_exit") == []


# ---- the indoor temperature cannot be read


@pytest.mark.parametrize("session", ["nat_vent", "none"])
def test_an_unreadable_indoor_temperature_never_stops_the_occupants_fan(monkeypatch, session):
    house = House(monkeypatch)
    house.engine.fan_owner.active = True
    house.engine.fan_owner.override_active = True
    house.engine.natural_vent.active = session == "nat_vent"
    for _ in range(9):
        house.run(house.engine.fan_limits.indoor_blind_check(None))
        house.now += timedelta(minutes=5)
    (row,) = house.payloads("fan_blind_started")
    assert (row["session"], row["will_stop"], row["stop_at"]) == ("override", False, None)
    assert house.sent == []
    house.engine.fan_owner.active = house.engine.natural_vent.active = False
    assert house.engine.fan_limits.indoor_blind_info is None, "nothing runs, so there is nothing to show"


@pytest.mark.parametrize(
    ("looks", "then", "minutes", "at_least", "when"),
    [(1, 40, 0, True, "short"), (3, 40, 10, True, "at_least"), (3, 5, 15, False, "about")],
)
def test_the_length_of_an_outage_is_reported_as_far_as_it_was_seen(monkeypatch, looks, then, minutes, at_least, when):
    house = House(monkeypatch)
    house.ventilating()
    told: list[Any] = []

    async def tell(message: Any, _title: Any, _kind: str, **_kw: Any) -> None:
        told.append(message)

    house.engine._notify = tell
    for look in range(looks):
        house.now += timedelta(minutes=5 if look else 0)
        house.run(house.engine.fan_limits.indoor_blind_check(None))
    house.now += timedelta(minutes=then)

    async def reads_again() -> None:
        house.engine.fan_limits.note_indoor_available(74.0)

    house.run(reads_again())
    (row,) = house.payloads("fan_blind_recovered")
    assert (row["minutes_blind"], row["lower_bound"], row["stopped"], row["fan_running"]) == (
        minutes,
        at_least,
        False,
        True,
    )
    assert isinstance(told[-1], Msg)
    assert told[-1].params["when"] == when


def test_observe_only_does_not_claim_to_have_stopped_a_blind_fan(monkeypatch):
    house = House(monkeypatch)
    house.ventilating()
    told: list[Any] = []

    async def tell(_message: Any, title: Any, _kind: str, **_kw: Any) -> None:
        told.append(title.key)

    house.engine._notify = tell
    house.engine.dry_run = True
    for _ in range(8):
        house.run(house.engine.fan_limits.indoor_blind_check(None))
        house.now += timedelta(minutes=5)
    assert house.sent == [] and house.payloads("fan_blind_stopped") == []
    assert told == ["notify.title.blind_alert"]
    assert house.engine.natural_vent.active is True
    house.engine.dry_run = False
    house.engine._request_refresh_callback = refresh = MagicMock()
    house.run(house.engine.fan_limits.indoor_blind_check(None))
    assert house.sent == [FAN_OFF] and house.engine.natural_vent.active is False
    (row,) = house.payloads("fan_blind_stopped")
    assert row["minutes_blind"] == 40
    assert told[1:] == ["notify.title.blind_stopped"]
    assert house.engine.fan_limits.indoor_blind_info is None
    refresh.assert_called_once_with()  # the fan card drops its note at once
