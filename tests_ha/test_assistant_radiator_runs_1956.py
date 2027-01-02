"""Real-HA test for Issue #1956: describe_zone tells what a radiator / underfloor zone learned from its heating runs.

Occupant story: someone asks the assistant "how much does my underfloor heating overshoot?". On a radiator or
underfloor zone describe_zone carries ``radiator_runs``: the runs watched, how many were undisturbed, the average
overshoot in the zone's unit, the minutes to the peak and the learned correction; a forced-air zone has no such field.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor import feature_states


def _view(**over: Any) -> dict[str, Any]:
    return {
        "runs": 12,
        "clean_runs": 9,
        "mean_overshoot": 0.42,
        "mean_time_to_peak_min": 38.0,
        "overshoot_k": 1.12,
        "overshoot_k_learned": True,
        "early_stop_fraction": 0.75,
        "unit": "°F",
        **over,
    }


def test_the_runs_and_what_was_learned() -> None:
    out = feature_states._radiator_runs(SimpleNamespace(emitter=SimpleNamespace(runs_view=_view)))
    assert out == {
        "runs_watched": 12,
        "undisturbed_runs": 9,
        "average_overshoot": "0.42°F",
        "minutes_to_peak": 38.0,
        "overshoot_correction": 1.12,
        "overshoot_correction_learned": True,
        "bedtime_early_stop_fraction": 0.75,
    }


def test_nothing_measured_yet_and_a_forced_air_zone() -> None:
    out = feature_states._radiator_runs(
        SimpleNamespace(
            emitter=SimpleNamespace(runs_view=lambda: _view(mean_overshoot=None, mean_time_to_peak_min=None))
        )
    )
    assert out is not None and "average_overshoot" not in out and "minutes_to_peak" not in out
    assert feature_states._radiator_runs(SimpleNamespace(emitter=SimpleNamespace(runs_view=lambda: None))) is None
    assert feature_states._radiator_runs(SimpleNamespace()) is None


# Issue #1956 (v1.0.69/70): "is the overshoot control doing anything right now?" on a radiator / underfloor zone.


def _coordinator(view: dict[str, Any] | None) -> SimpleNamespace:
    return SimpleNamespace(
        automation_engine=SimpleNamespace(radiator=SimpleNamespace(coast_adjustment_view=lambda: view))
    )


def test_radiant_overshoot_control_off_and_idle() -> None:
    out = feature_states._radiant_overshoot(_coordinator(None), {"heating_system": "radiators"})
    assert out == {"enabled": False, "acting": None}


def test_radiant_overshoot_control_acting_in_the_zones_unit() -> None:
    view = {"reason": "overshoot", "lowered_by_f": 1.0, "until": "14:35"}
    config = {"heating_system": "underfloor", "emitter_overshoot_control": True, "temp_unit": "celsius"}
    out = feature_states._radiant_overshoot(_coordinator(view), config)
    assert out["enabled"] is True
    assert out["acting"]["reason"] == "overshoot" and out["acting"]["until"] == "14:35"
    assert out["acting"]["unit"] == "°C" and out["acting"]["lowered_by"] == pytest.approx(0.6, abs=0.05)
    bedtime = feature_states._radiant_overshoot(
        _coordinator(dict(view, reason="bedtime")), {"emitter_overshoot_control": True}
    )
    assert bedtime["acting"]["reason"] == "bedtime" and bedtime["acting"]["unit"] == "°F"
    assert bedtime["acting"]["lowered_by"] == pytest.approx(1.0)
