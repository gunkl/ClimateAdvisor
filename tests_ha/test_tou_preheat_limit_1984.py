"""Real-HA tests for Issue #1984: the assistant knows each time-of-use schedule's pre-heat / pre-cool limit.

Occupant story: someone asks "why didn't the house pre-heat before the evening peak?". check_setup re-runs the schedule
editor's warning on each saved schedule (a limit at or below the heating temperature means no pre-heat), and while a
limited pre-heat holds the thermostat describe_zone says the temperature it is limited to.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.climate_advisor import feature_states, llm

_CONFIG = {
    "temp_unit": "celsius",
    "comfort_heat": 69.8,
    "comfort_cool": 75.2,
    "schedules": [
        {"id": "s", "name": "Peak", "days": ["mon"], "start": "17:00", "end": "20:00", "cost_tag": "high"},
        {
            "id": "t",
            "name": "Morning",
            "days": ["mon"],
            "start": "07:00",
            "end": "09:00",
            "cost_tag": "high",
            "preheat_max": 69.8,
            "precool_min": 72.0,
        },
    ],
}


def test_check_setup_re_runs_the_warning_on_each_saved_schedule() -> None:
    (problem,) = llm._schedule_limit_problems(_CONFIG, {})
    assert problem["check"] == "tou_preheat_limit_low" and problem["schedule"] == "Morning"
    assert problem["setting"] == "preheat_max"


def test_an_unreadable_schedule_is_skipped() -> None:
    assert llm._schedule_limit_problems({**_CONFIG, "schedules": [{"id": "broken"}]}, {}) == []


def test_describe_zone_names_the_limit_while_a_limited_bank_holds() -> None:
    coord = SimpleNamespace(
        target_band=SimpleNamespace(
            current_hold_payload=lambda: {"kind": "tou_bank", "mode": "heat", "target": 22.0, "limited": True}
        )
    )
    assert feature_states._tou_bank_limited(coord) == {"preheat_limited_to": 22.0}
    coord.target_band.current_hold_payload = lambda: {
        "kind": "tou_bank",
        "mode": "cool",
        "target": 23.0,
        "limited": True,
    }
    assert feature_states._tou_bank_limited(coord) == {"precool_limited_to": 23.0}
    coord.target_band.current_hold_payload = lambda: {"kind": "tou_bank", "mode": "cool", "target": 23.0}
    assert feature_states._tou_bank_limited(coord) is None
    coord.target_band.current_hold_payload = MagicMock(side_effect=RuntimeError)
    assert feature_states._tou_bank_limited(coord) is None
