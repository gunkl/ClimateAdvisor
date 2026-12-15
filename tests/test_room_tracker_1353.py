"""Issue #1353 (R3a PR 3): the room tracker, the two room sensors' values and the chart_log room readings.

Occupant view: "<room> comfort demand" says heat needed / cool needed / satisfied for each room against the zone's
band, "<room> comfort delta" says how far outside the band the room is. These tests pin the pieces without Home
Assistant: reading a room sensor (°F, °C, Kelvin, text, silent), the tracker's latch and its change-only
notifications, the entities' attributes and units, the chart_log row field (round trip, an old-format file, hourly and
daily buckets) and a seven-day simulation of a room sitting at the edge of the band, with and without a single
unavailable blip. The real-HA tier (``tests_ha/test_room_entities_1353.py``) drives the same rules through Home
Assistant itself.
"""

from __future__ import annotations

import ast
import inspect
import json
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

if "homeassistant" not in sys.modules:
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import room_tracker  # noqa: E402
from custom_components.climate_advisor import sensor as sensor_platform  # noqa: E402
from custom_components.climate_advisor.chart_log import ChartStateLog  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    ROOM_DROPOUT_GRACE_MINUTES,
    ROOM_MIN_HOLD_MINUTES,
    ROOM_STALE_MINUTES,
)
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: E402
from custom_components.climate_advisor.room_demand import (  # noqa: E402
    STATE_COOL_NEEDED,
    STATE_HEAT_NEEDED,
    STATE_SATISFIED,
    STATE_UNAVAILABLE,
    RoomLatch,
    decide_room_demand,
    latch_after,
    latch_for_decision,
)
from custom_components.climate_advisor.room_tracker import (  # noqa: E402
    RoomDemandTracker,
    RoomReading,
    read_room_temp_f,
    read_room_temps_f,
    room_id_of_unique_id,
    room_unique_id,
)
from custom_components.climate_advisor.temperature import state_last_seen  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
BAND = {"heat": 70.0, "cool": 75.0, "context": "comfort", "provisional": False}
ROOM = {"id": "a" * 32, "name": "Office", "sensor": "sensor.office_temperature"}


def _state(value, *, unit: str | None = "°F", seen: datetime = NOW):
    attributes = {} if unit is None else {"unit_of_measurement": unit}
    return SimpleNamespace(state=str(value), attributes=attributes, last_reported=seen, last_updated=seen)


class _States:
    def __init__(self, states: dict) -> None:
        self.states = states  # by reference: a test changes the dict to move the world

    def get(self, entity_id):
        return self.states.get(entity_id)


# ---------------------------------------------------------------------------
# Reading a room sensor
# ---------------------------------------------------------------------------


class TestReadRoomTemp:
    def test_fahrenheit_reading_is_passed_through(self):
        assert read_room_temp_f(_state(71.4), "fahrenheit") == (71.4, None)

    def test_celsius_reading_becomes_fahrenheit_whatever_the_zone_unit(self):
        value, reason = read_room_temp_f(_state(20.0, unit="°C"), "fahrenheit")
        assert reason is None and value == pytest.approx(68.0)

    def test_sensor_unit_wins_over_the_zone_unit_both_ways(self):
        assert read_room_temp_f(_state(68.0, unit="°F"), "celsius")[0] == pytest.approx(68.0)

    def test_kelvin_reading(self):
        value, reason = read_room_temp_f(_state(293.15, unit="K"), "fahrenheit")
        assert reason is None and value == pytest.approx(68.0)

    def test_no_unit_attribute_uses_the_zone_unit(self):
        assert read_room_temp_f(_state(20.0, unit=None), "celsius")[0] == pytest.approx(68.0)
        assert read_room_temp_f(_state(20.0, unit="%"), "celsius")[0] == pytest.approx(68.0)

    @pytest.mark.parametrize(
        ("raw", "reason"),
        [("unavailable", "unavailable"), ("unknown", "unavailable"), ("v1.2.3", "non_numeric"), ("nan", "non_finite")],
    )
    def test_unreadable_states(self, raw, reason):
        assert read_room_temp_f(_state(raw), "fahrenheit") == (None, reason)

    def test_missing_entity(self):
        assert read_room_temp_f(None, "fahrenheit") == (None, "entity_missing")

    def test_kelvin_unreadable_stays_unreadable(self):
        assert read_room_temp_f(_state("unavailable", unit="K"), "fahrenheit") == (None, "unavailable")


class TestLastSeen:
    def test_last_reported_wins_so_a_steady_sensor_stays_fresh(self):
        old, recent = NOW - timedelta(hours=9), NOW - timedelta(minutes=2)
        state = SimpleNamespace(last_reported=recent, last_updated=old)
        assert state_last_seen(state) == recent

    def test_falls_back_to_last_updated_then_none(self):
        assert state_last_seen(SimpleNamespace(last_reported=None, last_updated=NOW)) == NOW
        assert state_last_seen(SimpleNamespace(last_updated="yesterday")) is None
        assert state_last_seen(None) is None


class TestChartReadings:
    def test_readings_by_room_id_rounded_with_none_for_unreadable_and_stale(self):
        rooms = [
            {"id": "r1", "sensor": "sensor.a"},
            {"id": "r2", "sensor": "sensor.b"},
            {"id": "r3", "sensor": "sensor.c"},
            {"id": "r4", "sensor": "sensor.gone"},
            {"id": "r5"},
        ]
        hass = SimpleNamespace(
            states=_States(
                {
                    "sensor.a": _state(70.456),
                    "sensor.b": _state("unavailable"),
                    "sensor.c": _state(71.0, seen=NOW - timedelta(minutes=ROOM_STALE_MINUTES + 1)),
                }
            )
        )
        assert read_room_temps_f(hass, rooms, "fahrenheit", NOW) == {
            "r1": 70.46,
            "r2": None,
            "r3": None,
            "r4": None,
            "r5": None,
        }

    def test_exactly_the_stale_limit_is_still_fresh(self):
        hass = SimpleNamespace(
            states=_States({"sensor.c": _state(71.0, seen=NOW - timedelta(minutes=ROOM_STALE_MINUTES))})
        )
        assert read_room_temps_f(hass, [{"id": "r3", "sensor": "sensor.c"}], "fahrenheit", NOW) == {"r3": 71.0}


# ---------------------------------------------------------------------------
# Unique ids and stale-entity cleanup
# ---------------------------------------------------------------------------


class TestUniqueIds:
    def test_round_trip(self):
        for kind in room_tracker.ROOM_ENTITY_KINDS:
            unique_id = room_unique_id("entry1", "abc123", kind)
            assert unique_id == f"entry1_room_abc123_{kind}"
            assert room_id_of_unique_id("entry1", unique_id) == "abc123"

    def test_other_unique_ids_are_not_rooms(self):
        for unique_id in ("entry1_day_type", "entry2_room_abc_demand", "entry1_room__demand", "entry1_room_abc_other"):
            assert room_id_of_unique_id("entry1", unique_id) is None

    def test_an_id_with_underscores_survives(self):
        assert room_id_of_unique_id("e", room_unique_id("e", "my_room_1", "delta")) == "my_room_1"

    def test_remove_stale_removes_only_the_rooms_not_kept(self, monkeypatch):
        entries = [
            SimpleNamespace(entity_id="sensor.a_demand", unique_id="e_room_a_demand"),
            SimpleNamespace(entity_id="sensor.a_delta", unique_id="e_room_a_delta"),
            SimpleNamespace(entity_id="sensor.b_demand", unique_id="e_room_b_demand"),
            SimpleNamespace(entity_id="sensor.day", unique_id="e_day_type"),
        ]
        registry = MagicMock()
        fake_er = SimpleNamespace(
            async_get=lambda _hass: registry, async_entries_for_config_entry=lambda _reg, _entry: entries
        )
        monkeypatch.setattr(room_tracker, "er", fake_er)
        assert room_tracker.remove_stale_room_entities(MagicMock(), "e", ["b"]) == ["sensor.a_demand", "sensor.a_delta"]
        assert [c.args[0] for c in registry.async_remove.call_args_list] == ["sensor.a_demand", "sensor.a_delta"]
        registry.async_remove.reset_mock()
        assert room_tracker.remove_stale_room_entities(MagicMock(), "e", ["a", "b"]) == []
        registry.async_remove.assert_not_called()


# ---------------------------------------------------------------------------
# The tracker
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def utcnow(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


def _tracker(monkeypatch, states: dict, *, band=BAND, rooms=(ROOM,), unit="fahrenheit", main_f=72.0, hvac="heating"):
    clock = _Clock(NOW)
    timers: list = []
    cancelled: list = []
    monkeypatch.setattr(room_tracker, "dt_util", SimpleNamespace(utcnow=clock.utcnow, as_local=lambda moment: moment))

    stale_timers: list = []
    stale_cancelled: list = []

    def _later(_hass, delay, action):
        if action.__name__ == "_went_silent":
            stale_timers.append((delay, action))
            return lambda: stale_cancelled.append(action)
        timers.append((delay, action))
        return lambda: cancelled.append(action)

    monkeypatch.setattr(room_tracker, "async_call_later", _later)
    subscriptions: list = []
    monkeypatch.setattr(
        room_tracker,
        "async_track_state_change_event",
        lambda _hass, ids, action: subscriptions.append(("change", list(ids), action)) or (lambda: None),
    )
    monkeypatch.setattr(
        room_tracker,
        "async_track_state_report_event",
        lambda _hass, ids, action: subscriptions.append(("report", list(ids), action)) or (lambda: None),
    )
    # the main sensor reports in the zone's unit (it is read in the zone's unit, like the resolver reads it)
    main_state = _state(round((main_f - 32.0) * 5.0 / 9.0, 4), unit="°C") if unit == "celsius" else _state(main_f)
    states.setdefault("sensor.hall", main_state)
    coordinator = SimpleNamespace(
        config={
            "temp_unit": unit,
            "indoor_temp_source": "sensor",
            "indoor_temp_entity": "sensor.hall",
            "climate_entity": "climate.house",
        },
        automation_enabled=True,
        _read_chart_hvac_action=lambda: hvac,
        _companion_temp_sensors=lambda: ("sensor.companion",),
    )
    hass = SimpleNamespace(states=_States(states))
    tracker = RoomDemandTracker(hass, coordinator, list(rooms), lambda: band)
    tracker.clock, tracker.timers, tracker.cancelled, tracker.subscriptions = clock, timers, cancelled, subscriptions  # type: ignore[attr-defined]
    tracker.stale_timers, tracker.stale_cancelled = stale_timers, stale_cancelled  # type: ignore[attr-defined]
    tracker.coordinator, tracker.hass = coordinator, hass  # type: ignore[attr-defined]
    return tracker


class TestTracker:
    def test_a_room_inside_the_band_is_satisfied_with_the_facts_the_entities_show(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)})
        tracker.async_start()
        assert tracker.reading(ROOM["id"]) == RoomReading(
            state=STATE_SATISFIED,
            temp_f=72.0,
            delta_f=0.0,
            target_low_f=70.0,
            target_high_f=75.0,
            band_context="comfort",
            offset_f=0.0,
            zone_hvac_action="heating",
            automation_enabled=True,
            own_low_f=70.0,
            own_high_f=75.0,
            in_use=True,
            minutes_outside=0,
        )

    def test_start_follows_every_room_sensor_for_changes_and_for_repeated_reports(self, monkeypatch):
        rooms = [ROOM, {"id": "b" * 32, "name": "Den", "sensor": "sensor.den"}, {"id": "c" * 32, "name": "X"}]
        tracker = _tracker(monkeypatch, {}, rooms=rooms)
        tracker.async_start()
        kinds = {(kind, tuple(ids)) for kind, ids, _ in tracker.subscriptions}
        assert kinds == {
            ("change", ("sensor.den", ROOM["sensor"])),
            ("report", ("sensor.den", ROOM["sensor"])),
            ("change", ("climate.house",)),  # the thermostat: its hvac_action is shown on every room
        }

    def test_a_room_with_no_sensor_follows_only_the_thermostat_and_shows_unavailable(self, monkeypatch):
        tracker = _tracker(monkeypatch, {}, rooms=[{"id": "c" * 32, "name": "X"}])
        tracker.async_start()
        assert [(kind, ids) for kind, ids, _ in tracker.subscriptions] == [("change", ["climate.house"])]
        assert tracker.reading("c" * 32).state == STATE_UNAVAILABLE

    def test_a_zone_without_a_thermostat_entity_follows_only_the_room_sensors(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)})
        del tracker.coordinator.config["climate_entity"]
        tracker.async_start()
        assert {kind for kind, _ids, _ in tracker.subscriptions} == {"change", "report"}
        assert all("climate.house" not in ids for _kind, ids, _ in tracker.subscriptions)

    def test_listeners_hear_only_a_changed_result_and_can_unsubscribe(self, monkeypatch):
        states = {ROOM["sensor"]: _state(72.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        heard: list[str] = []
        remove = tracker.async_add_listener(ROOM["id"], lambda: heard.append(tracker.reading(ROOM["id"]).state))
        tracker.refresh(ROOM["id"])
        tracker.refresh(ROOM["id"])
        assert heard == [], "nothing changed: nobody is told"
        states[ROOM["sensor"]] = _state(72.5)
        tracker.refresh(ROOM["id"])
        assert heard == [STATE_SATISFIED], "a new temperature is a changed result"
        remove()
        remove()  # twice is harmless
        states[ROOM["sensor"]] = _state(73.0)
        tracker.refresh(ROOM["id"])
        assert heard == [STATE_SATISFIED]

    def test_hysteresis_and_the_minimum_hold_run_through_the_tracker(self, monkeypatch):
        states = {ROOM["sensor"]: _state(72.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        tracker.clock.advance(minutes=ROOM_MIN_HOLD_MINUTES)
        states[ROOM["sensor"]] = _state(69.0)  # 1 F below the edge
        assert tracker.refresh(ROOM["id"]).state == STATE_HEAT_NEEDED
        states[ROOM["sensor"]] = _state(70.3)  # inside, but not 0.5 inside
        assert tracker.refresh(ROOM["id"]).state == STATE_HEAT_NEEDED
        states[ROOM["sensor"]] = _state(70.6)  # released... but the new state is held 10 minutes
        assert tracker.refresh(ROOM["id"]).state == STATE_HEAT_NEEDED
        tracker.clock.advance(minutes=ROOM_MIN_HOLD_MINUTES)
        assert tracker.refresh(ROOM["id"]).state == STATE_SATISFIED
        states[ROOM["sensor"]] = _state(76.0)
        tracker.clock.advance(minutes=ROOM_MIN_HOLD_MINUTES)
        assert tracker.refresh(ROOM["id"]).state == STATE_COOL_NEEDED

    def test_a_hold_arms_one_timer_that_re_decides_the_room_when_it_ends(self, monkeypatch):
        states = {ROOM["sensor"]: _state(69.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        assert [round(d) for d, _ in tracker.timers] == [ROOM_MIN_HOLD_MINUTES * 60 + 1]
        states[ROOM["sensor"]] = _state(72.0)
        tracker.refresh(ROOM["id"])  # still inside the hold: the old timer is cancelled and re-armed
        assert len(tracker.timers) == 2 and len(tracker.cancelled) == 1
        tracker.clock.advance(minutes=ROOM_MIN_HOLD_MINUTES, seconds=2)
        _, fire = tracker.timers[-1]
        fire(tracker.clock.now)
        assert tracker.reading(ROOM["id"]).state == STATE_SATISFIED
        assert len(tracker.timers) == 3, "the release is a new state: held again"

    def test_no_timer_once_the_hold_is_over(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)})
        tracker.async_start()
        tracker.timers.clear()
        tracker.clock.advance(minutes=ROOM_MIN_HOLD_MINUTES + 1)
        tracker.refresh(ROOM["id"])
        assert tracker.timers == []

    def test_stop_cancels_timers_and_listeners(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)})
        stop = tracker.async_start()
        heard: list = []
        tracker.async_add_listener(ROOM["id"], lambda: heard.append(1))
        stop()
        assert len(tracker.cancelled) == 1 and len(tracker.stale_cancelled) == 1
        tracker._listeners.clear()
        assert heard == []

    def test_a_short_dropout_keeps_the_latch_and_the_dwell_clock_keeps_running(self, monkeypatch):
        states = {ROOM["sensor"]: _state(69.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()  # heat_needed, entered at NOW
        tracker.clock.advance(minutes=3)
        states[ROOM["sensor"]] = _state("unavailable")
        reading = tracker.refresh(ROOM["id"])
        assert reading.state == STATE_UNAVAILABLE and reading.temp_f is None and not reading.available
        tracker.clock.advance(minutes=5)
        states[ROOM["sensor"]] = _state(70.2, seen=tracker.clock.now)  # release zone: inside, not 0.5 inside
        assert tracker.refresh(ROOM["id"]).state == STATE_HEAT_NEEDED, "the remembered latch decides, not a fresh start"
        states[ROOM["sensor"]] = _state(71.0, seen=tracker.clock.now)  # released ...
        assert tracker.refresh(ROOM["id"]).state == STATE_HEAT_NEEDED, "... but 8 of the 10 hold minutes have run"
        tracker.clock.advance(minutes=2)  # the gap did not pause the clock: 10 minutes since entry
        states[ROOM["sensor"]] = _state(71.0, seen=tracker.clock.now)
        assert tracker.refresh(ROOM["id"]).state == STATE_SATISFIED

    def test_a_long_outage_starts_the_room_fresh(self, monkeypatch):
        states = {ROOM["sensor"]: _state(69.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        states[ROOM["sensor"]] = _state("unavailable")
        tracker.refresh(ROOM["id"])
        tracker.clock.advance(minutes=ROOM_DROPOUT_GRACE_MINUTES + 1)
        states[ROOM["sensor"]] = _state(70.2, seen=tracker.clock.now)
        assert tracker.refresh(ROOM["id"]).state == STATE_SATISFIED, "no latch survives a 16-minute outage"

    def test_the_latch_is_dropped_once_an_ongoing_outage_outlasts_the_grace(self, monkeypatch):
        states = {ROOM["sensor"]: _state(69.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        states[ROOM["sensor"]] = _state("unavailable")
        tracker.refresh(ROOM["id"])
        tracker.clock.advance(minutes=ROOM_DROPOUT_GRACE_MINUTES + 1)
        tracker.refresh(ROOM["id"])
        assert tracker._latch[ROOM["id"]] == RoomLatch()

    def test_a_sensor_silent_too_long_is_unavailable(self, monkeypatch):
        states = {ROOM["sensor"]: _state(72.0, seen=NOW - timedelta(minutes=ROOM_STALE_MINUTES + 1))}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        assert tracker.reading(ROOM["id"]).state == STATE_UNAVAILABLE

    def test_celsius_zone_reading_and_unit_free_decision(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(19.0, unit="°C")}, unit="celsius", main_f=68.0)
        tracker.async_start()
        reading = tracker.reading(ROOM["id"])
        assert reading.state == STATE_HEAT_NEEDED  # 19 C = 66.2 F, 3.8 F below the 70 F edge
        assert reading.delta_f == pytest.approx(66.2 - 70.0)
        assert reading.offset_f == pytest.approx(66.2 - 68.0)

    def test_event_for_an_unknown_room_or_sensor_does_nothing(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)})
        tracker.async_start()
        assert tracker.refresh("nope") is None and tracker.reading("nope") is None
        before = dict(tracker._readings)
        tracker._async_sensor_changed(SimpleNamespace(data={"entity_id": "sensor.other"}))
        assert tracker._readings == before
        tracker._async_sensor_changed(SimpleNamespace(data={"entity_id": ROOM["sensor"]}))

    def test_a_failing_evaluation_shows_unavailable_logs_once_and_never_raises(self, monkeypatch, caplog):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)})
        tracker.async_start()
        tracker._band = lambda: (_ for _ in ()).throw(RuntimeError("band broke"))
        for _ in range(3):
            assert tracker.refresh(ROOM["id"]).state == STATE_UNAVAILABLE
        assert len([r for r in caplog.records if "Room evaluation failed" in r.getMessage()]) == 1
        assert "Office" not in caplog.text

    def test_the_offset_never_runs_the_indoor_resolver(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)}, main_f=70.0)
        boom = MagicMock(side_effect=AssertionError("the full resolver has side effects: not on a room event"))
        tracker.coordinator._get_indoor_temp_with_provenance = boom
        tracker.async_start()
        tracker.refresh(ROOM["id"])
        assert tracker.reading(ROOM["id"]).offset_f == pytest.approx(2.0)
        boom.assert_not_called()

    def test_the_main_sensor_is_read_in_the_zone_unit_like_the_resolver_not_like_a_room_sensor(self, monkeypatch):
        """DRY review B (F5): the room sensor keeps its own unit; the main sensor is read as the resolver reads it, so
        the live offset and the Rooms panel (chart_log indoor_sensors) agree even when the two units differ."""
        states = {ROOM["sensor"]: _state(20.0, unit="°C"), "sensor.hall": _state(68.0, unit="°C")}
        tracker = _tracker(monkeypatch, states, unit="fahrenheit")
        tracker.async_start()
        # room: 20 C = 68 F (own unit); main: 68 read in the zone's unit (F) = 68 F
        assert tracker.reading(ROOM["id"]).offset_f == pytest.approx(0.0)

    def test_a_silent_main_sensor_gives_no_offset_but_a_silent_input_number_does_not(self, monkeypatch):
        old = NOW - timedelta(hours=13)
        states = {ROOM["sensor"]: _state(72.0), "sensor.hall": _state(70.0, seen=old)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        assert tracker.reading(ROOM["id"]).offset_f is None
        states["input_number.hall"] = _state(70.0, seen=old)
        tracker.coordinator.config.update(indoor_temp_source="input_number", indoor_temp_entity="input_number.hall")
        assert tracker.refresh(ROOM["id"]).offset_f == pytest.approx(2.0)

    def test_the_thermostats_reading_is_the_main_one_without_a_dedicated_sensor(self, monkeypatch):
        states = {
            ROOM["sensor"]: _state(72.0),
            "climate.house": SimpleNamespace(state="heat", attributes={"current_temperature": 69.0}),
        }
        tracker = _tracker(monkeypatch, states)
        tracker.coordinator.config["indoor_temp_source"] = "climate_fallback"
        tracker.async_start()
        assert tracker.reading(ROOM["id"]).offset_f == pytest.approx(3.0)
        del states["climate.house"]
        assert tracker.refresh(ROOM["id"]).offset_f is None

    def test_a_failing_main_read_blanks_only_the_offset_and_logs_once_at_debug(self, monkeypatch, caplog):
        caplog.set_level("DEBUG")
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)}, main_f=70.0)
        tracker.async_start()
        assert tracker.reading(ROOM["id"]).offset_f == pytest.approx(2.0)
        tracker._main_temp_f = MagicMock(side_effect=RuntimeError("main broke"))
        for _ in range(3):
            reading = tracker.refresh(ROOM["id"])
            assert reading.offset_f is None
            assert reading.state == STATE_SATISFIED, "the room itself stays available"
        failures = [r for r in caplog.records if "Main indoor reading for the room offset failed" in r.getMessage()]
        assert len(failures) == 1 and failures[0].levelname == "DEBUG"
        assert "Room evaluation failed" not in caplog.text

    @pytest.mark.parametrize("main_f", [39.9, 110.1, -459.67, 900.0])
    def test_an_implausible_main_reading_gives_no_offset(self, monkeypatch, main_f):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)}, main_f=main_f)
        tracker.async_start()
        reading = tracker.reading(ROOM["id"])
        assert reading.offset_f is None
        assert reading.state == STATE_SATISFIED

    @pytest.mark.parametrize(("main_c", "expected"), [(4.0, None), (5.0, 41.0 - 41.0), (44.0, None)])
    def test_the_plausibility_guard_applies_in_a_celsius_zone(self, monkeypatch, main_c, expected):
        states = {ROOM["sensor"]: _state(5.0, unit="°C"), "sensor.hall": _state(main_c, unit="°C")}
        tracker = _tracker(monkeypatch, states, unit="celsius")
        tracker.async_start()
        offset = tracker.reading(ROOM["id"]).offset_f
        assert offset is None if expected is None else offset == pytest.approx(expected)

    @pytest.mark.parametrize("main_f", [40.0, 110.0])
    def test_the_plausible_range_edges_still_give_an_offset(self, monkeypatch, main_f):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)}, main_f=main_f)
        tracker.async_start()
        assert tracker.reading(ROOM["id"]).offset_f == pytest.approx(72.0 - main_f)

    def test_a_thermostat_state_change_refreshes_every_room_with_the_new_hvac_action(self, monkeypatch):
        rooms = [ROOM, {"id": "b" * 32, "name": "Den", "sensor": "sensor.den"}]
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0), "sensor.den": _state(72.0)}, rooms=rooms)
        tracker.async_start()
        assert tracker.reading(ROOM["id"]).zone_hvac_action == "heating"
        tracker.coordinator._read_chart_hvac_action = lambda: "idle"
        thermostat_event = SimpleNamespace(data={"entity_id": "climate.house"})
        tracker._async_sensor_changed(thermostat_event)
        assert tracker.reading(ROOM["id"]).zone_hvac_action == "idle"
        assert tracker.reading("b" * 32).zone_hvac_action == "idle"

    def test_the_second_thermostat_is_followed_too(self, monkeypatch):
        """Issue #1546 (post-wave leftover): the zone action shown follows whichever thermostat runs."""
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)})
        tracker.coordinator.config["second_climate_entity"] = "climate.split"
        tracker.async_start()
        followed = [ids for kind, ids, _ in tracker.subscriptions if "climate.house" in ids]
        assert followed == [["climate.house", "climate.split"]]
        tracker.coordinator._read_chart_hvac_action = lambda: "cooling"
        tracker._async_sensor_changed(SimpleNamespace(data={"entity_id": "climate.split"}))
        assert tracker.reading(ROOM["id"]).zone_hvac_action == "cooling"

    def test_a_silent_sensor_goes_unavailable_at_the_stale_limit_not_at_the_next_cycle(self, monkeypatch):
        states = {ROOM["sensor"]: _state(72.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        ((delay, fire),) = tracker.stale_timers
        assert delay == pytest.approx(ROOM_STALE_MINUTES * 60 + 1)
        tracker.refresh(ROOM["id"])  # same last-seen time: the timer is kept, not re-armed
        assert len(tracker.stale_timers) == 1 and tracker.stale_cancelled == []
        tracker.clock.advance(minutes=ROOM_STALE_MINUTES, seconds=1)
        fire(tracker.clock.now)
        assert tracker.reading(ROOM["id"]).state == STATE_UNAVAILABLE
        assert len(tracker.stale_timers) == 1, "already stale: nothing to re-arm"

    def test_a_report_moves_the_stale_timer(self, monkeypatch):
        states = {ROOM["sensor"]: _state(72.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        tracker.clock.advance(minutes=60)
        states[ROOM["sensor"]] = _state(72.0, seen=tracker.clock.now)
        tracker.refresh(ROOM["id"])
        assert len(tracker.stale_timers) == 2 and len(tracker.stale_cancelled) == 1
        assert tracker.stale_timers[-1][0] == pytest.approx(ROOM_STALE_MINUTES * 60 + 1)

    def test_no_stale_timer_for_a_room_that_reads_no_timestamp(self, monkeypatch):
        states = {ROOM["sensor"]: SimpleNamespace(state="72", attributes={}, last_reported=None, last_updated=None)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        assert tracker.stale_timers == []
        naive = SimpleNamespace(
            state="72",
            attributes={},
            last_reported=datetime(2026, 12, 3, 12, 0),
            last_updated=datetime(2026, 12, 3, 12, 0),
        )
        states[ROOM["sensor"]] = naive
        tracker.refresh(ROOM["id"])
        assert tracker.stale_timers == [], "a time that cannot be compared is treated as fresh: no timer"

    def test_a_missing_band_makes_the_room_unavailable(self, monkeypatch):
        tracker = _tracker(monkeypatch, {ROOM["sensor"]: _state(72.0)}, band=None)
        tracker.async_start()
        assert tracker.reading(ROOM["id"]).state == STATE_UNAVAILABLE

    def test_overlap_with_the_zone_roles_is_logged_once_per_room(self, monkeypatch, caplog):
        rooms = [
            {"id": "m" * 32, "name": "Hall", "sensor": "sensor.hall"},
            {"id": "c" * 32, "name": "Den", "sensor": "sensor.companion"},
            {"id": "o" * 32, "name": "Porch", "sensor": "sensor.porch"},
        ]
        tracker = _tracker(monkeypatch, {}, rooms=rooms)
        tracker.coordinator.config["outdoor_temp_source"] = "sensor"
        tracker.coordinator.config["outdoor_temp_entity"] = "sensor.porch"
        with caplog.at_level("INFO"):
            tracker.async_start()
        roles = sorted(
            r.getMessage().rsplit("role=", 1)[1].split(" ")[0:3] for r in caplog.records if "role=" in r.getMessage()
        )
        assert len(roles) == 3
        text = caplog.text
        assert "main indoor sensor" in text and "outdoor sensor" in text and "thermostat companion sensor" in text


# ---------------------------------------------------------------------------
# The two entities
# ---------------------------------------------------------------------------


def _entity(cls, monkeypatch, states, *, unit="fahrenheit", band=BAND):
    tracker = _tracker(monkeypatch, states, unit=unit, band=band)
    tracker.async_start()
    coordinator = tracker.coordinator
    coordinator.last_update_success = True
    entry = SimpleNamespace(entry_id="zone1", title="House")
    entity = cls(coordinator, entry, tracker, ROOM)
    entity.async_write_ha_state = MagicMock()
    entity._written = entity._snapshot()
    return entity, tracker


class TestEntities:
    def test_unique_ids_translation_keys_and_name_placeholder(self, monkeypatch):
        demand, _ = _entity(sensor_platform.ClimateAdvisorRoomDemandSensor, monkeypatch, {ROOM["sensor"]: _state(72.0)})
        delta, _ = _entity(sensor_platform.ClimateAdvisorRoomDeltaSensor, monkeypatch, {ROOM["sensor"]: _state(72.0)})
        assert demand._attr_unique_id == f"zone1_room_{ROOM['id']}_demand"
        assert delta._attr_unique_id == f"zone1_room_{ROOM['id']}_delta"
        assert demand._attr_translation_key == "room_comfort_demand"
        assert delta._attr_translation_key == "room_comfort_delta"
        assert demand._attr_translation_placeholders == {"room": "Office"} == delta._attr_translation_placeholders
        assert not hasattr(demand, "_attr_name")

    def test_a_room_without_a_name_is_named_by_its_id(self, monkeypatch):
        tracker = _tracker(monkeypatch, {})
        entity = sensor_platform.ClimateAdvisorRoomDemandSensor(
            tracker.coordinator, SimpleNamespace(entry_id="z", title="House"), tracker, {"id": "xyz"}
        )
        assert entity._attr_translation_placeholders == {"room": "xyz"}

    def test_demand_value_and_attributes_in_fahrenheit(self, monkeypatch):
        entity, _ = _entity(
            sensor_platform.ClimateAdvisorRoomDemandSensor, monkeypatch, {ROOM["sensor"]: _state(68.46)}
        )
        assert entity.native_value == STATE_HEAT_NEEDED
        assert entity.available is True
        assert entity.extra_state_attributes == {
            "source_entity": ROOM["sensor"],
            "temperature": 68.5,
            "target_low": 70.0,
            "target_high": 75.0,
            "delta": -1.5,
            "offset_from_main": -3.5,
            "band_context": "comfort",
            "zone_hvac_action": "heating",
            "automation_enabled": True,
            "heating_system": "forced_air",
            "target": {"low": 70.0, "high": 75.0},
            "minutes_outside_target": 0,
        }
        assert entity._attr_options == ["heat_needed", "cool_needed", "satisfied"]

    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({}, "forced_air"),
            ({"heating_system": "forced_air"}, "forced_air"),
            ({"heating_system": "radiators"}, "radiators"),
            ({"heating_system": "underfloor"}, "underfloor"),
            ({"heating_system": "steam"}, "forced_air"),
            ({"heating_system": None}, "forced_air"),
        ],
    )
    def test_demand_says_which_heating_system_the_zone_has(self, monkeypatch, config, expected):
        entity, _ = _entity(sensor_platform.ClimateAdvisorRoomDemandSensor, monkeypatch, {ROOM["sensor"]: _state(72.0)})
        entity.coordinator.config.update(config)
        assert entity.extra_state_attributes["heating_system"] == expected

    def test_demand_attributes_in_celsius_use_scale_only_for_delta_and_offset(self, monkeypatch):
        entity, _ = _entity(
            sensor_platform.ClimateAdvisorRoomDemandSensor,
            monkeypatch,
            {ROOM["sensor"]: _state(66.2, unit="°F")},  # 3.8 F under the 70 F edge, in a Celsius zone
            unit="celsius",
        )
        attrs = entity.extra_state_attributes
        assert attrs["temperature"] == pytest.approx(19.0, abs=0.05)  # absolute: (66.2 - 32) * 5 / 9
        assert attrs["target_low"] == pytest.approx(21.1, abs=0.05)
        assert attrs["delta"] == pytest.approx(-2.1, abs=0.05)  # -3.8 F is -2.1 C, never offset by 32
        assert attrs["offset_from_main"] == pytest.approx(-3.2, abs=0.05)  # 66.2 - 72.0 = -5.8 F = -3.2 C

    def test_unavailable_room_has_no_value_and_is_unavailable(self, monkeypatch):
        entity, _ = _entity(
            sensor_platform.ClimateAdvisorRoomDemandSensor, monkeypatch, {ROOM["sensor"]: _state("unavailable")}
        )
        assert entity.native_value is None and entity.available is False

    def test_unavailable_while_the_zones_update_failed(self, monkeypatch):
        entity, _ = _entity(sensor_platform.ClimateAdvisorRoomDemandSensor, monkeypatch, {ROOM["sensor"]: _state(72.0)})
        entity.coordinator.last_update_success = False
        assert entity.available is False

    def test_an_unknown_room_reads_nothing(self, monkeypatch):
        tracker = _tracker(monkeypatch, {})
        entity = sensor_platform.ClimateAdvisorRoomDemandSensor(
            tracker.coordinator, SimpleNamespace(entry_id="z", title="House"), tracker, ROOM
        )
        assert entity.native_value is None and entity.extra_state_attributes == {} and entity.available is False

    def test_delta_in_fahrenheit_and_celsius_with_the_right_unit_and_the_delta_device_class(self, monkeypatch):
        f_entity, _ = _entity(
            sensor_platform.ClimateAdvisorRoomDeltaSensor, monkeypatch, {ROOM["sensor"]: _state(77.5)}
        )
        assert f_entity.native_unit_of_measurement == "°F" and f_entity.native_value == 2.5
        c_entity, _ = _entity(
            sensor_platform.ClimateAdvisorRoomDeltaSensor,
            monkeypatch,
            {ROOM["sensor"]: _state(77.5)},
            unit="celsius",
        )
        assert c_entity.native_unit_of_measurement == "°C"
        assert c_entity.native_value == pytest.approx(1.4, abs=0.05), "2.5 F is 1.4 C: scale only, no 32 offset"
        for entity in (f_entity, c_entity):
            assert entity._attr_device_class == "temperature_delta", "scale-only conversion, never the +32 offset"
            assert entity._attr_state_class == "measurement"
            assert entity._attr_entity_registry_enabled_default is False
        inside, _ = _entity(sensor_platform.ClimateAdvisorRoomDeltaSensor, monkeypatch, {ROOM["sensor"]: _state(72.0)})
        assert inside.native_value == 0.0

    def test_delta_is_none_while_unavailable(self, monkeypatch):
        entity, _ = _entity(
            sensor_platform.ClimateAdvisorRoomDeltaSensor, monkeypatch, {ROOM["sensor"]: _state("unavailable")}
        )
        assert entity.native_value is None and entity.available is False

    def test_state_is_written_only_when_something_shown_changed(self, monkeypatch):
        states = {ROOM["sensor"]: _state(72.0)}
        entity, tracker = _entity(sensor_platform.ClimateAdvisorRoomDemandSensor, monkeypatch, states)
        for _ in range(3):  # coordinator updates that change nothing
            entity._handle_coordinator_update()
        entity.async_write_ha_state.assert_not_called()
        states[ROOM["sensor"]] = _state(72.4)  # the temperature attribute changed
        entity._handle_coordinator_update()
        assert entity.async_write_ha_state.call_count == 1
        entity._handle_coordinator_update()
        assert entity.async_write_ha_state.call_count == 1
        entity.coordinator.last_update_success = False  # availability changed with nothing else
        entity._handle_coordinator_update()
        assert entity.async_write_ha_state.call_count == 2

    def test_a_tracker_notification_writes_the_state_at_once(self, monkeypatch):
        states = {ROOM["sensor"]: _state(72.0)}
        entity, tracker = _entity(sensor_platform.ClimateAdvisorRoomDemandSensor, monkeypatch, states)
        tracker.async_add_listener(ROOM["id"], entity._async_room_changed)
        states[ROOM["sensor"]] = _state(78.0)
        tracker.refresh(ROOM["id"])
        entity.async_write_ha_state.assert_called_once()

    def test_setup_adds_two_entities_per_room_and_none_without_rooms(self, monkeypatch):
        import asyncio

        removed: list = []
        monkeypatch.setattr(
            sensor_platform, "remove_stale_room_entities", lambda hass, entry_id, keep: removed.append(list(keep))
        )
        started: list = []
        monkeypatch.setattr(
            sensor_platform.RoomDemandTracker, "async_start", lambda self: started.append(self) or (lambda: None)
        )

        def _added(rooms):
            coord = MagicMock()
            coord.config = {"rooms": rooms}
            coord.data = {}
            entry = MagicMock()
            entry.entry_id = "zone1"
            entry.runtime_data = coord
            out: list = []
            asyncio.run(sensor_platform.async_setup_entry(MagicMock(), entry, out.extend))
            return out, entry

        plain, _ = _added([])
        assert not [e for e in plain if "room_" in e._attr_unique_id]
        assert removed == [[]] and started == []
        two_rooms = [ROOM, {"id": "b" * 32, "name": "Den", "sensor": "sensor.den"}]
        added, entry = _added(two_rooms)
        ids = sorted(e._attr_unique_id for e in added if "_room_" in e._attr_unique_id)
        assert ids == sorted(f"zone1_room_{r['id']}_{k}" for r in two_rooms for k in ("demand", "delta"))
        assert removed[-1] == [r["id"] for r in two_rooms]
        assert len(started) == 1 and entry.async_on_unload.called


# ---------------------------------------------------------------------------
# chart_log
# ---------------------------------------------------------------------------


def _ts(h: int, m: int = 0, day: int = 6) -> str:
    return datetime(2026, 11, day, h, m, tzinfo=UTC).isoformat()


class TestChartLog:
    def test_append_with_field_copies_the_mapping_and_none_omits(self, tmp_path):
        log = ChartStateLog(tmp_path)
        src = {"r1": 70.5, "r2": None}
        log.append(hvac="off", fan=False, indoor=70.0, outdoor=None, room_temps=src)
        src["r1"] = 99.0
        log.append(hvac="off", fan=False, indoor=70.0, outdoor=None)
        log.append(hvac="off", fan=False, indoor=70.0, outdoor=None, room_temps={})
        assert log._entries[0]["room_temps"] == {"r1": 70.5, "r2": None}
        assert "room_temps" not in log._entries[1]
        assert log._entries[2]["room_temps"] == {}

    def test_round_trip_and_an_old_format_file_loads(self, tmp_path):
        old_row = {"ts": datetime.now(UTC).isoformat(), "hvac": "off", "fan": False, "indoor": 70.0, "outdoor": 50.0}
        path = tmp_path / "climate_advisor_chart_log.json"
        path.write_text(json.dumps({"entries": [old_row]}))
        log = ChartStateLog(tmp_path)
        log.load()
        log.append(hvac="off", fan=False, indoor=70.0, outdoor=50.0, room_temps={"r1": 70.5})
        log.save()
        again = ChartStateLog(tmp_path)
        again.load()
        assert "room_temps" not in again._entries[0]
        assert again._entries[1]["room_temps"] == {"r1": 70.5}
        assert again.get_entries("24h") is not None  # old and new rows both query fine

    def test_the_new_field_is_a_plain_additive_json_key(self, tmp_path):
        """Downgrade safety: nothing but the new key differs, so a reader that does not know it ignores it."""
        log = ChartStateLog(tmp_path)
        log.append(hvac="off", fan=False, indoor=70.0, outdoor=50.0, ts=_ts(1))
        log.append(hvac="off", fan=False, indoor=70.0, outdoor=50.0, ts=_ts(2), room_temps={"r1": 70.5})
        plain, with_rooms = log._entries
        assert {k: v for k, v in with_rooms.items() if k != "room_temps"}.keys() == plain.keys()
        json.dumps(with_rooms)  # serialisable as is

    def test_hourly_and_daily_buckets_average_per_room(self, tmp_path):
        log = ChartStateLog(tmp_path)
        log.append(hvac="off", fan=False, indoor=70, outdoor=50, ts=_ts(10, 0), room_temps={"r1": 70.0, "r2": 66.0})
        log.append(hvac="off", fan=False, indoor=70, outdoor=50, ts=_ts(10, 30), room_temps={"r1": 71.0, "r2": None})
        log.append(hvac="off", fan=False, indoor=70, outdoor=50, ts=_ts(10, 45))  # a row from before rooms
        (hour,) = log._bucket_hourly(log._entries)
        assert hour["room_temps"] == {"r1": 70.5, "r2": 66.0}
        assert "indoor_sensors" not in hour, "room readings never ride in the thermal model's map"
        (day,) = log._bucket_daily(log._entries)
        assert day["room_temps"] == {"r1": 70.5, "r2": 66.0}

    def test_buckets_without_the_field_omit_the_key(self, tmp_path):
        log = ChartStateLog(tmp_path)
        log.append(hvac="off", fan=False, indoor=70, outdoor=50, ts=_ts(10))
        assert "room_temps" not in log._bucket_hourly(log._entries)[0]
        assert "room_temps" not in log._bucket_daily(log._entries)[0]

    def test_every_append_site_writes_room_temps(self):
        """Structural: a new self._chart_log.append(...) that forgets the field fails here."""
        import custom_components.climate_advisor.coordinator as coord_mod

        tree = ast.parse(Path(inspect.getsourcefile(coord_mod)).read_text(encoding="utf-8"))
        calls = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "append"
            and isinstance(n.func.value, ast.Attribute)
            and n.func.value.attr == "_chart_log"
        ]
        assert len(calls) >= 4
        for call in calls:
            kw = {k.arg: k.value for k in call.keywords}
            assert "room_temps" in kw, f"chart_log.append at coordinator.py:{call.lineno} lacks room_temps"
            assert ast.unparse(kw["room_temps"]) == "self._read_chart_room_temps()"

    def test_coordinator_snapshot_none_without_rooms_and_never_raises(self):
        coord = object.__new__(ClimateAdvisorCoordinator)  # no hass or config at all
        assert coord._read_chart_room_temps() is None
        coord.config = {}
        coord.hass = MagicMock()
        assert coord._read_chart_room_temps() is None
        coord.config = {"rooms": [ROOM], "temp_unit": "fahrenheit"}
        coord.hass = SimpleNamespace(states=_States({ROOM["sensor"]: _state(70.25, seen=datetime.now(UTC))}))
        assert coord._read_chart_room_temps() == {ROOM["id"]: 70.25}


# ---------------------------------------------------------------------------
# Simulation: a room at the edge of the band does not chatter
# ---------------------------------------------------------------------------


def _naive_state(temp: float, low: float, high: float) -> str:
    """What a rule with no margin, no release and no hold would say (the thing the real rule replaces)."""
    if temp < low:
        return STATE_HEAT_NEEDED
    if temp > high:
        return STATE_COOL_NEEDED
    return STATE_SATISFIED


def _simulate(*, seed: int, blip_every_minutes: int | None, blip_minutes: int = 5, minutes: int = 7 * 24 * 60):
    """A week of a room hovering around the heat edge: a slow drift plus sensor noise, read every 5 minutes.

    Returns (real state changes, naive state changes) counted over the readings the sensor actually delivered; a
    blip (``blip_minutes`` of unavailable readings, every ``blip_every_minutes``) is counted as a change of the real
    output, as the entity would show it.
    """
    rng = random.Random(seed)
    low, high = 70.0, 75.0
    held = RoomLatch()
    real: list[str] = []
    naive: list[str] = []
    for step in range(minutes // 5):
        now = NOW + timedelta(minutes=5 * step)
        drift = 0.9 * math.sin(step / 40.0)  # a slow swing across the edge, both ways
        temp = low + drift + rng.uniform(-0.25, 0.25)
        start = (step * 5) % blip_every_minutes if blip_every_minutes is not None else None
        blip = step > 0 and start is not None and start < blip_minutes
        latch_state, latch_since = latch_for_decision(held, now)
        decision = decide_room_demand(
            temp_f=None if blip else temp,
            band={"heat": low, "cool": high},
            latch_state=latch_state,
            latch_since=latch_since,
            last_seen=now,
            available=not blip,
            now=now,
        )
        held = latch_after(held, decision, now)
        if not real or real[-1] != decision.state:
            real.append(decision.state)
        if not blip and (not naive or naive[-1] != _naive_state(temp, low, high)):
            naive.append(_naive_state(temp, low, high))
    return len(real) - 1, len(naive) - 1


class TestNoChatterSimulation:
    def test_a_week_at_the_edge_changes_state_a_handful_of_times_not_hundreds_of_times(self):
        real, naive = _simulate(seed=1, blip_every_minutes=None)
        assert naive > 80, "precondition: the room really does cross the edge dozens of times"
        assert real <= 40, f"hysteresis and hold keep it to the real swings, got {real}"
        assert real * 5 < naive

    def test_the_hold_alone_bounds_the_rate(self):
        """Never more than one change per ten minutes, however noisy the room."""
        rng = random.Random(7)
        latch_state, latch_since, changes = None, None, []
        for step in range(5000):
            now = NOW + timedelta(minutes=step)
            temp = 70.0 + rng.uniform(-3.0, 3.0)  # white noise 3 F either side of the edge, every minute
            d = decide_room_demand(
                temp_f=temp,
                band={"heat": 70.0, "cool": 75.0},
                latch_state=latch_state,
                latch_since=latch_since,
                last_seen=now,
                available=True,
                now=now,
            )
            if latch_state is not None and d.state != latch_state:
                changes.append(step)
            latch_state, latch_since = d.latch_state, d.latch_since
        assert changes, "precondition: the noise moves the state"
        assert all(b - a >= ROOM_MIN_HOLD_MINUTES for a, b in zip(changes, changes[1:], strict=False))

    def test_a_dropout_of_up_to_the_grace_costs_only_its_own_unavailable_pair(self):
        """The latch survives a dropout of 15 minutes or less: a blip costs its unavailable pair and next to nothing."""
        quiet, _ = _simulate(seed=2, blip_every_minutes=None)
        blips = 6  # one a day for a week
        five, _ = _simulate(seed=2, blip_every_minutes=24 * 60, blip_minutes=5)
        assert five - quiet == 2 * blips, "a 5-minute blip: the unavailable/available pair and not one change more"
        for minutes in (10, ROOM_DROPOUT_GRACE_MINUTES):
            changes, _ = _simulate(seed=2, blip_every_minutes=24 * 60, blip_minutes=minutes)
            # Measured: 14 (two extra over the six pairs: the dwell clock runs through the gap, so a release that came
            # due during it shows when the sensor returns). Without the grace it is 15-20 with a different shape.
            assert changes - quiet <= 2 * blips + 2, (minutes, quiet, changes)

    def test_a_longer_outage_resets_and_is_still_bounded(self):
        quiet, _ = _simulate(seed=2, blip_every_minutes=None)
        changes, _ = _simulate(seed=2, blip_every_minutes=24 * 60, blip_minutes=20)
        assert 2 * 6 <= changes - quiet <= 4 * 6, (quiet, changes)

    def test_one_blip_in_a_steady_room_is_exactly_unavailable_then_the_same_state(self):
        latch_state = latch_since = None
        seen: list[str] = []
        for step, blip in enumerate([False, False, True, False, False]):
            now = NOW + timedelta(minutes=step)
            d = decide_room_demand(
                temp_f=None if blip else 72.0,
                band={"heat": 70.0, "cool": 75.0},
                latch_state=latch_state,
                latch_since=latch_since,
                last_seen=now,
                available=not blip,
                now=now,
            )
            latch_state, latch_since = d.latch_state, d.latch_since
            seen.append(d.state)
        assert seen == [STATE_SATISFIED, STATE_SATISFIED, STATE_UNAVAILABLE, STATE_SATISFIED, STATE_SATISFIED]
