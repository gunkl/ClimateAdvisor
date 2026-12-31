"""Issue #1838 (#1353 step 1): the zone's main indoor sensor can be a remote sensor.

Occupant outcome: a thermostat by the kitchen (warm) stops heating at its own 68 F while the main sensor, an averaging
helper that includes the cold end of the room, stays below 68. With the per-thermostat setting "Main sensor location"
set to "Away from the thermostat", the #1194 remote-sensor loop steers the thermostat on the main sensor ALL DAY (heat
and cool), with the same steps, caps and stand-downs; in the sleep window a bedroom sensor keeps steering as before.
Left at the default ("At the thermostat") nothing changes.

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

from custom_components.climate_advisor.const import (
    CONF_MAIN_SENSOR_LOCATION,
    CONF_SECOND_MAIN_SENSOR_LOCATION,
    CONFIG_METADATA,
    DEFAULT_MAIN_SENSOR_LOCATION,
    MAIN_SENSOR_AT_THERMOSTAT,
    MAIN_SENSOR_LOCATION_KEYS,
    MAIN_SENSOR_REMOTE,
    REMOTE_CONTEXT_MAIN,
    REMOTE_CONTEXT_SLEEP,
    THERMOSTAT_SOURCE_MAIN,
    THERMOSTAT_SOURCE_SECOND,
)
from custom_components.climate_advisor.hvac_command_result import HvacCommandResult
from custom_components.climate_advisor.indoor_temp import IndoorTempReading, main_sensor_remote, steering_sensor
from custom_components.climate_advisor.remote_offset import context_label
from custom_components.climate_advisor.setpoint_steering import SetpointSteering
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
        assert MAIN_SENSOR_LOCATION_KEYS == {
            THERMOSTAT_SOURCE_MAIN: CONF_MAIN_SENSOR_LOCATION,
            THERMOSTAT_SOURCE_SECOND: CONF_SECOND_MAIN_SENSOR_LOCATION,  # Issue #1546: the second thermostat's own
        }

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
        return self.run(self.engine.steering.remote_offset_check())

    def sp(self) -> list[float]:
        return [
            a["data"]["temperature"]
            for a in self.hass.action_log
            if a["domain"] == "climate" and a["service"] == "set_temperature"
        ]


class TestEngine:
    def test_the_remote_main_sensor_alone_turns_the_loop_on(self):
        z = Zone(config=REMOTE_CFG)
        assert z.engine.steering._remote_sensor_configured() is True
        with z.sched.installed():
            ctx = z.engine.steering._remote_context()
        assert ctx is not None and ctx.key == f"{REMOTE_CONTEXT_MAIN}:{ROOM}" and ctx.value_f == 65.0 and ctx.fresh

    def test_the_default_setting_leaves_the_loop_off(self):
        z = Zone(config={"indoor_temp_source": "sensor", "indoor_temp_entity": ROOM})
        assert z.engine.steering._remote_sensor_configured() is False
        with z.sched.installed():
            assert z.engine.steering._remote_context() is None
        z.write(68.0)
        z.check()
        assert z.sp() == [68.0], "the default setting must keep the plain comfort target"

    def test_the_loop_steps_on_the_main_sensor_by_day(self):
        z = Zone(config=REMOTE_CFG)
        z.write(68.0)  # the day's band, stamped in the main context
        z.check()
        assert z.sp() == [68.0, 70.0]
        assert z.engine.steering._remote_offset_applied_f == pytest.approx(2.0)

    def test_every_loop_write_goes_through_the_one_steering_function_naming_the_thermostat(self):
        z = Zone(config=REMOTE_CFG)
        z.write(68.0)
        seen: list[tuple[float, str, str]] = []
        real = z.engine.steering._send_steering_setpoint

        async def spy(target, *, thermostat, mode, reason):
            seen.append((target, thermostat, mode))
            return await real(target, thermostat=thermostat, mode=mode, reason=reason)

        z.engine.steering._send_steering_setpoint = spy
        z.check()
        assert seen == [(68.0, ENTITY, "heat")], "the loop's step must name the zone's thermostat"
        assert z.sp() == [68.0, 70.0]

    def test_a_thermostat_the_zone_does_not_command_is_refused(self):
        z = Zone(config=REMOTE_CFG)
        result = z.run(
            z.engine.steering._send_steering_setpoint(68.0, thermostat="climate.somebody_else", mode="heat", reason="x")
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
        assert remote.engine.steering.steering_thermostat() == "climate.downstairs"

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


def _at_cap(z: Zone) -> None:
    """The day's band, then the loop to the +4 F cap (68 -> 70 -> 72)."""
    z.write(68.0)
    z.check()
    z.advance(301)
    z.check()
    assert z.sp() == [68.0, 70.0, 72.0], "precondition: the cap is on the thermostat"


class TestReviewFixes:
    """Review of d8dd04e6: each code fix, revert-proven (see the report)."""

    # 1. A heating offset never carries into cooling with its sign flipped (and the reverse).
    def test_a_write_in_the_other_mode_starts_from_the_plain_target(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        z.run(z.engine._set_temperature(75.0, reason="band", mode="cool"))
        assert z.sp()[-1] == 75.0, "the morning's +4 F heat offset must not become a 71 F cool setpoint"
        assert z.engine.steering._remote_offset_f == 0.0 and z.engine.steering._remote_raise_at is None
        assert z.engine.steering._remote_offset_applied_f == 0.0

    def test_a_write_in_the_same_mode_keeps_the_held_offset(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        z.write(68.0)  # a band refresh in the same mode
        assert z.sp()[-1] == 72.0, "the held offset rides every same-mode write"

    # 2. The time-of-use bank check compares the live setpoint with what CA commanded for the bank target.
    def test_commanded_setpoint_for_the_last_target_includes_the_applied_offset(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        assert z.engine.steering.commanded_setpoint_for(68.0, "heat") == pytest.approx(72.0)
        assert z.engine.steering.commanded_setpoint_for(66.0, "heat") == 66.0, "another target: the target itself"
        assert z.engine.steering.commanded_setpoint_for(68.0, "cool") == 68.0, "another mode: the target itself"

    # 3. The steering thermostat is the single place the loop's reads and writes go through (#1546 groundwork).
    def test_only_a_write_to_the_steering_thermostat_carries_the_offset(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        with z.sched.installed():
            mine = z.engine.steering.command_adjustments(68.0, "heat", thermostat=ENTITY)
            other = z.engine.steering.command_adjustments(68.0, "heat", thermostat="climate.second")
        assert mine == (("remote", pytest.approx(4.0)),)
        assert other == (("remote", 0.0),), "a write to another device carries no remote offset"

    def test_the_release_write_goes_through_the_steering_function(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        seen: list[tuple[float, str, str]] = []
        real = z.engine.steering._send_steering_setpoint

        async def spy(target, *, thermostat, mode, reason, skip_setpoint_sanity_check=False):
            seen.append((target, thermostat, mode))
            return await real(
                target,
                thermostat=thermostat,
                mode=mode,
                reason=reason,
                skip_setpoint_sanity_check=skip_setpoint_sanity_check,
            )

        z.engine.steering._send_steering_setpoint = spy
        z.run(z.engine.steering.release_command_adjustments())
        assert seen == [(68.0, ENTITY, "heat")], "automation off: the plain target, through the one steering function"
        assert z.sp()[-1] == 68.0

    def test_the_loop_reads_the_steering_thermostats_live_state(self):
        z = Zone(config=REMOTE_CFG)
        z.write(68.0)
        z.hass.states.set(
            "climate.second",
            FakeState(
                state="heat", attributes={"current_temperature": 68.0, "temperature": 68.0, "hvac_action": "heating"}
            ),
        )
        z.engine.steering.steering_thermostat = lambda: "climate.second"
        z.check()
        assert z.engine.steering._remote_last_reason == "equipment_running", (
            "the run is read from the steering thermostat"
        )
        z.hass.states.set("climate.second", FakeState(state="cool", attributes={"temperature": 75.0}))
        z.engine.steering._remote_last_reason = None
        z.check()
        assert z.engine.steering._remote_last_reason is None, (
            "the mode guard reads the steering thermostat (cool: no decision)"
        )

    # 4. Off -> Heat brings the thermostat back at CA's target + offset: adopted, not an occupant override.
    def test_an_off_heat_toggle_back_at_target_plus_offset_is_adopted(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        e = z.engine
        e._manual_override_active, e._manual_override_mode, e._manual_override_source = True, "heat", "mode"
        with z.sched.installed():
            assert e._override_matches_current_decision(e._current_classification) is True
            assert e.steering.remote_adopt_setpoint(72.0, 68.0, "heat") == 68.0
            assert e.steering.remote_adopt_setpoint(74.0, 68.0, "heat") == 74.0, (
                "a value the occupant chose stays theirs"
            )
            assert e.steering.remote_adopt_setpoint(72.0, 75.0, "cool") == 72.0, (
                "only the mode the offset was commanded in"
            )

    def test_the_grace_fsm_reads_an_off_heat_toggle_at_target_plus_offset_as_the_target(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        e = z.engine
        e._manual_override_active, e._manual_override_mode, e._manual_override_source = True, "heat", "mode"
        with z.sched.installed():
            inputs = e._build_override_grace_fsm_inputs()
        assert inputs.target_setpoint_f == pytest.approx(68.0)
        assert inputs.current_setpoint_f == pytest.approx(68.0), "72 F is CA's own target + offset, not the occupant's"

    def test_a_plain_write_forgets_the_commanded_offset(self):
        z = Zone(config=REMOTE_CFG)
        _at_cap(z)
        z.run(z.engine._set_temperature(75.0, reason="band", mode="cool"))
        assert z.engine.steering._remote_offset_commanded is None
        with z.sched.installed():
            assert z.engine.steering.remote_adopt_setpoint(72.0, 68.0, "heat") == 72.0


# 7. Settings: the field only for a sensor / helper main source, and the AI context names the setting.
class TestSettingsSurface:
    @staticmethod
    def _required_keys(entry_data: dict) -> list[str]:
        import asyncio  # noqa: PLC0415
        import importlib  # noqa: PLC0415
        from types import SimpleNamespace  # noqa: PLC0415
        from unittest.mock import AsyncMock, MagicMock, patch  # noqa: PLC0415

        mod = importlib.import_module("custom_components.climate_advisor.config_flow")
        flow = object.__new__(mod.ClimateAdvisorOptionsFlow)
        flow._updates, flow._removed, flow._editing_schedule_id = {}, set(), None
        flow.config_entry = SimpleNamespace(data=dict(entry_data), entry_id="entry1")
        flow.hass = MagicMock()
        flow.hass.config_entries.async_reload = AsyncMock()
        seen: list[str] = []

        def _spy(key, **kwargs):
            seen.append(key)
            return key

        with patch.object(mod.vol, "Required", side_effect=_spy):
            asyncio.run(flow.async_step_temperature_sources(None))
        return seen

    @pytest.mark.parametrize(
        ("source", "shown"), [("sensor", True), ("input_number", True), ("climate_fallback", False)]
    )
    def test_the_field_is_shown_only_for_a_sensor_or_helper_main_source(self, source, shown):
        base = {"climate_entity": "climate.t", "weather_entity": "weather.w", "outdoor_temp_source": "weather_service"}
        keys = self._required_keys({**base, "indoor_temp_source": source, "indoor_temp_entity": ROOM})
        assert (CONF_MAIN_SENSOR_LOCATION in keys) is shown

    def test_the_web_settings_page_hides_the_row_for_the_thermostats_own_sensor(self):
        js = (
            Path(__file__).resolve().parent.parent / "custom_components/climate_advisor/frontend/nd_settings.js"
        ).read_text()
        # post-wave M4: the row's rule lives in Python (``applies`` in the payload); the page reads only that flag
        assert "if (!applies(s)) return false;" in js and "s.applies !== false" in js
        assert "s.key !== 'main_sensor_location'" not in js

    @pytest.mark.parametrize(
        ("cfg", "want"),
        [
            (REMOTE_CFG, "main_sensor_location: remote (remote: the remote-sensor loop steers"),
            ({"indoor_temp_source": "sensor", "indoor_temp_entity": ROOM}, "main_sensor_location: thermostat ("),
            ({**REMOTE_CFG, "indoor_temp_source": "climate_fallback"}, "main_sensor_location: remote (not in effect"),
        ],
    )
    def test_the_ai_configuration_section_names_the_setting(self, cfg, want):
        import asyncio  # noqa: PLC0415
        from types import SimpleNamespace  # noqa: PLC0415

        from custom_components.climate_advisor.ai_skills_context import build_config_context  # noqa: PLC0415

        coord = SimpleNamespace(
            config=cfg, learning_pause=SimpleNamespace(status=lambda: {"excluded": False, "reasons": []})
        )
        text = asyncio.run(build_config_context(None, coord))
        assert "=== CONFIGURATION ===" in text and want in text, text


# 5. The forecast models the loop all day for a remote main sensor (the plan already simulates the main sensor's room).
class TestForecastModelsAllDaySteering:
    @pytest.fixture(scope="class")
    def home(self):
        from tests.test_v4_control_node_1432 import _fit, _house_log  # noqa: PLC0415

        rows = _house_log()
        return rows, _fit(rows)

    @staticmethod
    def _run(md, kw, **extra):
        from custom_components.climate_advisor import predictor_v4 as p4  # noqa: PLC0415
        from tests.test_v4_display_nodes_1422 import END, TZ  # noqa: PLC0415

        return p4.predict(
            p4.from_dict(md), now=END, readings=kw["readings"], mass_f=None, inputs=kw["inputs"], tz=TZ, **extra
        )

    @staticmethod
    def _emulator():
        from custom_components.climate_advisor import v4_shadow  # noqa: PLC0415

        return v4_shadow.RemoteLoopEmulator(swing_heat_f=1.0, swing_cool_f=1.0, unit="fahrenheit")

    def test_a_remote_main_node_is_steered_by_day(self, home):
        import dataclasses  # noqa: PLC0415

        from tests.test_v4_display_nodes_1422 import BED, THERMO, _asleep, _cycle_kwargs  # noqa: PLC0415

        rows, md = home
        kw = _cycle_kwargs(md, rows)
        kw = {**kw, "inputs": [dataclasses.replace(i, heat_sp_f=66.0) for i in kw["inputs"]]}
        plain = self._run(md, kw)
        steered = self._run(md, kw, sleep_loop=self._emulator(), ca_main_node=BED)
        day = [t for t, _ in plain[BED] if not _asleep(t)]
        assert day, "the forecast must reach the day"
        low_plain = min(v for t, v in plain[BED] if not _asleep(t))
        low_steered = min(v for t, v in steered[BED] if not _asleep(t))
        assert low_steered > low_plain + 0.3, (low_plain, low_steered)
        assert max(v for t, v in steered[THERMO] if not _asleep(t)) > max(v for t, v in plain[THERMO] if not _asleep(t))

    def test_the_rest_window_and_no_loop_leave_the_forecast_plain(self, home):
        import dataclasses  # noqa: PLC0415

        from tests.test_v4_display_nodes_1422 import BED, _cycle_kwargs  # noqa: PLC0415

        rows, md = home
        kw = _cycle_kwargs(md, rows)
        kw = {**kw, "inputs": [dataclasses.replace(i, heat_sp_f=66.0) for i in kw["inputs"]]}
        plain = self._run(md, kw)
        assert self._run(md, kw, ca_main_node=BED) == plain, "no emulator: nothing to steer with"
        rested = self._run(
            md, kw, sleep_loop=self._emulator(), ca_main_node=BED, ca_main_rest_window=("00:00", "23:59")
        )
        assert rested[BED][: 4 * 20] == plain[BED][: 4 * 20], "inside the rest window the main sensor does not steer"

    def test_run_cycle_forwards_the_main_node_to_predict(self, home):
        import dataclasses  # noqa: PLC0415

        from custom_components.climate_advisor import v4_shadow  # noqa: PLC0415
        from tests.test_v4_display_nodes_1422 import BED, _cycle_kwargs  # noqa: PLC0415

        rows, md = home
        kw = _cycle_kwargs(md, rows)
        # no sleep node: only the main node can be steered, so a difference can come only from ``ca_main_node``
        kw = {
            **kw,
            "inputs": [dataclasses.replace(i, heat_sp_f=66.0) for i in kw["inputs"]],
            "ca_sleep_node": None,
            "ca_sleep_time": None,
            "ca_wake_time": None,
        }
        plain, _ = v4_shadow.run_cycle(display=True, **kw)
        steered, _ = v4_shadow.run_cycle(display=True, sleep_loop=self._emulator(), ca_main_node=BED, **kw)
        assert steered[BED] != plain[BED], "run_cycle must pass ca_main_node to predict"
        rested, _ = v4_shadow.run_cycle(
            display=True, sleep_loop=self._emulator(), ca_main_node=BED, ca_main_rest_window=("00:00", "23:59"), **kw
        )
        assert rested[BED][: 4 * 20] == plain[BED][: 4 * 20], "run_cycle must pass ca_main_rest_window to predict"
        base, _ = v4_shadow.run_cycle(baseline=True, sleep_loop=self._emulator(), ca_main_node=BED, **kw)
        assert base == v4_shadow.run_cycle(baseline=True, **kw)[0], "the decisions' baseline is never steered"

    def test_the_coordinator_wires_the_main_node_into_the_display_cycle(self):
        import ast  # noqa: PLC0415

        src = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor" / "v4_live.py"
        tree = ast.parse(src.read_text())
        cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "V4Live")
        meth = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
        # every v4 cycle's keywords carry the main node (run_cycle receives them as **cycle) ...
        splats = [
            ast.unparse(v)
            for d in ast.walk(meth["prediction_inputs"])
            if isinstance(d, ast.Dict)
            for k, v in zip(d.keys, d.values, strict=True)
            if k is None
        ]
        assert "self._main_node(model_dict)" in splats
        # ... and the display cycle builds the emulated loop for a main node, not only for a sleep node
        impl = ast.unparse(meth["_shadow_cycle_impl"])
        assert "cycle.get('ca_main_node')" in impl and "live_sleep_loop" in impl
        steered = next(
            n
            for n in ast.walk(meth["_shadow_cycle_impl"])
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "sleep_loop" for t in n.targets)
        )
        assert "steered" in ast.unparse(steered.value), "the loop is built when the sleep OR the main node steers"

    def test_the_coordinator_names_the_main_node_only_when_it_steers(self):
        from types import SimpleNamespace  # noqa: PLC0415

        from custom_components.climate_advisor.v4_live import V4Live  # noqa: PLC0415

        md = {"primary": "climate.t", "sensors": ["climate.t", ROOM, BEDROOM]}

        def names(cfg):
            return V4Live(SimpleNamespace(config=cfg))._main_node(md)

        assert names({"indoor_temp_source": "sensor", "indoor_temp_entity": ROOM}) == {}
        assert names(REMOTE_CFG) == {"ca_main_node": ROOM, "ca_main_rest_window": None}
        sleep = names({**REMOTE_CFG, "sleep_indoor_temp_entity": BEDROOM, "sleep_time": "22:00", "wake_time": "06:30"})
        assert sleep["ca_main_node"] == ROOM and sleep["ca_main_rest_window"] is not None
        assert names({**REMOTE_CFG, "indoor_temp_entity": "sensor.not_a_node"}) == {}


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
    assert len(SCENARIOS) >= 12, "the remote-main-sensor scenario set is missing"


# ---------------------------------------------------------------------------------------------------------------------
# The loop's OWN stand-down, not just the outcome (review of d8dd04e6)
# ---------------------------------------------------------------------------------------------------------------------
# A scenario's setpoint assertions can pass with a stand-down removed when another mechanism also protects the outcome
# (an away band written plain, a pause that turns the heat off). These runs record what the loop itself saw at every
# check -- (sim time, gate, gate reason, context key) -- and require, through each window, the stand-down that scenario
# is about: removing that gate input fails it. ``ctx`` windows pin which sensor steers (the bedtime / wake handover).
_D1, _D2 = "2026-11-02T", "2026-11-03T"
STAND_DOWNS: dict[str, list[tuple[str, str, str, str]]] = {
    "occupant_change_stands_down_value_kept": [(_D1 + "11:00:30", _D1 + "11:15:59", "closed", "occupant_change")],
    "away_stands_down_then_home_plain_target_then_one_step": [(_D1 + "11:00:30", _D1 + "11:29:59", "closed", "away")],
    "window_open_pauses_then_plain_target_then_one_step": [
        (_D1 + "11:00:30", _D1 + "11:04:59", "freeze", "debounce"),
        (_D1 + "11:05:30", _D1 + "11:19:59", "closed", "door_window_pause"),
    ],
    "whole_house_fan_stands_down_then_plain_target_then_one_step": [
        (_D1 + "11:00:45", _D1 + "11:05:29", "closed", "fan"),  # the fan alone holds before the window's debounce
        (_D1 + "11:05:30", _D1 + "11:30:59", "closed", "door_window_pause"),
    ],
    "natural_ventilation_stands_down_cool": [
        (_D1 + "11:00:30", _D1 + "11:00:59", "freeze", "debounce"),
        (_D1 + "11:01:30", _D1 + "11:29:59", "closed", "fan"),
    ],
    "sleep_sensor_handover_bedtime_and_wake": [
        (_D1 + "22:00:30", _D2 + "06:29:59", "ctx", f"{REMOTE_CONTEXT_SLEEP}:{BEDROOM}"),
        (_D2 + "06:30:30", _D2 + "06:49:00", "ctx", f"{REMOTE_CONTEXT_MAIN}:{ROOM}"),
    ],
}


@pytest.mark.parametrize("slug", sorted(STAND_DOWNS))
def test_remote_main_1838_the_loop_itself_stands_down(slug: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import json  # noqa: PLC0415

    from custom_components.climate_advisor import automation  # noqa: PLC0415
    from tools.sim_harness.run_production import run_production_scenario  # noqa: PLC0415

    seen: list[tuple[str, str, str | None, str | None]] = []
    real = SetpointSteering.steering._remote_offset_check_locked

    async def probe(self, target, mode):
        await real(self, target, mode)
        gate, reason = self.steering._remote_offset_gate_and_reason()
        seen.append(
            (
                automation.dt_util.now().strftime("%Y-%m-%dT%H:%M:%S"),
                gate.value,
                reason,
                self.steering._remote_context_key,
            )
        )

    monkeypatch.setattr(SetpointSteering.steering, "_remote_offset_check_locked", probe)
    scenario = json.loads((PENDING / f"remote_main_1838_{slug}.json").read_text())
    run_production_scenario(scenario, use_coordinator=True)
    for start, end, kind, want in STAND_DOWNS[slug]:
        rows = [r for r in seen if start <= r[0] <= end]
        assert rows, f"{slug}: no loop check between {start} and {end}"
        bad = [
            r for r in rows if (r[3] if kind == "ctx" else (r[1], r[2])) != (want if kind == "ctx" else (kind, want))
        ]
        assert not bad, f"{slug}: expected {kind}/{want} from {start} to {end}, the loop saw {bad[:3]}"
