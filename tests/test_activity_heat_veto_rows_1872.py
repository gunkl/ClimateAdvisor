"""Issue #1872: the Activity rows for the heat-side fan-start refusals render what the occupant needs to read.

Occupant view: when Climate Advisor does not start the whole-house fan on a cold morning, the Activity Report says why
in plain words with the numbers behind it (forecast high and outdoor temperature, minutes of heating, or the
temperature where the fan would switch off), and an old or partial row never shows the opposite reason.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

if "homeassistant" not in sys.modules:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

import custom_components.climate_advisor.ai_skills_context as _act_mod  # noqa: E402


def _render(event: str, payload: dict) -> tuple[str, str]:
    ev, st = _act_mod.EVENT_RENDERERS[event](payload, "fahrenheit")
    return str(ev), str(st)


class TestNoCoolingDay:
    def test_full_row(self) -> None:
        ev, st = _render(
            "nat_vent_no_cooling_day_skip",
            {"forecast_high": 48.0, "outdoor_temp": 44.4, "indoor_temp": 69.6, "floor": 68.0, "comfort_cool": 74.0},
        )
        assert "no cooling needed" in ev and "48" in ev and "44" in ev
        assert "-> floor 68" in st

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"forecast_high": 48.0},
            {"forecast_high": "x", "outdoor_temp": 44.0},
            {"indoor_temp": 70.0, "floor": "x"},
        ],
    )
    def test_partial_rows_never_say_too_warm(self, payload: dict) -> None:
        ev, st = _render("nat_vent_no_cooling_day_skip", payload)
        assert "too warm" not in ev
        assert "no cooling needed" in ev


class TestRecentHeat:
    def test_house_was_heated(self) -> None:
        ev, st = _render(
            "nat_vent_recent_heat_skip",
            {
                "heating_minutes": 59.5,
                "window_h": 3.0,
                "occupant_heat": False,
                "indoor_temp": 66.0,
                "outdoor_temp": 58.0,
            },
        )
        assert "being heated" in ev and "60 min" in ev and "3 h" in ev
        assert "66" in st and "58" in st

    def test_occupant_heat(self) -> None:
        ev, _st = _render("nat_vent_recent_heat_skip", {"heating_minutes": 12, "window_h": 3, "occupant_heat": True})
        assert "you turned the heat on" in ev and "12 min" in ev

    @pytest.mark.parametrize(
        "payload",
        [{}, {"heating_minutes": "x", "window_h": 3}, {"indoor_temp": "x", "outdoor_temp": 50.0}],
    )
    def test_partial_rows(self, payload: dict) -> None:
        ev, st = _render("nat_vent_recent_heat_skip", payload)
        assert "being heated" in ev


class TestFloorImminent:
    def test_at_the_cycle_off_point(self) -> None:
        ev, st = _render(
            "nat_vent_floor_imminent_skip",
            {"time_to_floor_hr": 0.0, "indoor_temp": 69.6, "comfort_heat": 70.0, "rate_source": None},
        )
        assert "where the fan would switch off" in ev and "70" in ev
        assert "-> floor 70" in st

    def test_physics_with_the_learned_rate(self) -> None:
        ev, st = _render(
            "nat_vent_floor_imminent_skip",
            {
                "time_to_floor_hr": 0.42,
                "indoor_temp": 70.4,
                "comfort_heat": 68.0,
                "vent_rate": 0.3,
                "rate_source": "k_vent_fan",
            },
        )
        assert "0.42" in ev
        assert "fan rate 0.300/h (learned fan rate)" in st

    @pytest.mark.parametrize(
        ("source", "word"), [("k_vent_window", "learned window rate"), ("default", "default rate")]
    )
    def test_rate_sources(self, source: str, word: str) -> None:
        _ev, st = _render(
            "nat_vent_floor_imminent_skip", {"time_to_floor_hr": 0.5, "vent_rate": 0.1, "rate_source": source}
        )
        assert word in st

    def test_bad_numbers_fall_back(self) -> None:
        ev, st = _render(
            "nat_vent_floor_imminent_skip",
            {"time_to_floor_hr": "x", "indoor_temp": "x", "comfort_heat": 68.0, "k_passive": "x", "vent_rate": "x"},
        )
        assert "floor imminent" in ev
        assert "fan rate" not in st

    def test_rows_recorded_before_1872_still_read(self) -> None:
        """An old row (k_passive, no rate) at time 0 is not relabelled as the cycle-off case."""
        ev, st = _render(
            "nat_vent_floor_imminent_skip",
            {"time_to_floor_hr": 0.0, "indoor_temp": 67.0, "comfort_heat": 66.0, "k_passive": -0.2},
        )
        assert "switch off" not in ev
        assert "k_passive=-0.2000" in st


def test_floor_row_without_a_time() -> None:
    ev, st = _render("nat_vent_floor_imminent_skip", {"indoor_temp": 69.0, "comfort_heat": 70.0})
    assert "floor imminent" in ev and "-> floor 70" in st
