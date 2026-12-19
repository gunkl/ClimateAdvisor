"""Real-HA test for Issue #1956: describe_zone tells what a radiator / underfloor zone learned from its heating runs.

Occupant story: someone asks the assistant "how much does my underfloor heating overshoot?". On a radiator or
underfloor zone describe_zone carries ``radiator_runs``: the runs watched, how many were undisturbed, the average
overshoot in the zone's unit, the minutes to the peak and the learned correction; a forced-air zone has no such field.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custom_components.climate_advisor import llm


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
    out = llm._radiator_runs(SimpleNamespace(emitter_runs_view=_view))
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
    out = llm._radiator_runs(
        SimpleNamespace(emitter_runs_view=lambda: _view(mean_overshoot=None, mean_time_to_peak_min=None))
    )
    assert out is not None and "average_overshoot" not in out and "minutes_to_peak" not in out
    assert llm._radiator_runs(SimpleNamespace(emitter_runs_view=lambda: None)) is None
    assert llm._radiator_runs(SimpleNamespace()) is None
