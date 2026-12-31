"""Heat or cool: paths of the choice that no scenario and no other test reaches.

Occupant outcome: Climate Advisor does not turn from cooling to heating (or back) on a weak signal, does not wake a
thermostat that an open door holds off, and writes down why and for how long it waited, also when something it reads
is broken at that moment.

The real engine on the fake home; the assertions are the thermostat commands, the events and the saved hold log.
``_owner`` is the one place that names who has the code.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.engine_inputs import StaticEngineInputs
from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_engine import build_headless_engine
from tools.sim_harness.fake_hass import FakeState

T0 = datetime(2026, 10, 11, 14, 0, tzinfo=UTC)  # afternoon: outside the sleep window
THERMOSTAT = "climate.test_thermostat"


def _day(kind: str = "mild", mode: str = "off") -> DayClassification:
    day = DayClassification(
        day_type=kind,
        trend_direction="stable",
        trend_magnitude=0,
        today_high=68,
        today_low=50,
        tomorrow_high=68,
        tomorrow_low=50,
    )
    day.hvac_mode = mode
    return day


class Zone:
    """A living room kept between 68 and 74, the thermostat in cool, the AC last seen running ten minutes ago."""

    def __init__(self, *, indoor: float = 71.0, mode: str = "cool", ac_ran: bool = True, **cfg: Any) -> None:
        self.engine, self.hass, self.clock, self.log = build_headless_engine(
            config={
                "comfort_heat": 68.0,
                "comfort_cool": 74.0,
                "sleep_time": "22:30",
                "wake_time": "06:30",
                "thermostat_hvac_modes": ["off", "heat", "cool"],
                "thermostat_action": "scripted",
                **cfg,
            },
            climate_entity=THERMOSTAT,
            climate_state=mode,
            climate_attributes={"current_temperature": indoor, "temperature": 74.0, "hvac_action": "idle"},
            start_time=T0,
            inputs=StaticEngineInputs(thermal={"confidence": "medium"}),
        )
        if ac_ran:
            _owner(self).note_equipment_ran("cool", T0 - timedelta(minutes=10))
        self.day = _day()

    def _room(self, indoor: float) -> None:
        now = self.hass.states.get(THERMOSTAT)
        self.hass.states.set(
            THERMOSTAT, FakeState(state=now.state, attributes={**now.attributes, "current_temperature": indoor})
        )

    def cycle(self, indoor: float) -> None:
        """The 30-minute pass."""
        self._room(indoor)
        with self.clock.installed():
            run_coro(self.engine.apply_classification(self.day, indoor_temp=indoor))

    def reading(self, indoor: float) -> None:
        """The thermostat reports a new room temperature."""
        self._room(indoor)
        with self.clock.installed():
            run_coro(_owner(self).comfort_family_temperature_check(indoor, predicted_indoor=None))

    def wait(self, minutes: float) -> None:
        with self.clock.installed():
            self.clock.advance_by(minutes * 60)

    @property
    def mode(self) -> str:
        return self.hass.states.get(THERMOSTAT).state

    def commands(self, since: int = 0) -> list[tuple[str, Any, Any]]:
        return [
            (a["service"], a["data"].get("hvac_mode"), a["data"].get("temperature"))
            for a in self.hass.action_log[since:]
            if a["domain"] == "climate"
        ]

    def events(self, name: str) -> list[dict[str, Any]]:
        return [payload for (kind, payload, _ts) in self.log if kind == name]

    def holds(self) -> list[dict[str, Any]]:
        return self.engine.get_serializable_state()["comfort_holds"]


def _owner(zone: Zone) -> Any:
    """Who chooses between heating and cooling."""
    return zone.engine.heat_or_cool


# ── an open door holds the thermostat off ──────────────────────────────────────────────────────────────────────────
class TestDoorPause:
    def _paused(self) -> Zone:
        zone = Zone(ac_ran=False)
        zone.cycle(71.0)
        zone.wait(120)  # past the shortest time between two switches
        zone.engine._paused_by_door = True
        now = zone.hass.states.get(THERMOSTAT)
        zone.hass.states.set(THERMOSTAT, FakeState(state="cool", attributes=dict(now.attributes)))
        return zone

    def test_a_room_only_near_its_lower_limit_changes_nothing(self):
        zone = self._paused()
        commands, events = len(zone.hass.action_log), len(zone.log)
        zone.reading(69.0)
        assert zone.commands(commands) == [] and zone.log[events:] == []
        assert zone.mode == "cool"

    def test_the_same_reading_switches_to_heat_once_the_door_is_shut(self):
        zone = self._paused()
        zone.engine._paused_by_door = False
        zone.reading(69.0)
        assert zone.mode == "heat" and zone.commands()[-1] == ("set_temperature", "heat", 68.0)


# ── how a hold ends, and what is written down about it ─────────────────────────────────────────────────────────────
class TestHoldRecord:
    def _held(self, **cfg: Any) -> Zone:
        zone = Zone(**cfg)
        zone.cycle(67.0)
        assert zone.mode == "cool", "precondition: a degree under the limit ten minutes after the AC is held"
        return zone

    def test_a_hold_is_recorded_with_the_models_confidence(self):
        zone = self._held()
        (hold,) = zone.holds()
        assert (hold["candidate_family"], hold["zone"], hold["max_depth_f"]) == ("heating", "breach", 1.0)
        assert (hold["model_confidence"], hold["end_ts"]) == ("medium", None)
        (event,) = zone.events("comfort_switch_held")
        assert (event["candidate_family"], event["indoor_f"], event["floor_f"]) == ("heating", 67.0, 68.0)

    def test_an_unreadable_model_only_leaves_the_confidence_empty(self):
        zone = Zone()

        def _broken() -> dict[str, Any]:
            raise RuntimeError("the model cannot be read")

        zone.cycle(71.0)
        zone.engine.inputs.thermal_model = _broken
        zone.reading(67.0)
        assert zone.mode == "cool"
        (hold,) = zone.holds()
        assert hold["model_confidence"] is None and hold["candidate_family"] == "heating"

    def test_an_activity_log_that_fails_never_stops_the_hold(self):
        zone = Zone()
        told: list[str] = []

        def _broken(kind: str, _payload: dict[str, Any]) -> None:
            told.append(kind)
            if kind == "comfort_switch_held":
                raise RuntimeError("the Activity log is full")

        zone.engine._emit_event_callback = _broken
        zone.cycle(67.0)
        assert told.count("comfort_switch_held") == 1
        assert zone.mode == "cool" and zone.commands()[-1] == ("set_temperature", "cool", 74.0)
        assert [h["candidate_family"] for h in zone.holds()] == ["heating"]

    @pytest.mark.parametrize(
        ("indoor", "ended", "mode"),
        [
            (71.0, "recovered", "cool"),  # back inside the band by itself
            (75.0, "lapsed", "cool"),  # past the other limit: cooling is right, nothing to wait for
            (65.0, "switched", "heat"),  # too cold to wait any longer
        ],
    )
    def test_how_a_hold_ends(self, indoor, ended, mode):
        zone = self._held()
        zone.wait(5)
        zone.reading(indoor)
        (hold,) = zone.holds()
        assert (hold["end_reason"], hold["end_ts"]) == (ended, (T0 + timedelta(minutes=5)).isoformat())
        assert zone.mode == mode

    def test_a_reading_that_flickers_stays_one_hold(self):
        zone = self._held()
        for indoor in (71.0, 66.5, 71.0, 67.0):
            zone.wait(6)  # two re-entries are 12 minutes apart: past the 10-minute filter for repeated events
            zone.reading(indoor)
        (hold,) = zone.holds()
        assert hold["end_ts"] is None and hold["max_depth_f"] == 1.5
        assert len(zone.events("comfort_switch_held")) == 1

    @pytest.mark.parametrize("owner", ["_manual_override_active", "natural_vent"])
    def test_a_hold_ends_when_somebody_else_takes_the_thermostat(self, owner):
        zone = self._held()
        if owner == "natural_vent":
            zone.engine.natural_vent.active = True
        else:
            setattr(zone.engine, owner, True)
        zone.wait(5)
        zone.reading(67.0)
        (hold,) = zone.holds()
        assert hold["end_reason"] == "lapsed" and hold["end_ts"] is not None

    def test_a_hold_open_at_a_restart_goes_on_as_the_same_hold(self):
        zone = self._held()
        saved = zone.engine.get_serializable_state()
        saved["comfort_holds"] = ["damaged", {"start_ts": "never"}, *saved["comfort_holds"]]
        after = Zone()
        after.engine.restore_state(saved)
        after.wait(5)
        after.cycle(66.5)
        (hold,) = after.holds()
        assert hold["start_ts"] == T0.isoformat() and hold["max_depth_f"] == 1.5 and hold["end_ts"] is None


# ── the occupant's own change, judged against what automation would choose ─────────────────────────────────────────
class TestOccupantsChange:
    def _occupant_heats(self) -> Zone:
        zone = Zone(indoor=66.0, mode="heat", ac_ran=False)
        now = zone.hass.states.get(THERMOSTAT)
        zone.hass.states.set(THERMOSTAT, FakeState(state="heat", attributes={**now.attributes, "temperature": 68.0}))
        zone.engine._manual_override_active = True
        zone.engine._manual_override_mode = "heat"
        return zone

    def _agrees(self, zone: Zone) -> bool:
        with zone.clock.installed():
            return zone.engine._override_matches_current_decision(zone.day)

    def test_a_choice_that_cannot_be_worked_out_is_never_called_the_same(self, monkeypatch):
        zone = self._occupant_heats()
        assert self._agrees(zone) is True, "precondition: automation would heat to 68 too"

        def _broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("the outdoor lockout cannot be read")

        monkeypatch.setattr(zone.engine, "_effective_capabilities", _broken)
        assert self._agrees(zone) is False

    def test_no_reading_and_no_thermostat_is_never_called_the_same(self):
        """Neither the room nor the thermostat says anything: there is no family to agree with."""
        zone = Zone(mode="cool", ac_ran=False)
        zone.engine._manual_override_active = True
        zone.engine._manual_override_mode = "cool"
        assert self._agrees(zone) is True, "precondition: automation would cool too"
        zone.hass.states.async_set(THERMOSTAT, "unavailable", {})
        assert self._agrees(zone) is False


# ── a zone that may neither heat nor cool ──────────────────────────────────────────────────────────────────────────
class TestNeitherHeatNorCool:
    def _cool_only_equipment_in_heating_season(self, mode: str) -> Zone:
        return Zone(mode=mode, thermostat_hvac_modes=["off", "cool"], hvac_season="heat_only")

    def test_running_equipment_is_switched_off(self):
        zone = self._cool_only_equipment_in_heating_season("cool")
        zone.cycle(75.0)
        assert zone.mode == "off" and zone.commands() == [("set_hvac_mode", "off", None)]

    @pytest.mark.parametrize("mode", ["off", "fan_only", "unavailable"])
    def test_a_thermostat_that_does_neither_is_left_alone(self, mode):
        zone = self._cool_only_equipment_in_heating_season(mode)
        zone.cycle(75.0)
        assert zone.mode == mode and zone.commands() == []
