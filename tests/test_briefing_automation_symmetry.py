"""Regression tests for Issue #847's nat_vent_cutoff_reason phrasing, narrowed by
Issue #849 (see TestBriefingAutomationSymmetry's class docstring for the full
history of that narrowing).

This is the 4th round of fixes on this exact bug class (#428/#430, #518, #528,
#535/#788/#814/#817/#818 all touched briefing/Next-Automation nat-vent wording or
timing without leaving behind an enforcement test). Per the approved plan
(use-the-mob-look-joyful-elephant.md, "Tests" + "Observability & Regression-
Proofing" #2/#3), this file is that enforcement mechanism:

1. TestBriefingAutomationSymmetry — originally fed one shared nat_vent_plan-shaped
   dict to both _warm_day_plan()/_mild_day_plan() (briefing.py) and
   _compute_next_automation_action() (coordinator.py) and required the two outputs
   to agree in REASON FRAMING (comfort_floor vs outdoor_rise). Issue #849 removed
   the Next Automation card as a consumer of this phrase entirely (occupant-action
   ontology violation — the card told the occupant to close/reopen windows, which
   CA cannot do), so this class now verifies briefing-internal consistency only:
   _warm_day_plan() and _mild_day_plan() must still agree with each other and with
   the shared helper, for both WARM and MILD day types.
2. TestBriefingStalenessOnCutoffDrift — reproduces the exact reported scenario: a
   frozen "sent" briefing baked in a comfort_floor/8AM cutoff; the live
   window_advice.plan has since moved to outdoor_rise/11AM with no day_type or
   today_high change. _maybe_regenerate_briefing_for_drift() must now return True
   (a third staleness trigger on nat_vent_cutoff/nat_vent_cutoff_reason drift) —
   pre-fix, the function only checks day_type and today_high, so this is expected
   to FAIL until Craftsman-Impl's staleness trigger lands.

Marker note (TestBriefingAutomationSymmetry): Craftsman-Impl landed the shared
helper as `describe_nat_vent_cutoff_reason(reason)` in `nat_vent_plan.py`, exactly
as the plan's Approach §1 proposed:
  "comfort_floor"      -> "since indoor's already down to your comfort floor" (Issue #869;
                           was "to hold the heat in" when this test was written)
  "outdoor_rise"/None  -> "before outdoor air warms past indoor"
`_warm_day_plan()`/`_mild_day_plan()` (briefing.py, conversational sentence) both
call this same function and embed its return value verbatim into their own
sentence shape — so this test imports the real helper and asserts its actual
output string appears in the briefing text, rather than guessing a marker. This
is stronger than a loose semantic check: it fails if either call site ever stops
routing through the shared helper, not just if the wording happens to diverge.
"""

from __future__ import annotations

import types
from datetime import UTC, datetime, time
from unittest.mock import MagicMock, patch

import pytest

from custom_components.climate_advisor.briefing import _gather_briefing_facts, _mild_day_plan, _warm_day_plan
from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import DAY_TYPE_MILD, DAY_TYPE_WARM
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.nat_vent_plan import describe_nat_vent_cutoff_reason

# ---------------------------------------------------------------------------
# Shared fixture builders
# ---------------------------------------------------------------------------

DEFAULT_WAKE = time(6, 30)
DEFAULT_SLEEP = time(22, 30)
COMFORT_HEAT = 70.0
COMFORT_COOL = 75.0


def _make_classification(day_type: str, today_high: float, today_low: float = 50.0) -> DayClassification:
    return DayClassification(
        day_type=day_type,
        trend_direction="stable",
        trend_magnitude=1.0,
        today_high=today_high,
        today_low=today_low,
        tomorrow_high=today_high,
        tomorrow_low=today_low,
    )


# Issue #1231: the briefing resolves close times against "now", and this file builds its cutoffs on 2026-05-11.
_TEST_NOW = datetime(2026, 5, 11, 6, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _frozen_briefing_now(frozen_now):
    frozen_now(_TEST_NOW)


def _facts(c, **events):
    cfg = {
        "comfort_heat": COMFORT_HEAT,
        "comfort_cool": COMFORT_COOL,
        "setback_heat": 60.0,
        "setback_cool": 80.0,
        "sleep_time": DEFAULT_SLEEP,
        "wake_time": DEFAULT_WAKE,
    }
    return _gather_briefing_facts(c, cfg, now=_TEST_NOW, **events)


def _warm_plan(c, warm_events=None, **kw):
    return _warm_day_plan(c, _facts(c, warm_events=warm_events), warm_events=warm_events, **kw)


def _mild_plan(c, mild_events=None, **kw):
    return _mild_day_plan(c, _facts(c, mild_events=mild_events), mild_events=mild_events, **kw)


def _shared_nat_vent_plan(reason: str, cutoff: datetime) -> dict:
    """Build one nat_vent_plan-shaped dict — the exact shape compute_nat_vent_plan()
    returns (nat_vent_plan.py) — reused identically by both the briefing call sites
    and coord.window_advice.plan below, so both consumers really are reading the SAME
    fact, not two independently-constructed fixtures that happen to look similar."""
    return {
        "nat_vent_cutoff": cutoff,
        "nat_vent_cutoff_reason": reason,
        "comfort_floor_crossing_time": cutoff if reason == "comfort_floor" else None,
        "ceiling_breach_time": None,
        "precool_start_time": None,
        "any_nat_vent_window": True,
        "evening_open_time": None,
    }


# ---------------------------------------------------------------------------
# Item 3: briefing-internal symmetry (narrowed by Issue #849 — see class docstring)
# ---------------------------------------------------------------------------


class TestBriefingAutomationSymmetry:
    """Issue #847 originally required TWO consumers of nat_vent_cutoff_reason —
    the briefing text (_warm_day_plan()/_mild_day_plan(), briefing.py) and the
    "Next Automation" status card (_compute_next_automation_action(),
    coordinator.py) — to agree in REASON FRAMING (comfort_floor vs
    outdoor_rise), because both consumers used to say something about the
    cutoff and had drifted into contradicting each other (the reported
    screenshot: briefing said "hold the heat in" while the card unconditionally
    said "Outdoor will stop helping").

    Issue #849 removed the Next Automation card as a consumer of this phrase
    entirely: the nat-vent-cutoff candidate told the occupant to close/reopen
    windows, an action CA cannot execute (no window actuator) — an occupant-
    action ontology violation, not a wording bug #847's phrasing fix could ever
    have made correct. The card no longer says anything about the cutoff, full
    stop, so the card-side half of this test's original contract is now
    permanently unsatisfiable by design and was removed here.

    The symmetry guarantee now needs to hold only for the one remaining
    consumer — the briefing itself, which still has two call sites (WARM day's
    _warm_day_plan() and MILD day's _mild_day_plan()) that must agree with each
    other and with the shared describe_nat_vent_cutoff_reason() helper
    (nat_vent_plan.py) for the same nat_vent_plan fact. That is what these
    tests assert.
    """

    @pytest.mark.parametrize("day_type", [DAY_TYPE_WARM, DAY_TYPE_MILD])
    def test_comfort_floor_reason_consistent_in_briefing(self, day_type):
        c = _make_classification(day_type, today_high=80 if day_type == DAY_TYPE_WARM else 68)
        cutoff = datetime(2026, 5, 11, 14, 0, 0, tzinfo=UTC)
        plan = _shared_nat_vent_plan("comfort_floor", cutoff)
        expected_phrase = describe_nat_vent_cutoff_reason("comfort_floor")

        lines = _warm_plan(c, warm_events=plan) if day_type == DAY_TYPE_WARM else _mild_plan(c, mild_events=plan)
        briefing_text = "\n".join(lines)

        assert expected_phrase in briefing_text, (
            f"briefing ({day_type}) should use the shared comfort_floor phrase"
            f" {expected_phrase!r} — got: {briefing_text!r}"
        )

    @pytest.mark.parametrize("day_type", [DAY_TYPE_WARM, DAY_TYPE_MILD])
    def test_outdoor_rise_reason_consistent_in_briefing(self, day_type):
        c = _make_classification(day_type, today_high=80 if day_type == DAY_TYPE_WARM else 68)
        cutoff = datetime(2026, 5, 11, 14, 0, 0, tzinfo=UTC)
        plan = _shared_nat_vent_plan("outdoor_rise", cutoff)
        expected_phrase = describe_nat_vent_cutoff_reason("outdoor_rise")
        comfort_floor_phrase = describe_nat_vent_cutoff_reason("comfort_floor")

        lines = _warm_plan(c, warm_events=plan) if day_type == DAY_TYPE_WARM else _mild_plan(c, mild_events=plan)
        briefing_text = "\n".join(lines)

        assert expected_phrase in briefing_text, (
            f"briefing ({day_type}) should use the shared outdoor_rise phrase"
            f" {expected_phrase!r} — got: {briefing_text!r}"
        )
        assert comfort_floor_phrase not in briefing_text


# ---------------------------------------------------------------------------
# Item 5: #430 live sanity-check fallback
# ---------------------------------------------------------------------------


class TestComfortFloorLiveSanityCheckFallback:
    """Closes #430 (filed alongside #428/#535, never fixed): a comfort_floor reason
    computed from the FORECAST curve must not be asserted as text if LIVE readings
    at render time no longer support it — outdoor has already risen above indoor,
    so the comfort-floor risk the sentence is about to describe is stale. Both
    _warm_day_plan() and _mild_day_plan() now accept current_indoor_temp/
    current_outdoor_temp and cross-check via free_cooling_direction_ok() (the same
    #428 guard, temperature.py) before emitting the comfort_floor phrase — falling
    back to the outdoor_rise phrase instead of stating a claim that's no longer
    live.
    """

    @pytest.mark.parametrize("day_type", [DAY_TYPE_WARM, DAY_TYPE_MILD])
    def test_stale_comfort_floor_falls_back_to_outdoor_rise_wording(self, day_type):
        c = _make_classification(day_type, today_high=80 if day_type == DAY_TYPE_WARM else 68)
        cutoff = datetime(2026, 5, 11, 14, 0, 0, tzinfo=UTC)
        plan = _shared_nat_vent_plan("comfort_floor", cutoff)
        comfort_floor_phrase = describe_nat_vent_cutoff_reason("comfort_floor")
        outdoor_rise_phrase = describe_nat_vent_cutoff_reason("outdoor_rise")

        # Live readings: outdoor (80°F) has already risen above indoor (70°F) —
        # free_cooling_direction_ok(80, 70) is False, so the comfort_floor risk
        # this forecast-derived reason describes is no longer live at render time.
        kwargs = {"current_indoor_temp": 70.0, "current_outdoor_temp": 80.0}
        if day_type == DAY_TYPE_WARM:
            lines = _warm_plan(c, warm_events=plan, **kwargs)
        else:
            lines = _mild_plan(c, mild_events=plan, **kwargs)
        text = "\n".join(lines)

        assert comfort_floor_phrase not in text, (
            f"briefing ({day_type}) asserted a stale comfort_floor claim — outdoor"
            f" has already risen above indoor by render time, so this should have"
            f" fallen back to outdoor_rise wording. Got: {text!r}"
        )
        assert outdoor_rise_phrase in text, (
            f"briefing ({day_type}) should fall back to the outdoor_rise phrase"
            f" when the live sanity check fails — got: {text!r}"
        )

    @pytest.mark.parametrize("day_type", [DAY_TYPE_WARM, DAY_TYPE_MILD])
    def test_live_comfort_floor_still_uses_comfort_floor_wording(self, day_type):
        """Control case: when live readings still support the comfort_floor risk
        (outdoor still cooler than indoor), the phrase must NOT be downgraded —
        confirms the fallback in the test above is actually conditional on the live
        check, not a blanket suppression."""
        c = _make_classification(day_type, today_high=80 if day_type == DAY_TYPE_WARM else 68)
        cutoff = datetime(2026, 5, 11, 14, 0, 0, tzinfo=UTC)
        plan = _shared_nat_vent_plan("comfort_floor", cutoff)
        comfort_floor_phrase = describe_nat_vent_cutoff_reason("comfort_floor")

        # Live readings: outdoor (55°F) is still well below indoor (70°F) — the
        # comfort_floor risk is still live.
        kwargs = {"current_indoor_temp": 70.0, "current_outdoor_temp": 55.0}
        if day_type == DAY_TYPE_WARM:
            lines = _warm_plan(c, warm_events=plan, **kwargs)
        else:
            lines = _mild_plan(c, mild_events=plan, **kwargs)
        text = "\n".join(lines)

        assert comfort_floor_phrase in text, (
            f"briefing ({day_type}) should still use the comfort_floor phrase when"
            f" the live sanity check passes — got: {text!r}"
        )


# ---------------------------------------------------------------------------
# Item 4: staleness regression — the exact reported scenario
# ---------------------------------------------------------------------------

REGEN_FULL = "Full briefing (regenerated)"
REGEN_SHORT = "TLDR (regenerated)"


def _side_effect_regen(**kwargs):
    if kwargs.get("verbosity") == "tldr_only":
        return REGEN_SHORT
    return REGEN_FULL


class TestBriefingStalenessOnCutoffDrift:
    """Issue #847 bug 1: a briefing generated early in the day can bake in a
    comfort_floor cutoff at 8 AM; by later cycles the live window_advice.plan
    has moved to an outdoor_rise cutoff at 11 AM (the comfort-floor risk
    resolved) — but _maybe_regenerate_briefing_for_drift() pre-fix only checks
    day_type and today_high, neither of which changed, so the frozen briefing
    text never catches up. This reproduces exactly that scenario and asserts
    the function now returns True — expected to FAIL until Craftsman-Impl adds
    the third (nat_vent_cutoff/nat_vent_cutoff_reason) staleness trigger."""

    def _make_coord(self):
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.config = {
            "comfort_heat": 70,
            "comfort_cool": 75,
            "setback_heat": 60,
            "setback_cool": 80,
            "wake_time": "06:30",
            "sleep_time": "22:30",
        }

        coord._briefing_sent_today = True
        coord._briefing_day_type = DAY_TYPE_WARM
        coord._briefing_today_high = 80
        coord._last_briefing = "Old briefing — hold the heat in at 8:00 AM"
        coord._last_briefing_short = "Old TLDR"
        coord._automation_enabled = True

        # Bug-1 setup: bake the comfort_floor/8AM cutoff into the "sent" briefing's
        # frozen fields, per the task's instruction to set the _briefing_* frozen
        # fields directly rather than driving a full _build_briefing_text() call
        # for the baseline. These attributes don't exist on pre-fix
        # ClimateAdvisorCoordinator instances, but setting them directly on this
        # bare instance is harmless pre-fix (the pre-fix method simply never reads
        # them) and becomes load-bearing once Craftsman-Impl's staleness trigger
        # lands.
        coord._briefing_nat_vent_cutoff = datetime(2026, 5, 11, 8, 0, 0, tzinfo=UTC)
        coord._briefing_nat_vent_cutoff_reason = "comfort_floor"

        coord.automation_engine = MagicMock()
        coord.automation_engine._grace_active = False
        coord.automation_engine._last_resume_source = None

        coord.learning = MagicMock()
        coord.learning.generate_suggestions.return_value = []
        coord.learning.get_thermal_model.return_value = {}

        coord._get_indoor_temp = MagicMock(return_value=None)
        coord._occupancy_mode = "home"
        coord._last_predicted_indoor = []
        coord._current_classification = None
        # Issue #847/#430: _build_briefing_text() now reads self.data for the live
        # outdoor-temp sanity check threaded into _warm_day_plan()/_mild_day_plan().
        # A bare object.__new__() instance has no DataUpdateCoordinator.data yet.
        coord.data = {}
        # Issue #948: _build_briefing_text() now calls the real
        # get_hvac_runtime_today() -> _runtime_today_for_mode("heat"), which reads
        # self._today_record and self._hvac_on_since directly — neither exists on
        # this bare object.__new__() instance since __init__ never ran. Set the
        # minimal state the real method needs (no session in progress, no today
        # record yet) rather than weakening the production code.
        coord._today_record = None
        coord._hvac_on_since = None

        # Live plan has since moved: outdoor_rise/11AM. No day_type or today_high
        # change — this is the crux of the reported bug.
        coord.window_advice._plan = _shared_nat_vent_plan("outdoor_rise", datetime(2026, 5, 11, 11, 0, 0, tzinfo=UTC))

        coord._build_briefing_text = types.MethodType(ClimateAdvisorCoordinator._build_briefing_text, coord)
        coord._maybe_regenerate_briefing_for_drift = types.MethodType(
            ClimateAdvisorCoordinator._maybe_regenerate_briefing_for_drift, coord
        )
        return coord

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_regen,
    )
    def test_nat_vent_cutoff_reason_drift_triggers_regeneration(self, mock_gen, mock_pred, mock_outdoor):
        coord = self._make_coord()
        # day_type and today_high are UNCHANGED from the frozen briefing — only
        # the nat_vent_plan reason/time moved. Pre-fix this must return False
        # (neither of the two existing triggers fires); post-fix it must return
        # True.
        coord._current_classification = _make_classification(DAY_TYPE_WARM, today_high=80)

        regenerated = coord._maybe_regenerate_briefing_for_drift()

        assert regenerated is True, (
            "Live nat_vent_plan moved from comfort_floor/8AM to outdoor_rise/11AM"
            " with no day_type/today_high change — this must trigger a briefing"
            " regeneration (Issue #847 bug 1) so the displayed text doesn't stay"
            " stale for hours. Pre-fix this correctly returns False, which is the"
            " bug being reproduced here."
        )
