"""Issue #1983 (PR B): source holds in the pure router, "this source may not run now".

Occupant story (Sergio, #1983): a Daikin split (in use) and a pellet boiler share a living room. The Daikin drops off
Wi-Fi for 40 seconds; before #1983 the next command went straight to the boiler, which started and burned pellets
for nothing. Now the boiler is HELD while the Daikin is silent: every plan the router makes keeps the Daikin as the
lead, so a command lands on it (and an offline thermostat drops it, exactly as a one-thermostat zone's would).

These are the router's own rules: with no hold the plan is exactly the plan before #1983 (a frozen copy of the old
function is the oracle, over every selection, availability, mode and capability); a takeover hold counts only while
the held source would stand in for the missing one; Both ignores it; a lift lets a held source through until a named
source is back.
"""

from __future__ import annotations

import itertools
import sys
from datetime import UTC, datetime

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import source_router as sr  # noqa: E402

NOW = datetime(2026, 12, 22, 7, 0, tzinfo=UTC)
DAIKIN = "climate.daikin"  # main: heats and cools
BOILER = "climate.boiler"  # second: heats only
SPLIT_MODES = frozenset({"off", "heat", "cool", "heat_cool", "dry", "fan_only"})
BOILER_MODES = frozenset({"off", "heat", "auto"})
HEAT_ONLY = frozenset({"off", "heat"})


def _old_plan_for(selection, views, main, second, mode):
    """Frozen copy of ``plan_for`` before Issue #1983 (the oracle for "no holds changes nothing")."""
    order = sr.order_for(selection, main, second)
    usable = [e for e in order if views.get(e) is not None and views[e].available]
    preferred = usable[0] if usable else order[0]
    if mode == sr.MODE_OFF:
        return sr.SourcePlan(mode, (), preferred)
    capable = [e for e in usable if views[e].can_do(mode)]
    active = tuple(capable) if selection == sr.HEAT_SOURCE_BOTH else tuple(capable[:1])
    if not active:
        return sr.SourcePlan(mode, (preferred,), preferred)
    return sr.SourcePlan(mode, active, active[0])


def _view(entity, *, ok=True, mode="off", modes=SPLIT_MODES):
    return sr.SourceView(entity, ok, mode if ok else None, frozenset(modes) if ok else frozenset())


def _views(*, daikin_ok=True, boiler_ok=True, daikin_modes=SPLIT_MODES, boiler_modes=BOILER_MODES):
    return {
        DAIKIN: _view(DAIKIN, ok=daikin_ok, modes=daikin_modes),
        BOILER: _view(BOILER, ok=boiler_ok, modes=boiler_modes),
    }


def _takeover(held=BOILER, missing=DAIKIN):
    return sr.SourceHold(held, sr.HOLD_TAKEOVER, stands_in_for=missing, since=NOW)


_MODE_SETS = (SPLIT_MODES, BOILER_MODES, frozenset(), frozenset({"off", "cool"}))


@pytest.mark.parametrize(
    ("selection", "mode", "main_ok", "second_ok", "main_modes", "second_modes"),
    list(
        itertools.product(
            sr.HEAT_SOURCE_OPTIONS, ("heat", "cool", "off", "dry"), (True, False), (True, False), _MODE_SETS, _MODE_SETS
        )
    ),
)
def test_no_hold_plans_exactly_as_before(selection, mode, main_ok, second_ok, main_modes, second_modes):
    views = {
        DAIKIN: sr.SourceView(DAIKIN, main_ok, "off" if main_ok else None, main_modes),
        BOILER: sr.SourceView(BOILER, second_ok, "off" if second_ok else None, second_modes),
    }
    old = _old_plan_for(selection, views, DAIKIN, BOILER, mode)
    assert sr.plan_for(selection, views, DAIKIN, BOILER, mode) == old
    assert sr.plan_for(selection, views, DAIKIN, BOILER, mode, (), {}, ()) == old
    # a hold that does not count (Both, or the held source would not stand in) changes nothing either
    if selection == sr.HEAT_SOURCE_BOTH:
        assert sr.plan_for(selection, views, DAIKIN, BOILER, mode, (_takeover(),), {}) == old


def test_the_silent_daikin_stays_the_lead_while_the_boiler_is_held():
    views = _views(daikin_ok=False)
    held = sr.plan_for("main", views, DAIKIN, BOILER, "heat", (_takeover(),), {DAIKIN: SPLIT_MODES})
    assert held == sr.SourcePlan("heat", (DAIKIN,), DAIKIN)  # the command goes to the Daikin, never the boiler
    assert sr.plan_for("main", views, DAIKIN, BOILER, "heat").lead == BOILER  # without the hold: the old leak


def test_off_keeps_the_missing_source_as_the_lead():
    plan = sr.plan_for("main", _views(daikin_ok=False), DAIKIN, BOILER, "off", (_takeover(),), {})
    assert plan == sr.SourcePlan("off", (), DAIKIN)


def test_a_takeover_hold_counts_only_while_the_held_source_would_stand_in():
    hold = _takeover()
    # Main: the Daikin comes first, so the boiler would stand in for it
    assert sr.holds_in_force("main", [hold], DAIKIN, BOILER, "heat", {}) == {BOILER}
    # Second: the boiler is the selected one, so it is not standing in for anyone
    assert sr.holds_in_force("second", [hold], DAIKIN, BOILER, "heat", {}) == frozenset()
    # Both: no hold ever
    assert sr.holds_in_force("both", [hold], DAIKIN, BOILER, "heat", {}) == frozenset()
    # a hold on the missing source itself never counts
    odd = sr.SourceHold(DAIKIN, sr.HOLD_TAKEOVER, stands_in_for=DAIKIN)
    assert sr.holds_in_force("main", [odd], DAIKIN, BOILER, "heat", {}) == frozenset()


def test_choosing_the_held_source_explicitly_runs_it_at_once():
    views = _views(daikin_ok=False)
    plan = sr.plan_for("second", views, DAIKIN, BOILER, "heat", (_takeover(),), {DAIKIN: SPLIT_MODES})
    assert plan.lead == BOILER and plan.active == (BOILER,)
    both = sr.plan_for("both", views, DAIKIN, BOILER, "heat", (_takeover(),), {DAIKIN: SPLIT_MODES})
    assert both.active == (BOILER,)


def test_a_takeover_hold_counts_only_for_a_job_the_missing_source_can_do():
    # The heat-only boiler is the main source and drops out; cooling is the Daikin's job anyway, so it is not held
    hold = sr.SourceHold(DAIKIN, sr.HOLD_TAKEOVER, stands_in_for=BOILER)
    known = {BOILER: HEAT_ONLY}
    views = {BOILER: _view(BOILER, ok=False), DAIKIN: _view(DAIKIN)}
    assert sr.holds_in_force("main", [hold], BOILER, DAIKIN, "cool", known) == frozenset()
    assert sr.plan_for("main", views, BOILER, DAIKIN, "cool", [hold], known).lead == DAIKIN
    # heating is the boiler's job: the Daikin is held for it
    assert sr.holds_in_force("main", [hold], BOILER, DAIKIN, "heat", known) == {DAIKIN}
    assert sr.plan_for("main", views, BOILER, DAIKIN, "heat", [hold], known).lead == BOILER
    # Off always counts (the missing source can always be off)
    assert sr.holds_in_force("main", [hold], BOILER, DAIKIN, "off", known) == {DAIKIN}


def test_unknown_modes_hold_every_job():
    hold = _takeover()
    for known in ({}, {DAIKIN: frozenset()}):
        for mode in ("heat", "cool", "dry", "off"):
            assert sr.holds_in_force("main", [hold], DAIKIN, BOILER, mode, known) == {BOILER}


def test_a_hold_without_a_missing_source_always_counts_unless_lifted():
    away = sr.SourceHold(BOILER, "away_off")
    for selection in sr.HEAT_SOURCE_OPTIONS:
        assert sr.holds_in_force(selection, [away], DAIKIN, BOILER, "heat", {}) == {BOILER}
    assert sr.holds_in_force("main", [away], DAIKIN, BOILER, "heat", {}, lifted={BOILER}) == frozenset()


def test_every_allowed_source_unavailable_leads_with_the_first_allowed():
    away = sr.SourceHold(DAIKIN, "away_off")
    plan = sr.plan_for("main", _views(daikin_ok=False, boiler_ok=False), DAIKIN, BOILER, "heat", [away], {})
    assert plan == sr.SourcePlan("heat", (BOILER,), BOILER)
    both_held = [away, sr.SourceHold(BOILER, "away_off")]
    plan = sr.plan_for("second", _views(), DAIKIN, BOILER, "heat", both_held, {})
    assert plan == sr.SourcePlan("heat", (BOILER,), BOILER)  # never empty: the order's first, as before


# --------------------------------------------------------------------------------------------- the router state


def _router():
    return sr.SourceRouter(DAIKIN, BOILER)


def test_router_holds_keep_the_silent_lead_and_clear_when_it_is_back():
    router = _router()
    router.note_job("main", _views(), "heat")
    assert router.lead == DAIKIN
    assert router.set_hold(_takeover()) is True
    assert router.set_hold(_takeover()) is False  # the same hold again: unchanged (keeps its start)
    assert router.hold(BOILER, sr.HOLD_TAKEOVER).since == NOW
    plan = router.note_job("main", _views(daikin_ok=False), "heat")
    assert plan.lead == DAIKIN and router.lead == DAIKIN  # remembered: the Daikin can heat
    assert router.held_out("main", "heat") == {BOILER}
    assert router.holds() == (_takeover(),)
    ended = router.clear_holds_for(DAIKIN)
    assert ended == [_takeover()] and router.holds() == ()
    assert router.refresh("main", _views(daikin_ok=False)).lead == BOILER  # released: the boiler takes over
    assert router.clear_hold(BOILER, sr.HOLD_TAKEOVER) is False


def test_the_router_remembers_the_modes_a_source_reported_while_it_was_available():
    router = sr.SourceRouter(BOILER, DAIKIN)  # the heat-only boiler is the main source
    router.plan("main", {BOILER: _view(BOILER, modes=HEAT_ONLY), DAIKIN: _view(DAIKIN)}, "heat")
    router.set_hold(sr.SourceHold(DAIKIN, sr.HOLD_TAKEOVER, stands_in_for=BOILER))
    gone = {BOILER: _view(BOILER, ok=False), DAIKIN: _view(DAIKIN)}
    assert router.plan("main", gone, "cool").lead == DAIKIN  # the boiler never cooled: the Daikin does it
    assert router.plan("main", gone, "heat").lead == BOILER  # heating waits for the boiler


def test_a_new_hold_on_a_running_source_turns_it_off_once():
    router = _router()
    views = {DAIKIN: _view(DAIKIN, mode="heat"), BOILER: _view(BOILER, mode="heat", modes=BOILER_MODES)}
    router.note_job("second", views, "heat")  # the boiler leads
    assert router.lead == BOILER
    router.set_hold(sr.SourceHold(BOILER, "away_off"))
    plan = router.refresh("second", views)
    assert plan.lead == DAIKIN
    assert router.off_targets(plan, views, NOW) == [BOILER]  # a new epoch: turned off once
    assert router.off_targets(plan, views, NOW) == []


def test_a_held_source_in_grace_is_left_alone():
    router = _router()
    views = {DAIKIN: _view(DAIKIN, mode="heat"), BOILER: _view(BOILER, mode="heat", modes=BOILER_MODES)}
    router.note_job("main", views, "heat")
    router.start_grace(BOILER, NOW, 600)
    router.set_hold(sr.SourceHold(BOILER, "away_off"))
    plan = router.refresh("main", views)
    assert router.off_targets(plan, views, NOW) == []  # the user's change is theirs


def test_a_lift_lets_a_held_source_through_until_a_named_source_is_back():
    router = _router()
    router.set_hold(sr.SourceHold(BOILER, "away_off"))
    gone = _views(daikin_ok=False)
    assert router.plan("main", gone, "heat").lead == DAIKIN
    assert router.lift(BOILER, frozenset({DAIKIN})) is True
    assert router.lift(BOILER, frozenset({DAIKIN})) is False
    assert router.lifted() == {BOILER}
    assert router.plan("main", gone, "heat").lead == BOILER  # let through
    router.plan("main", _views(), "heat")  # the Daikin is back
    assert router.lifted() == frozenset()
    assert router.plan("main", gone, "heat").lead == DAIKIN  # held again


def test_clearing_the_holds_of_a_returning_source_also_ends_its_lifts():
    router = _router()
    router.lift(BOILER, frozenset({DAIKIN}))
    router.set_hold(sr.SourceHold(BOILER, "away_off"))
    assert router.clear_holds_for(DAIKIN) == []  # the away hold does not wait for the Daikin
    assert router.lifted() == frozenset()
    assert router.holds() == (sr.SourceHold(BOILER, "away_off"),)


def test_initialize_honours_a_hold_set_before_start():
    router = _router()
    router.set_hold(_takeover())
    plan = router.initialize("main", _views(daikin_ok=False))
    assert plan.lead == DAIKIN and router.lead == DAIKIN
    assert BOILER in router._handled  # off already: nothing is re-sent


def test_the_default_delay_is_the_old_fixed_confirmation():
    from custom_components.climate_advisor.const import DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS

    assert float(DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS) == sr.SOURCE_FAILOVER_CONFIRM_S == 120.0
