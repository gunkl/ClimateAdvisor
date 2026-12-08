"""Issue #1838 (#1353 step 1): the zone's main indoor sensor can be a remote sensor.

Occupant outcome: a thermostat by the kitchen (warm) stops heating at its own 68 F while the main sensor, an averaging
helper that includes the cold end of the room, stays below 68. With the per-thermostat setting "Main sensor location"
set to "Elsewhere in the room", the #1194 remote-sensor loop steers the thermostat on the main sensor ALL DAY (heat and
cool), with the same steps, caps and stand-downs; in the sleep window a bedroom sensor keeps steering as before. Left at
the default ("At the thermostat") nothing changes.

Three layers:
* the pure pieces (``indoor_temp.main_sensor_remote``, ``indoor_temp.steering_sensor``);
* the engine (the one steering write that names the thermostat, observe-only, two zones, a restart's clean slate);
* Tier A scenarios (``tools/simulations/pending/remote_main_1838_*.json``) through the REAL coordinator and engine
  (use_coordinator: the main sensor's listener and the 1-minute timer are real), every assertion evaluated.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from custom_components.climate_advisor.automation import HvacCommandResult
from custom_components.climate_advisor.const import (
    CONF_MAIN_SENSOR_LOCATION,
    CONFIG_METADATA,
    DEFAULT_MAIN_SENSOR_LOCATION,
    MAIN_SENSOR_AT_THERMOSTAT,
    MAIN_SENSOR_LOCATION_KEYS,
    MAIN_SENSOR_REMOTE,
    REMOTE_CONTEXT_MAIN,
    REMOTE_CONTEXT_SLEEP,
    THERMOSTAT_SOURCE_MAIN,
)
from custom_components.climate_advisor.indoor_temp import IndoorTempReading, main_sensor_remote, steering_sensor
from custom_components.climate_advisor.remote_offset import context_label
from tests.test_remote_offset_1194a import _classification
from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_engine import build_headless_engine
from tools.sim_harness.fake_hass import FakeState

TOOLS = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))  # ``simulate`` (the scenario runner), as tests/test_production_harness.py does
PENDING = TOOLS / "simulations" / "pending"
SCENARIOS = sorted(PENDING.glob("remote_main_1838_*.json"))

ENTITY = "climate.test_thermostat"
ROOM = "sensor.room_avg"
BEDROOM = "sensor.bedroom_temp"
DAY = datetime(2026, 11, 2, 14, 0, 0, tzinfo=UTC)
REMOTE_CFG = {
    "indoor_temp_source": "sensor",
    "indoor_temp_entity": ROOM,
    CONF_MAIN_SENSOR_LOCATION: MAIN_SENSOR_REMOTE,
}


# ---------------------------------------------------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------------------------------------------------
class TestSetting:
    def test_default_is_the_thermostats_own_sensor_and_it_is_registered(self):
        assert DEFAULT_MAIN_SENSOR_LOCATION == MAIN_SENSOR_AT_THERMOSTAT
        meta = CONFIG_METADATA[CONF_MAIN_SENSOR_LOCATION]
        assert meta["default"] == MAIN_SENSOR_AT_THERMOSTAT and meta["category"] == "sensors"

    def test_one_stored_key_per_thermostat_source(self):
        assert MAIN_SENSOR_LOCATION_KEYS == {THERMOSTAT_SOURCE_MAIN: CONF_MAIN_SENSOR_LOCATION}

    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({}, False),  # an entry saved before the option existed
            ({"indoor_temp_source": "sensor", "indoor_temp_entity": ROOM}, False),  # default: the thermostat's own
            ({**REMOTE_CFG, CONF_MAIN_SENSOR_LOCATION: MAIN_SENSOR_AT_THERMOSTAT}, False),
            (REMOTE_CFG, True),
            ({**REMOTE_CFG, "indoor_temp_source": "input_number", "indoor_temp_entity": "input_number.t"}, True),
            ({**REMOTE_CFG, "indoor_temp_source": "climate_fallback"}, False),  # the main sensor IS the thermostat
            ({**REMOTE_CFG, "indoor_temp_entity": None}, False),  # no entity picked
            ({**REMOTE_CFG, CONF_MAIN_SENSOR_LOCATION: "garbage"}, False),
        ],
    )
    def test_main_sensor_remote(self, config, expected):
        assert main_sensor_remote(config) is expected

    def test_an_unknown_source_has_no_setting(self):
        assert main_sensor_remote(REMOTE_CFG, "second") is False


# ---------------------------------------------------------------------------------------------------------------------
# The sensor that steers vs the reading comfort is judged by
# ---------------------------------------------------------------------------------------------------------------------
class TestSteeringSensor:
    def test_no_reading_no_steering(self):
        assert steering_sensor(IndoorTempReading(None, None, None), main_remote=True) is None

    def test_the_bedroom_sensor_steers_while_it_supplies_the_reading(self):
        r = IndoorTempReading(64.0, BEDROOM, 69.0, remote_context=REMOTE_CONTEXT_SLEEP)
        for main_remote in (False, True):
            s = steering_sensor(r, main_remote=main_remote)
            assert s is not None and (s.context, s.entity_id, s.value_f) == (REMOTE_CONTEXT_SLEEP, BEDROOM, 64.0)

    def test_a_remote_main_sensor_steers_otherwise(self):
        r = IndoorTempReading(65.0, ROOM, 65.0)
        s = steering_sensor(r, main_remote=True)
        assert s is not None and (s.context, s.entity_id, s.value_f) == (REMOTE_CONTEXT_MAIN, ROOM, 65.0)

    def test_the_thermostats_own_sensor_never_steers(self):
        assert steering_sensor(IndoorTempReading(65.0, ROOM, 65.0), main_remote=False) is None

    def test_the_recalibration_stand_in_never_steers(self):
        r = IndoorTempReading(66.0, "sensor.other", 72.0, recal_entity="sensor.other")
        assert steering_sensor(r, main_remote=True) is None

    def test_the_status_label(self):
        assert context_label(REMOTE_CONTEXT_MAIN) == "Room"
        assert context_label(REMOTE_CONTEXT_SLEEP) == "Bedroom"


# ---------------------------------------------------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------------------------------------------------
class Zone:
    """A real engine + fake thermostat + fake main sensor (daytime)."""

    def __init__(self, *, config=None, room_f=65.0, entity=ENTITY):
        cfg = {
            "sleep_time": "22:00",
            "wake_time": "06:30",
            "comfort_heat": 68.0,
            "comfort_cool": 75.0,
            "sleep_heat": 66.0,
            "sleep_cool": 72.0,
            "fan_mode": "disabled",
            "thermostat_hvac_modes": ["off", "heat", "cool"],
            **(config or {}),
        }
        self.entity = entity
        self.engine, self.hass, self.sched, self.log = build_headless_engine(
            config=cfg,
            climate_entity=entity,
            climate_state="heat",
            climate_attributes={"current_temperature": 68.0, "temperature": 68.0, "hvac_action": "idle"},
            start_time=DAY,
        )
        self.engine._current_classification = _classification("heat")
        self.set_room(room_f)

    def set_room(self, f: float) -> None:
        stamp = self.sched.now()
        self.hass.states.set(
            ROOM,
            FakeState(
                state=str(f),
                attributes={"unit_of_measurement": "°F"},
                last_changed=stamp,
                last_updated=stamp,
                last_reported=stamp,
            ),
        )

    def run(self, coro):
        with self.sched.installed():
            return run_coro(coro)

    def advance(self, seconds: float) -> None:
        with self.sched.installed():
            self.sched.advance_by(seconds)

    def write(self, target_f: float):
        return self.run(self.engine._set_temperature(target_f, reason="band", mode="heat"))

    def check(self):
        return self.run(self.engine.remote_offset_check())

    def sp(self) -> list[float]:
        return [
            a["data"]["temperature"]
            for a in self.hass.action_log
            if a["domain"] == "climate" and a["service"] == "set_temperature"
        ]


class TestEngine:
    def test_the_remote_main_sensor_alone_turns_the_loop_on(self):
        z = Zone(config=REMOTE_CFG)
        assert z.engine._remote_sensor_configured() is True
        with z.sched.installed():
            ctx = z.engine._remote_context()
        assert ctx is not None and ctx.key == f"{REMOTE_CONTEXT_MAIN}:{ROOM}" and ctx.value_f == 65.0 and ctx.fresh

    def test_the_default_setting_leaves_the_loop_off(self):
        z = Zone(config={"indoor_temp_source": "sensor", "indoor_temp_entity": ROOM})
        assert z.engine._remote_sensor_configured() is False
        with z.sched.installed():
            assert z.engine._remote_context() is None
        z.write(68.0)
        z.check()
        assert z.sp() == [68.0], "the default setting must keep the plain comfort target"

    def test_the_loop_steps_on_the_main_sensor_by_day(self):
        z = Zone(config=REMOTE_CFG)
        z.write(68.0)  # the day's band, stamped in the main context
        z.check()
        assert z.sp() == [68.0, 70.0]
        assert z.engine._remote_offset_applied_f == pytest.approx(2.0)

    def test_every_loop_write_goes_through_the_one_steering_function_naming_the_thermostat(self):
        z = Zone(config=REMOTE_CFG)
        z.write(68.0)
        seen: list[tuple[float, str, str]] = []
        real = z.engine._send_steering_setpoint

        async def spy(target, *, thermostat, mode, reason):
            seen.append((target, thermostat, mode))
            return await real(target, thermostat=thermostat, mode=mode, reason=reason)

        z.engine._send_steering_setpoint = spy
        z.check()
        assert seen == [(68.0, ENTITY, "heat")], "the loop's step must name the zone's thermostat"
        assert z.sp() == [68.0, 70.0]

    def test_a_thermostat_the_zone_does_not_command_is_refused(self):
        z = Zone(config=REMOTE_CFG)
        result = z.run(
            z.engine._send_steering_setpoint(68.0, thermostat="climate.somebody_else", mode="heat", reason="x")
        )
        assert result is HvacCommandResult.FAILED and z.sp() == [], "nothing may be sent to another thermostat"

    def test_observe_only_writes_nothing(self):
        z = Zone(config=REMOTE_CFG)
        z.write(68.0)
        z.engine.dry_run = True
        before = list(z.sp())
        z.check()
        assert z.sp() == before

    def test_two_zones_are_independent(self):
        remote = Zone(config=REMOTE_CFG, entity="climate.downstairs")
        own = Zone(config={"indoor_temp_source": "sensor", "indoor_temp_entity": ROOM}, entity="climate.upstairs")
        for z in (remote, own):
            z.write(68.0)
            z.check()
        assert remote.sp() == [68.0, 70.0]
        assert own.sp() == [68.0], "a zone whose main sensor is the thermostat's own must not inherit the offset"
        assert remote.engine._steering_thermostat() == "climate.downstairs"

    def test_a_restart_mid_offset_starts_from_a_clean_slate(self):
        z = Zone(config=REMOTE_CFG)
        z.write(68.0)
        z.check()
        z.advance(301)
        z.check()
        assert z.sp() == [68.0, 70.0, 72.0], "precondition: the cap is on the thermostat"
        # A restart builds a new engine: nothing of the loop is persisted, and the thermostat still holds 72 F.
        state = z.engine.get_serializable_state()
        persisted = [k for k in state if k.startswith("remote") or "remote_offset" in k]
        assert not persisted, "the loop's state must stay in memory only"
        fresh = Zone(config=REMOTE_CFG)
        fresh.hass.states.set(
            ENTITY, FakeState(state="heat", attributes={"current_temperature": 68.0, "temperature": 72.0})
        )
        fresh.write(68.0)  # the startup classification's band
        assert fresh.sp() == [68.0], "the first write after a restart is the plain target, never 72 + offset"
        fresh.check()
        assert fresh.sp() == [68.0, 70.0], "then one step at a time"


# ---------------------------------------------------------------------------------------------------------------------
# Tier A scenarios through the real coordinator
# ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("scenario_path", SCENARIOS, ids=lambda p: p.stem.removeprefix("remote_main_1838_"))
def test_remote_main_1838_pending_scenario_passes_production_engine(scenario_path: Path) -> None:
    from simulate import run_scenario_production  # noqa: PLC0415

    result = run_scenario_production(scenario_path, state="pending")
    assert not result.get("callback_errors"), f"{scenario_path.stem}: callback errors: {result['callback_errors']}"
    real = [a for a in result["assertions"] if not a.get("skipped")]
    assert real and len(real) == len(result["assertions"]), "no assertion of a remote-main scenario may be skipped"
    assert result["passed"] is True, f"{scenario_path.stem}: " + "; ".join(
        f"@{a['at']} expected={a['expected']!r} actual={a['actual']!r}"
        for a in result["assertions"]
        if a.get("pass") is False
    )


def test_remote_main_1838_scenarios_discovered() -> None:
    assert len(SCENARIOS) >= 10, "the remote-main-sensor scenario set is missing"
