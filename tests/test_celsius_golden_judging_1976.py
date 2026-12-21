"""Issue #1976: judge a golden scenario's assertions on a Celsius install, by meaning.

The Fahrenheit judge (``outcomes.check_assertion``) is untouched; ``tools/sim_harness/celsius_judging.py`` is used only
by ``simulate.py --unit celsius``. These tests pin what "same meaning" is, in both units, and that the Fahrenheit
comparison stays exact.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from tools.sim_harness import celsius_judging as cj
from tools.sim_harness import outcomes
from tools.sim_harness.celsius_replay import (
    NOT_COMPARABLE_IN_CELSIUS,
    SENSOR_ROUNDING_OVERRIDES,
    SENSOR_ROUNDINGS,
    celsius_variant,
)

pytestmark = pytest.mark.unit_sensitive


def _result(next_action=None, writes=()):
    return SimpleNamespace(
        engine_state={"_next_action": next_action or {}},
        action_log=[
            {
                "domain": "climate",
                "service": "set_temperature",
                "ts": dt.datetime.fromisoformat(ts),
                "data": {"temperature": value},
            }
            for ts, value in writes
        ],
        event_log=[],
        callback_errors=[],
    )


def _field(path, value, at="2026-07-13T16:35:00"):
    return {"at": at, "expect": "field_equals", "field": f"engine_state._next_action.{path}", "value": value}


class TestCardText:
    def test_temperature_rendered_in_celsius(self):
        res = _result({"hold": {"briefing_hvac_row": "HVAC Mode: Cool at 24\u00b0C"}})
        assert (
            cj.check_assertion(res, _field("hold.briefing_hvac_row", "HVAC Mode: Cool at 76\u00b0F")) == "field_equals"
        )

    def test_fahrenheit_text_still_fails_exactly_in_fahrenheit_judge(self):
        res = _result({"hold": {"briefing_hvac_row": "HVAC Mode: Cool at 75\u00b0F"}})
        assert outcomes.check_assertion(res, _field("hold.briefing_hvac_row", "HVAC Mode: Cool at 76\u00b0F")) is False
        res = _result({"hold": {"briefing_hvac_row": "HVAC Mode: Cool at 76\u00b0F"}})
        assert (
            outcomes.check_assertion(res, _field("hold.briefing_hvac_row", "HVAC Mode: Cool at 76\u00b0F"))
            == "field_equals"
        )

    def test_range_keeps_one_unit_at_the_end(self):
        res = _result({"hold": {"status": "then back to the comfort band 19\u201326\u00b0C"}})
        exp = "then back to the comfort band 66\u201378\u00b0F"
        assert cj.check_assertion(res, _field("hold.status", exp)) == "field_equals"

    def test_a_different_temperature_does_not_match(self):
        res = _result({"hold": {"briefing_hvac_row": "HVAC Mode: Cool at 22\u00b0C"}})
        assert cj.check_assertion(res, _field("hold.briefing_hvac_row", "HVAC Mode: Cool at 76\u00b0F")) is False

    def test_words_must_still_match(self):
        res = _result({"text": "Close the windows before bed, about 17\u00b0C by morning."})
        assert (
            cj.check_assertion(res, _field("text", "Open the windows before bed, about 63\u00b0F by morning.")) is False
        )

    def test_a_setpoint_step_shows_as_either_neighbouring_degree(self):
        # 80 F is 26.67 C: the thermostat holds 26.5 or 27.0, a card writes 26 or 27.
        for shown in ("26", "27"):
            res = _result({"text": f"pre-cooling to {shown}\u00b0C"})
            assert cj.check_assertion(res, _field("text", "pre-cooling to 80\u00b0F")) == "field_equals"
        assert (
            cj.check_assertion(
                _result({"text": "pre-cooling to 25\u00b0C"}), _field("text", "pre-cooling to 80\u00b0F")
            )
            is False
        )

    def test_dict_and_list_values_recurse(self):
        res = _result({"next_automation": {"action": "Bedtime \u2014 heat setback to 18\u00b0C", "time": "10:30 PM"}})
        exp = {"action": "Bedtime \u2014 heat setback to 64\u00b0F", "time": "10:30 PM"}
        assert cj.check_assertion(res, _field("next_automation", exp)) == "field_equals"
        exp_bad = {"action": "Bedtime \u2014 heat setback to 64\u00b0F", "time": "10:45 PM"}
        assert cj.check_assertion(res, _field("next_automation", exp_bad)) is False

    def test_twelve_hour_clock_times_are_exact(self):
        res = _result({"text": "4:15 PM"})
        assert cj.values_equal("4:20 PM", "4:15 PM", "engine_state._next_action.tou_window.start") is False
        assert cj.check_assertion(res, _field("text", "4:15 PM")) == "field_equals"


class TestTemperatureNumbers:
    def test_threshold_within_one_step(self):
        res = _result({"hold": {"thresholds": [60.0, 83.3]}})
        assert cj.check_assertion(res, _field("hold.thresholds", [60.0, 83.0])) == "field_equals"

    def test_threshold_two_steps_away_fails(self):
        res = _result({"hold": {"thresholds": [60.0, 85.0]}})
        assert cj.check_assertion(res, _field("hold.thresholds", [60.0, 83.0])) is False

    def test_other_numbers_stay_exact(self):
        assert cj.values_equal(3, 4, "engine_state._next_action.count") is False
        assert cj.values_equal(3.0, 3.0, "engine_state._next_action.count") is True


class TestLeadTimes:
    def test_tou_window_start_within_tolerance(self):
        path = "engine_state._next_action.tou_window.start"
        assert cj.values_equal("13:37", "13:39", path)
        assert not cj.values_equal("13:37", "13:45", path)

    def test_only_lead_rows_of_ca_steps_get_tolerance(self):
        path = "engine_state._next_action.timeline.ca_steps"
        exp = ["13:40 precool_start", "22:30 sleep_band"]
        assert cj.values_equal(exp, ["13:41 precool_start", "22:30 sleep_band"], path)
        assert not cj.values_equal(exp, ["13:40 precool_start", "22:31 sleep_band"], path)

    def test_lead_time_tolerance_does_not_apply_elsewhere(self):
        assert not cj.values_equal("13:37", "13:39", "engine_state._next_action.other")


class TestSetpoints:
    def _assert(self, expect, **kw):
        return {"at": "2026-07-13T16:15:00", "expect": expect, **kw}

    def test_setpoint_writes_within_one_step(self):
        res = _result(writes=[("2026-07-13T16:15:00", 83.3)])
        a = self._assert("setpoint_writes", since="2026-07-13T16:14:59", values=[83.0])
        assert cj.check_assertion(res, a) == "setpoint_writes"
        res = _result(writes=[("2026-07-13T16:15:00", 82.4)])
        assert cj.check_assertion(res, a) == "setpoint_writes"

    def test_setpoint_writes_wrong_value_count_or_size_fails(self):
        a = self._assert("setpoint_writes", since="2026-07-13T16:14:59", values=[83.0])
        assert cj.check_assertion(_result(writes=[("2026-07-13T16:15:00", 80.6)]), a) is False
        assert cj.check_assertion(_result(), a) is False
        two = _result(writes=[("2026-07-13T16:15:00", 83.3), ("2026-07-13T16:15:00", 83.3)])
        assert cj.check_assertion(two, a) is False

    def test_empty_values_still_asserts_no_write(self):
        a = self._assert("setpoint_writes", since="2026-07-13T16:14:59", values=[])
        assert cj.check_assertion(_result(), a) == "setpoint_writes"
        assert cj.check_assertion(_result(writes=[("2026-07-13T16:15:00", 83.3)]), a) is False

    def test_commanded_setpoint_at(self):
        res = _result(writes=[("2026-07-13T15:00:00", 68.0), ("2026-07-13T16:00:00", 62.6)])
        assert cj.check_assertion(res, self._assert("commanded_setpoint_at", value=63.0)) == "commanded_setpoint_at"
        assert cj.check_assertion(res, self._assert("commanded_setpoint_at", value=68.0)) is False

    def test_fahrenheit_judge_stays_exact(self):
        res = _result(writes=[("2026-07-13T16:15:00", 83.3)])
        a = self._assert("setpoint_writes", since="2026-07-13T16:14:59", values=[83.0])
        assert outcomes.check_assertion(res, a) is False


class TestDelegation:
    def test_other_assertion_types_use_the_same_judge(self):
        res = _result()
        a = {"at": "2026-07-13T16:15:00", "expect": "hvac_mode_writes", "since": "2026-07-13T16:14:59", "values": []}
        assert cj.check_assertion(res, a) == outcomes.check_assertion(res, a) == "hvac_mode_writes"

    def test_missing_field_fails(self):
        assert cj.check_assertion(_result(), _field("nope.nothing", None)) is False


class TestReplayVariant:
    def test_variant_sets_unit_and_rounding_without_touching_the_original(self):
        sc = {"config": {"comfort_heat": 70}, "events": []}
        v = celsius_variant(sc, "up")
        assert v["config"]["temp_unit"] == "celsius" and v["sim_sensor_rounding"] == "up"
        assert "temp_unit" not in sc["config"] and "sim_sensor_rounding" not in sc
        assert "sim_sensor_rounding" not in celsius_variant(sc)

    def test_roundings_try_nearest_first(self):
        assert SENSOR_ROUNDINGS[0] == "nearest" and set(SENSOR_ROUNDINGS) == {"nearest", "up", "down"}

    def test_every_listed_scenario_has_a_reason(self):
        assert all(r.strip() for r in NOT_COMPARABLE_IN_CELSIUS.values())


class TestHarnessBoundary:
    def test_sensor_reading_rounds_to_the_neighbouring_tenth_on_request(self):
        from tools.sim_harness.run_production import _from_entity_unit, _to_entity_unit

        # 74.0 F is 23.33 C: a 0.1 C sensor reports 23.3 (73.94 F) or 23.4 (74.12 F).
        nearest = SimpleNamespace(sim_temp_unit="celsius", sim_sensor_rounding="nearest")
        up = SimpleNamespace(sim_temp_unit="celsius", sim_sensor_rounding="up")
        down = SimpleNamespace(sim_temp_unit="celsius", sim_sensor_rounding="down")
        assert _to_entity_unit(nearest, 74.0) == 23.3
        assert _to_entity_unit(up, 74.0) == 23.4
        assert _to_entity_unit(down, 74.0) == 23.3
        assert _from_entity_unit(up, 23.4) == pytest.approx(74.12, abs=0.01)

    def test_setpoint_rounds_to_the_thermostat_step_whatever_the_sensor_mode(self):
        from tools.sim_harness.run_production import _to_entity_unit

        up = SimpleNamespace(sim_temp_unit="celsius", sim_sensor_rounding="up")
        assert _to_entity_unit(up, 76.0, step=0.5) == 24.5  # 24.44 C

    def test_fahrenheit_run_passes_every_value_through(self):
        from tools.sim_harness.run_production import _from_entity_unit, _to_entity_unit

        for fake in (SimpleNamespace(sim_temp_unit="fahrenheit", sim_sensor_rounding="up"), SimpleNamespace()):
            assert _to_entity_unit(fake, 74.0) == 74.0
            assert _to_entity_unit(fake, 76.0, step=0.5) == 76.0
            assert _from_entity_unit(fake, 69.62) == 69.62


# --- Sensor-rounding overrides: explicit, reasoned, and only falling (no automatic retry) ----------------------------

_GOLDEN_DIR = __import__("pathlib").Path(__file__).resolve().parent.parent / "tools" / "simulations" / "golden"


class TestSensorRoundingOverrides:
    def test_every_override_names_a_golden_and_a_valid_rounding_with_a_reason(self):
        for name, (rounding, why) in SENSOR_ROUNDING_OVERRIDES.items():
            assert (_GOLDEN_DIR / f"{name}.json").is_file(), name
            assert rounding in SENSOR_ROUNDINGS[1:], name
            assert len(why) > 20, name

    def test_simulate_has_no_automatic_rounding_retry(self):
        # A failure on the scenario's own reading must stay a failure: retrying other roundings would let a real
        # Celsius regression pass.
        src = (_GOLDEN_DIR.parent.parent / "simulate.py").read_text(encoding="utf-8")
        assert "SENSOR_ROUNDINGS[1:]" not in src

    @pytest.mark.parametrize("name", sorted(SENSOR_ROUNDING_OVERRIDES))
    def test_override_is_still_needed_and_still_sufficient(self, name):
        from tools.simulate import run_scenario_production

        path = _GOLDEN_DIR / f"{name}.json"
        assert run_scenario_production(path, "golden", unit="celsius")["passed"] is True
        # Stale guard: if the nearest reading passes too, the override is no longer needed and must be removed.
        nearest = run_scenario_production(path, "golden", unit="celsius", rounding_overrides=False)
        assert nearest["passed"] is False
