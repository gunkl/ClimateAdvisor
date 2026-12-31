"""The heat-or-cool choice in a file of its own (Issue #2153): what a restart keeps and what the coordinator passes in.

Occupant view: after an update the house still knows that cooling ran an hour ago, so it does not start the furnace on a
morning that is only settling.
"""

from __future__ import annotations

from custom_components.climate_advisor.engine_inputs import CoordinatorEngineInputs, decide_sync
from tests.test_comfort_settling_guard import _make_engine
from tests.test_pre_cool import _make_classification
from tools.sim_harness.build_coordinator import build_headless_coordinator

# As version 1.1.29 wrote it, before the choice left automation.py.
_SAVED_BY_1_1_29 = {
    "last_hvac_heating_active": "2026-11-02T06:10:00+00:00",
    "last_hvac_cooling_active": "2026-11-01T15:20:00-05:00",
    "deliberate_commands": {
        "heat": {"ts": "2026-11-02T04:00:00+00:00", "reason": "tou"},
        "cool": {"ts": "2026-11-02T03:00:00+00:00", "reason": "pre_cool"},
    },
    "last_fan_active": "2026-11-01T22:00:00+00:00",
    "last_natvent_active": "2026-11-01T21:00:00+00:00",
    "comfort_holds": [
        {
            "start_ts": "2026-11-02T05:00:00+00:00",
            "end_ts": None,
            "end_reason": None,
            "candidate_family": "heating",
            "zone": "breach",
            "max_depth_f": 0.7,
            "tolerance_f": 2.0,
            "model_confidence": None,
        }
    ],
}


def test_the_state_saved_by_1_1_29_is_read_and_written_unchanged():
    engine = _make_engine(indoor=70.0, mode="heat")
    engine.restore_state(dict(_SAVED_BY_1_1_29))
    saved = engine.get_serializable_state()
    assert {key: saved.get(key) for key in _SAVED_BY_1_1_29} == _SAVED_BY_1_1_29
    assert engine.heat_or_cool.last_hvac_cooling_active == "2026-11-01T15:20:00-05:00"


class _Lookups(CoordinatorEngineInputs):
    """The engine's own source of facts; it notes every time the engine asks it."""

    asked = 0

    def build_facts(self, now):
        self.asked += 1
        return super().build_facts(now)


def test_a_question_to_the_part_uses_the_facts_the_coordinator_passed_in():
    """``engine_inputs.decide`` hands the facts to the object the method belongs to, which is now the part."""
    coord, *_ = build_headless_coordinator()
    engine = coord.automation_engine
    engine._inputs = _Lookups(coord)
    today = _make_classification()
    engine.heat_or_cool.preview_comfort_family(today)
    assert engine.inputs.asked > 0  # nobody passed facts in
    engine.inputs.asked = 0
    decide_sync(coord, engine.heat_or_cool.preview_comfort_family, today)
    assert engine.inputs.asked == 0
