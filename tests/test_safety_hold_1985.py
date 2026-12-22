"""Issue #1985: the shared "hold at the safety limit instead of truly off" helpers (``safety_hold.py``, pure).

Occupant view: a thermostat set to Off while nobody is home is truly off while another thermostat can do the job;
when nobody else can heat (cool), its heating (cooling) edge is held at the lowest (highest) safe temperature so a
dead Wi-Fi or Home Assistant never leaves the house unprotected. #1984 reuses the same hold for its peak hours.
"""

from __future__ import annotations

import pytest

from custom_components.climate_advisor import safety_hold as sh
from custom_components.climate_advisor import source_router as sr
from custom_components.climate_advisor.source_router import SourceView

MAIN = "climate.daikin"
SECOND = "climate.boiler"
SPLIT = ("off", "heat", "cool", "heat_cool")
BOILER = ("off", "heat")


def _views(main_modes=SPLIT, second_modes=BOILER, main_up=True, second_up=True):
    return {
        MAIN: SourceView(MAIN, main_up, "off", main_modes),
        SECOND: SourceView(SECOND, second_up, "off", second_modes),
    }


class TestSafetyHold:
    def test_edges(self):
        assert sh.SafetyHold().edges is None and not sh.SafetyHold().any
        assert sh.SafetyHold(heat=True).edges == "heat"
        assert sh.SafetyHold(cool=True).edges == "cool"
        assert sh.SafetyHold(heat=True, cool=True).edges == "both"

    def test_merge_is_an_or_with_ordered_reasons(self):
        a = sh.SafetyHold(heat=True, reasons=(sh.HOLD_PEAK_OFF,))
        b = sh.SafetyHold(cool=True, reasons=(sr.HOLD_AWAY_OFF,))
        m = a.merge(b)
        assert (m.heat, m.cool, m.reasons) == (True, True, (sr.HOLD_AWAY_OFF, sh.HOLD_PEAK_OFF))

    def test_merge_holds(self):
        assert sh.merge_holds([None, None]) is None
        assert sh.merge_holds([None, sh.SafetyHold()]) is None
        assert sh.merge_holds([sh.SafetyHold(heat=True), None]) == sh.SafetyHold(heat=True)


class TestHeldEdges:
    def test_no_hold_is_unchanged(self):
        assert sh.held_edges(62.0, 80.0, None, (55.0, 85.0)) == (62.0, 80.0)
        assert sh.held_edges(62.0, 80.0, sh.SafetyHold(), (55.0, 85.0)) == (62.0, 80.0)

    @pytest.mark.parametrize(
        ("hold", "expected"),
        [
            (sh.SafetyHold(heat=True), (55.0, 80.0)),
            (sh.SafetyHold(cool=True), (62.0, 85.0)),
            (sh.SafetyHold(heat=True, cool=True), (55.0, 85.0)),
        ],
    )
    def test_a_held_edge_becomes_the_safety_limit(self, hold, expected):
        assert sh.held_edges(62.0, 80.0, hold, (55.0, 85.0)) == expected

    def test_a_held_edge_never_moves_inward(self):
        # a band already wider than the limits (vacation 50/90) keeps its own edges
        assert sh.held_edges(50.0, 90.0, sh.SafetyHold(heat=True, cool=True), (55.0, 85.0)) == (50.0, 90.0)

    def test_active_edge(self):
        both = sh.SafetyHold(heat=True, cool=True)
        assert sh.held_active_edge(both, "cool", "ceiling") == "ceiling"
        assert sh.held_active_edge(both, "heat", "ceiling") == "floor"
        assert sh.held_active_edge(None, "heat", "ceiling") == "ceiling"


class TestStrategy:
    def test_unknown_or_missing_is_the_default(self):
        assert sh.away_strategy({}, "away_strategy_main") == sh.AWAY_STRATEGY_SETBACK
        assert sh.away_strategy({"away_strategy_main": "bogus"}, "away_strategy_main") == sh.AWAY_STRATEGY_SETBACK
        assert sh.DEFAULT_AWAY_STRATEGY == sh.AWAY_STRATEGY_SETBACK

    @pytest.mark.parametrize(
        ("strategy", "away", "vacation"),
        [
            (sh.AWAY_STRATEGY_SETBACK, False, False),
            (sh.AWAY_STRATEGY_OFF_VACATION, False, True),
            (sh.AWAY_STRATEGY_OFF_AWAY_VACATION, True, True),
        ],
    )
    def test_off_while(self, strategy, away, vacation):
        assert sh.off_while(strategy, "away") is away
        assert sh.off_while(strategy, "vacation") is vacation
        assert sh.off_while(strategy, "home") is False
        assert sh.off_while(strategy, "guest") is False

    def test_away_off_sources(self):
        cfg = {"away_strategy_main": "off_vacation", "away_strategy_second": "off_away_vacation"}
        assert sh.away_off_sources(cfg, "away", main=MAIN, second=SECOND) == frozenset({SECOND})
        assert sh.away_off_sources(cfg, "vacation", main=MAIN, second=SECOND) == frozenset({MAIN, SECOND})
        assert sh.away_off_sources(cfg, "vacation", main=MAIN, second=None) == frozenset({MAIN})
        assert sh.away_off_sources(cfg, "home", main=MAIN, second=SECOND) == frozenset()


class TestRouterHelpers:
    def test_boiler_off_with_the_split_carrying_both_families(self):
        off = frozenset({SECOND})
        assert sh.away_off_source_modes(off, _views()) == {SECOND: None}

    def test_split_off_with_a_heat_only_boiler_is_held_out_of_heat_only(self):
        off = frozenset({MAIN})
        # the boiler cannot cool: the split must still cool (at the safety maximum)
        assert sh.away_off_source_modes(off, _views()) == {MAIN: sh.FAMILY_MODES["heat"]}

    def test_both_off_holds_nobody_out(self):
        assert sh.away_off_source_modes(frozenset({MAIN, SECOND}), _views()) == {}

    def test_an_unavailable_other_thermostat_still_counts_by_its_modes(self):
        # its last-known modes stand; the outage itself is the release check's job
        assert sh.away_off_source_modes(frozenset({SECOND}), _views(main_up=False)) == {SECOND: None}

    def test_away_off_hold(self):
        off = frozenset({MAIN})
        assert sh.away_off_hold(off, {"heat": [SECOND], "cool": [MAIN]}) == sh.SafetyHold(
            heat=False, cool=True, reasons=(sr.HOLD_AWAY_OFF,)
        )
        assert sh.away_off_hold(off, {"heat": [SECOND], "cool": [SECOND]}) is None
        assert sh.away_off_hold(frozenset(), {"heat": [MAIN], "cool": [MAIN]}) is None


class TestSourceHoldModes:
    def test_a_hold_with_modes_counts_only_for_those_jobs(self):
        router = sr.SourceRouter(MAIN, SECOND)
        router.set_hold(sr.SourceHold(MAIN, sr.HOLD_AWAY_OFF, modes=sh.FAMILY_MODES["heat"]))
        assert MAIN in router.held_out("both", "heat")
        assert MAIN not in router.held_out("both", "cool")

    def test_a_hold_without_modes_counts_for_every_job(self):
        router = sr.SourceRouter(MAIN, SECOND)
        router.set_hold(sr.SourceHold(SECOND, sr.HOLD_AWAY_OFF))
        assert SECOND in router.held_out("both", "heat") and SECOND in router.held_out("both", "cool")

    def test_changing_the_modes_is_a_change(self):
        router = sr.SourceRouter(MAIN, SECOND)
        assert router.set_hold(sr.SourceHold(MAIN, sr.HOLD_AWAY_OFF, modes=sh.FAMILY_MODES["heat"])) is True
        assert router.set_hold(sr.SourceHold(MAIN, sr.HOLD_AWAY_OFF, modes=sh.FAMILY_MODES["heat"])) is False
        assert router.set_hold(sr.SourceHold(MAIN, sr.HOLD_AWAY_OFF)) is True


class TestReleaseRow:
    _IN = sr.LimitInputs(
        heat_threshold_f=68.0, cool_threshold_f=76.0, safety_low_f=55.0, safety_high_f=85.0, margin_f=4
    )

    @pytest.mark.parametrize("policy", sr.BACKUP_TAKEOVER_OPTIONS)
    def test_released_only_past_the_safety_limits_whatever_the_policy(self, policy):
        assert sr.release_limit(sr.HOLD_AWAY_OFF, policy, "heat", self._IN) == sr.ReleaseLimit(55.0, None, "safety")
        assert sr.release_limit(sr.HOLD_AWAY_OFF, policy, "cool", self._IN) == sr.ReleaseLimit(None, 85.0, "safety")

    def test_an_off_job_never_releases(self):
        assert sr.release_limit(sr.HOLD_AWAY_OFF, "immediate", "off", self._IN) is None
