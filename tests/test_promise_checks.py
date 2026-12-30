"""Tests for the household-promise checks (Issue #1128, Step 3).

Every promise has a NEGATIVE CONTROL (a minimal history rebuilt from the bug that motivated it,
which must produce a Hit) and a COMPLIANT TWIN (the closest correct behavior, which must not).
Inputs are constructed from evidence records; outcomes are asserted. No production logic is
re-implemented here (DOCTRINE: never mirror the logic under test).
"""

from __future__ import annotations

import dataclasses
import sys
from datetime import UTC, datetime, timedelta

import pytest

if "homeassistant" not in sys.modules:
    from conftest import install_ha_stubs

    install_ha_stubs()

from custom_components.climate_advisor import invariant_watchdog as _iw  # noqa: E402
from custom_components.climate_advisor import promise_journal as _pj  # noqa: E402
from custom_components.climate_advisor.const import FAN_MODE_HVAC, FAN_MODE_WHOLE_HOUSE  # noqa: E402
from custom_components.climate_advisor.invariant_watchdog import (  # noqa: E402
    LEVEL_ALERT,
    PROMISES,
    SCOPE_HOME,
    SCOPE_TEST,
    SEVERITY_HARD,
    SEVERITY_WARNING,
    PromiseConfig,
    equipment,
    occupant_actions,
    run_promise_checks,
)
from custom_components.climate_advisor.promise_journal import (  # noqa: E402
    Command,
    PromiseInput,
    PromiseJournal,
    Reading,
    derive_episodes,
    mark_from_event,
)

T0 = datetime(2026, 7, 15, 14, 0, tzinfo=UTC)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def rd(minutes: float, **kw) -> Reading:
    base = {
        "hvac_mode": "cool",
        "hvac_action": "idle",
        "indoor_f": 72.0,
        "outdoor_f": 80.0,
        "forecast_high_f": 82.0,
        "setpoint_f": 74.0,
        "fan_on": False,
    }
    base.update(kw)
    return Reading(ts=at(minutes), **base)


def cmd(minutes: float, **kw) -> Command:
    base = {"target": "thermostat", "service": "set_hvac_mode", "origin": "ca", "indoor_f": 70.0}
    base.update(kw)
    return Command(ts=at(minutes), **base)


def events(*items):
    """(minutes, type, payload) -> marks."""
    return [mark_from_event(at(m), t, p) for m, t, p in items]


def make_input(readings=(), commands=(), marks=(), now=None, notices=()) -> PromiseInput:
    readings = tuple(sorted(readings, key=lambda r: r.ts))
    marks = tuple(sorted(marks, key=lambda m: m.ts))
    if now is None:
        stamps = [r.ts for r in readings] + [c.ts for c in commands] + [m.ts for m in marks]
        now = max(stamps) if stamps else T0
    return PromiseInput(
        now=now,
        latest=readings[-1] if readings else None,
        readings=readings,
        commands=tuple(commands),
        marks=marks,
        episodes=derive_episodes(marks, readings),
        observe_notices=tuple(notices),
    )


def hits_for(key: str, inp: PromiseInput, cfg: PromiseConfig | None = None, scope: str = SCOPE_TEST):
    return [h for h in run_promise_checks(inp, cfg or PromiseConfig(), scope=scope) if h.promise == key]


# ─────────────────────────────────────────────────────────────────────────────
# Registry and runner
# ─────────────────────────────────────────────────────────────────────────────
class TestRegistry:
    def test_every_promise_has_a_unique_key_and_a_known_severity(self):
        keys = [p.key for p in PROMISES]
        assert len(keys) == len(set(keys))
        assert {p.test_severity for p in PROMISES} <= {SEVERITY_HARD, SEVERITY_WARNING}

    def test_promise_five_has_a_second_clause(self):
        assert [p.label for p in PROMISES if p.number == 5] == ["5", "5b"]

    def test_only_the_mutex_and_the_sealed_house_promise_alert_at_home_today(self):
        assert [p.key for p in PROMISES if p.home_level == LEVEL_ALERT] == ["ac_whf_mutex", "whf_sealed"]

    def test_unknown_scope_is_rejected(self):
        with pytest.raises(ValueError):
            run_promise_checks(make_input(), PromiseConfig(), scope="elsewhere")

    def test_empty_input_reports_nothing(self):
        assert run_promise_checks(make_input(), PromiseConfig(), scope=SCOPE_TEST) == []

    def test_a_crashing_check_is_swallowed_at_home_but_raised_in_tests(self, monkeypatch):
        import custom_components.climate_advisor.invariant_watchdog as w

        def boom(inp, cfg):
            raise RuntimeError("broken check")

        spec = w.PromiseSpec(99, "boom", "99", boom, SEVERITY_HARD, w.LEVEL_LOG)
        monkeypatch.setattr(w, "PROMISES", (spec,))
        assert w.run_promise_checks(make_input(), PromiseConfig(), scope=SCOPE_HOME) == []
        with pytest.raises(RuntimeError):
            w.run_promise_checks(make_input(), PromiseConfig(), scope=SCOPE_TEST)

    def test_real_journal_window_feeds_the_checks_end_to_end(self):
        j = PromiseJournal()
        j.record_reading(rd(0, hvac_action="cooling", fan_on=True))
        w = j.window(at(1))
        hits = run_promise_checks(w, PromiseConfig(fan_mode=FAN_MODE_WHOLE_HOUSE), scope=SCOPE_HOME)
        assert [h.promise for h in hits] == ["ac_whf_mutex"]


class TestDerivedHelpers:
    def test_equipment_uses_reported_action(self):
        assert equipment(rd(0, hvac_action="heating")) == "heating"
        assert equipment(rd(0, hvac_action="off")) == "idle"
        assert equipment(rd(0, hvac_action="drying")) is None

    def test_equipment_is_unknown_when_action_is_missing(self):
        """Issue #1537, owner decision 2026-11-13: never infer heating/cooling from mode, fan, a missing action or
        room temperature ("Sims report hvac_action"). Without hvac_action the equipment state is unknown (None),
        whatever the mode, setpoint and room reading say -- including mode Off, which used to read as idle."""
        assert equipment(rd(0, hvac_action=None, hvac_mode="heat", indoor_f=66.0, setpoint_f=68.0)) is None
        assert equipment(rd(0, hvac_action=None, hvac_mode="heat", indoor_f=68.2, setpoint_f=68.0)) is None
        assert equipment(rd(0, hvac_action=None, hvac_mode="cool", indoor_f=80.0, setpoint_f=74.0)) is None
        assert equipment(rd(0, hvac_action=None, hvac_mode="off", indoor_f=60.0, setpoint_f=68.0)) is None
        assert equipment(rd(0, hvac_action="", hvac_mode="heat", indoor_f=60.0, setpoint_f=68.0)) is None
        assert equipment(rd(0, hvac_action=None, hvac_mode=None)) is None

    def test_occupant_action_is_a_change_with_no_nearby_ca_command(self):
        rs = [rd(0), rd(10, setpoint_f=70.0)]
        assert [(o.target, o.what) for o in occupant_actions(make_input(rs))] == [("thermostat", "setpoint")]

    def test_a_ca_command_just_before_the_change_explains_it(self):
        rs = [rd(0), rd(10, setpoint_f=70.0)]
        inp = make_input(rs, [cmd(10, service="set_temperature") if False else cmd(9.6)])
        assert occupant_actions(inp) == []

    def test_a_ca_command_to_the_other_device_does_not_explain_it(self):
        rs = [rd(0), rd(10, fan_on=True)]
        inp = make_input(rs, [cmd(9.9, target="thermostat")])
        assert [(o.target) for o in occupant_actions(inp)] == ["fan"]


# ─────────────────────────────────────────────────────────────────────────────
# P1 settling_flip  (past bugs: #821-#867, #1066, #1071, #1073)
# ─────────────────────────────────────────────────────────────────────────────
def _afternoon_cooling_then_heat(*, indoor, forecast=82.0, setpoint=68.0, with_cooling=True, ca_command=True):
    """AC cooled the house this afternoon; at 15:10 the thermostat goes to heat at the floor.

    ``indoor`` is the temperature when heating starts (comfort floor 68 F by default).
    """
    rs = [
        rd(0, hvac_action="cooling" if with_cooling else "idle", indoor_f=75.0, forecast_high_f=forecast),
        rd(20, hvac_action="idle", indoor_f=72.5, forecast_high_f=forecast),
        rd(
            70,
            hvac_mode="heat",
            hvac_action="heating",
            indoor_f=indoor,
            setpoint_f=setpoint,
            forecast_high_f=forecast,
        ),
    ]
    cs = [cmd(69.97, mode="heat")] if ca_command else []
    return make_input(rs, cs)


class TestP1SettlingFlip:
    def test_negative_control_1073_heat_on_a_shallow_dip_right_after_cooling(self):
        """#1073: the furnace started 1 F under the floor 50 min after the AC had cooled the house."""
        (h,) = hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.0))
        assert dict(h.evidence)["side"] == "heat"
        assert dict(h.evidence)["dip_f"] == pytest.approx(1.0)
        assert "should have waited" in h.detail and "heat started" in h.detail

    def test_twin_deep_dip_is_a_legitimate_furnace_start(self):
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=65.0)) == []

    def test_twin_dip_exactly_at_the_default_tolerance_is_not_flagged(self):
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=66.0)) == []

    def test_twin_no_cooling_in_the_window(self):
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.0, with_cooling=False)) == []

    def test_unreported_action_is_not_judged(self):
        """Issue #1537 (owner decision 2026-11-13): with no hvac_action the equipment is unknown, never guessed from
        the mode and room, so the #1073 shape on a thermostat that does not report its action is not judged."""
        inp = _afternoon_cooling_then_heat(indoor=67.0)
        rs = tuple(dataclasses.replace(r, hvac_action=None) for r in inp.readings)
        assert hits_for("settling_flip", make_input(rs, inp.commands)) == []

    @pytest.mark.parametrize(("was", "pressed"), [("heat", "cool"), ("cool", "heat")])
    def test_a_press_just_after_a_rewrite_of_the_other_mode_is_the_occupants(self, was, pressed):
        """Issue #2144 (nightly day 70007000126): CA re-sent the heat it already held, the occupant pressed Cool 10 s
        later, and the AC start was reported as CA's flip. And the mirror."""
        ran, starts = ("heating", "cooling") if was == "heat" else ("cooling", "heating")
        edge, room = (74.0, 74.5) if pressed == "cool" else (68.0, 67.5)
        sp = {"heat": 68.0, "cool": 74.0}
        mild = {"forecast_high_f": 68.0}  # neither side is the day's natural one, so both are judged

        def _day(sent: str):
            return make_input(
                [
                    rd(0, hvac_mode=was, hvac_action=ran, indoor_f=71.0, setpoint_f=sp[was], **mild),
                    rd(20, hvac_mode=was, hvac_action="idle", indoor_f=71.0, setpoint_f=sp[was], **mild),
                    rd(35.2, hvac_mode=pressed, hvac_action="idle", indoor_f=71.0, setpoint_f=edge, **mild),
                    rd(70, hvac_mode=pressed, hvac_action=starts, indoor_f=room, setpoint_f=edge, **mild),
                ],
                [cmd(35, mode=sent, setpoint_f=sp[sent])],
            )

        rewrite = _day(was)
        assert [(o.target, o.what) for o in occupant_actions(rewrite)][:1] == [("thermostat", "mode")]
        assert hits_for("settling_flip", rewrite) == []
        assert len(hits_for("settling_flip", _day(pressed))) == 1, "CA's own command into that mode is still judged"

    def test_twin_cooling_older_than_the_recency_window(self):
        rs = [
            rd(0, hvac_action="cooling", indoor_f=75.0),
            rd(30, hvac_action="idle", indoor_f=72.0),
            rd(160, hvac_mode="heat", hvac_action="heating", indoor_f=67.0, setpoint_f=68.0),
        ]
        assert hits_for("settling_flip", make_input(rs, [cmd(159.9, mode="heat")])) == []

    def test_twin_cool_native_day_is_exempt(self):
        """On a cold-forecast day heat is the day's natural side; production never holds it."""
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.0, forecast=45.0)) == []

    def test_twin_unknown_forecast_is_silent(self):
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.0, forecast=None)) == []

    def test_twin_setpoint_above_the_floor_is_a_deliberate_bank_not_a_floor_defense(self):
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.0, setpoint=71.0)) == []

    def test_twin_occupant_started_the_heat(self):
        """No CA command near the mode change: the occupant did it, so it is not CA's flip."""
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.0, ca_command=False)) == []

    def test_twin_open_thermostat_override_excuses_it(self):
        base = _afternoon_cooling_then_heat(indoor=67.0)
        marks = events((60, "override_detected", {"detected_mode": "heat"}))
        inp = make_input(base.readings, base.commands, marks)
        assert hits_for("settling_flip", inp) == []

    def test_shallow_zone_follows_a_configured_tight_tolerance(self):
        cfg = PromiseConfig.from_config(
            {f"comfort_deadband_{d}_f": 1.0 for d in ("hot", "warm", "mild", "cool", "cold")}
        )
        assert hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.0), cfg) == []
        assert len(hits_for("settling_flip", _afternoon_cooling_then_heat(indoor=67.8), cfg)) == 1

    def test_mirror_cool_clause_ac_on_a_shallow_overshoot_right_after_heat(self):
        """M1: the settling guard is symmetric; AC starting 1 F over the ceiling just after heat is the same bug."""
        rs = [
            rd(0, hvac_mode="heat", hvac_action="heating", indoor_f=66.0, setpoint_f=68.0, forecast_high_f=50.0),
            rd(20, hvac_mode="heat", hvac_action="idle", indoor_f=70.0, forecast_high_f=50.0),
            rd(70, hvac_mode="cool", hvac_action="cooling", indoor_f=75.0, setpoint_f=74.0, forecast_high_f=50.0),
        ]
        (h,) = hits_for("settling_flip", make_input(rs, [cmd(69.97, mode="cool")]))
        assert dict(h.evidence)["side"] == "cool" and "AC started" in h.detail

    def test_mirror_twin_hot_day_is_cool_native(self):
        rs = [
            rd(0, hvac_mode="heat", hvac_action="heating", indoor_f=66.0, setpoint_f=68.0, forecast_high_f=95.0),
            rd(20, hvac_mode="heat", hvac_action="idle", indoor_f=70.0, forecast_high_f=95.0),
            rd(70, hvac_mode="cool", hvac_action="cooling", indoor_f=75.0, setpoint_f=74.0, forecast_high_f=95.0),
        ]
        assert hits_for("settling_flip", make_input(rs, [cmd(69.97, mode="cool")])) == []

    def test_sleep_window_uses_the_sleep_floor(self):
        """At 02:00 the floor is the sleep floor (64), so 66 F is not a dip at all."""
        cfg = PromiseConfig.from_config({"sleep_time": "22:00", "wake_time": "06:00", "sleep_heat": 64.0})
        base = datetime(2026, 7, 16, 0, 0, tzinfo=UTC)
        rs = [
            Reading(base, "cool", "cooling", 75.0, 70.0, 82.0, 72.0, False),
            Reading(base + timedelta(minutes=20), "cool", "idle", 70.0, 70.0, 82.0, 72.0, False),
            Reading(base + timedelta(minutes=120), "heat", "heating", 66.0, 70.0, 82.0, 64.0, False),
        ]
        inp = make_input(rs, [Command(ts=base + timedelta(minutes=119, seconds=58), target="thermostat", service="x")])
        assert hits_for("settling_flip", inp, cfg) == []

    # ── Issue #1150 part A: the lookback stops at same-side equipment ──
    def _restart_after_earlier_heat(self, *, heat_run_between=True, ca_switched=False):
        """Seed 1012000093 shape: the AC ran, then a long in-family heat run, then idle, then a furnace restart.

        The restart is a normal furnace cycle: the opposite (cooling) run is behind a full heat run,
        so the 'flip' was already made (and was the occupant's) 100 minutes earlier.
        """
        run = "heating" if heat_run_between else "idle"
        rs = [
            rd(0, hvac_action="cooling", indoor_f=75.0),
            rd(13, hvac_action="cooling", indoor_f=72.0),
            rd(18, hvac_mode="heat", hvac_action=run, indoor_f=67.0, setpoint_f=68.0),
            rd(60, hvac_mode="heat", hvac_action=run, indoor_f=68.0, setpoint_f=68.0),
            rd(73, hvac_mode="heat", hvac_action="idle", indoor_f=68.5, setpoint_f=68.0),
            rd(100, hvac_mode="heat", hvac_action="idle", indoor_f=68.5, setpoint_f=68.0),
            rd(105, hvac_mode="heat", hvac_action="heating", indoor_f=67.5, setpoint_f=68.0),
        ]
        # The occupant (no CA command) started the first heat run, so only the restart is under test.
        # ``ca_switched``: CA, not the occupant, made the cool -> heat switch at minute 18.
        return make_input(rs, [cmd(17.97, mode="heat")] if ca_switched else [])

    def test_twin_1150_heat_restart_after_an_earlier_in_family_heat_run_is_not_a_flip(self):
        assert hits_for("settling_flip", self._restart_after_earlier_heat()) == []

    def test_1150_same_shape_without_the_intervening_heat_run_is_still_a_flip(self):
        """Revert-test: remove the heat run and the identical restart is a real flip, so part A is what silences it.

        CA makes the cool -> heat switch here; an occupant-made switch is excused (see the next test).
        """
        inp = self._restart_after_earlier_heat(heat_run_between=False, ca_switched=True)
        (h,) = hits_for("settling_flip", inp)
        assert dict(h.evidence)["side"] == "heat"

    def test_occupant_switch_into_heat_makes_the_flip_theirs(self):
        """Nightly seeds 12001000174 / 11005000249 (owner ruling 2026-11-08): the occupant switched cool -> heat
        after the AC ran and the thermostat stayed in heat; CA applying the floor once the grace ended is correct,
        so the later furnace start is the occupant's flip, not a settling failure."""
        assert hits_for("settling_flip", self._restart_after_earlier_heat(heat_run_between=False)) == []

    def test_mirror_occupant_switch_into_cool_makes_the_flip_theirs(self):
        kw = {"forecast_high_f": 50.0}
        rs = [
            rd(0, hvac_mode="heat", hvac_action="heating", indoor_f=66.0, setpoint_f=68.0, **kw),
            rd(13, hvac_mode="heat", hvac_action="idle", indoor_f=70.0, setpoint_f=68.0, **kw),
            rd(18, hvac_mode="cool", hvac_action="idle", indoor_f=73.0, setpoint_f=76.0, **kw),
            rd(60, hvac_mode="cool", hvac_action="idle", indoor_f=74.0, setpoint_f=74.0, **kw),
            rd(65, hvac_mode="cool", hvac_action="cooling", indoor_f=74.5, setpoint_f=74.0, **kw),
        ]
        assert hits_for("settling_flip", make_input(rs, [cmd(59.97, service="set_temperature", setpoint_f=74.0)])) == []
        (h,) = hits_for("settling_flip", make_input(rs, [cmd(17.97, mode="cool"), cmd(59.97, setpoint_f=74.0)]))
        assert dict(h.evidence)["side"] == "cool"

    def test_mirror_1150_ac_restart_after_an_earlier_cooling_run_is_not_a_flip(self):
        kw = {"forecast_high_f": 50.0}
        rs = [
            rd(0, hvac_mode="heat", hvac_action="heating", indoor_f=66.0, setpoint_f=68.0, **kw),
            rd(13, hvac_mode="heat", hvac_action="heating", indoor_f=68.0, setpoint_f=68.0, **kw),
            rd(18, hvac_mode="cool", hvac_action="cooling", indoor_f=75.0, setpoint_f=74.0, **kw),
            rd(60, hvac_mode="cool", hvac_action="cooling", indoor_f=74.0, setpoint_f=74.0, **kw),
            rd(73, hvac_mode="cool", hvac_action="idle", indoor_f=73.5, setpoint_f=74.0, **kw),
            rd(100, hvac_mode="cool", hvac_action="idle", indoor_f=73.5, setpoint_f=74.0, **kw),
            rd(105, hvac_mode="cool", hvac_action="cooling", indoor_f=74.5, setpoint_f=74.0, **kw),
        ]
        assert hits_for("settling_flip", make_input(rs, [])) == []

    def test_1150_a_same_side_run_whose_start_was_unjudgeable_does_not_hide_a_real_flip(self):
        """Verification finding: if the first furnace start after the AC could not be judged (forecast missing
        at that edge), the lookback must not stop at it -- the later restart still reports the flip."""
        rs = [
            rd(0, hvac_action="cooling", indoor_f=75.0),
            rd(13, hvac_action="idle", indoor_f=72.0),
            rd(20, hvac_mode="heat", hvac_action="heating", indoor_f=67.5, setpoint_f=68.0, forecast_high_f=None),
            rd(21, hvac_mode="heat", hvac_action="idle", indoor_f=67.6, setpoint_f=68.0),
            rd(50, hvac_mode="heat", hvac_action="heating", indoor_f=67.5, setpoint_f=68.0),
        ]
        (h,) = hits_for("settling_flip", make_input(rs, [cmd(19.97, mode="heat")]))
        assert dict(h.evidence)["side"] == "heat"

    def test_mirror_1150_unjudgeable_cooling_start_does_not_hide_a_real_flip(self):
        kw = {"forecast_high_f": 50.0}
        rs = [
            rd(0, hvac_mode="heat", hvac_action="heating", indoor_f=66.0, setpoint_f=68.0, **kw),
            rd(13, hvac_mode="heat", hvac_action="idle", indoor_f=70.0, **kw),
            rd(20, hvac_mode="cool", hvac_action="cooling", indoor_f=75.0, setpoint_f=74.0, forecast_high_f=None),
            rd(21, hvac_mode="cool", hvac_action="idle", indoor_f=74.9, setpoint_f=74.0, **kw),
            rd(50, hvac_mode="cool", hvac_action="cooling", indoor_f=75.0, setpoint_f=74.0, **kw),
        ]
        (h,) = hits_for("settling_flip", make_input(rs, [cmd(19.97, mode="cool")]))
        assert dict(h.evidence)["side"] == "cool"

    # ── Issue #1150 part B: occupant excuse anchored to CA's arming command (flag-gated, owner sign-off) ──
    def _occupant_then_ca_arms_then_furnace(self, *, arm_gap=25.0, occupant_to_furnace=37.0):
        """Seed 1012000221 shape: the occupant switched the thermostat off, CA armed heat ``arm_gap`` min
        later, and the furnace started ``occupant_to_furnace`` min after the occupant (outside the 30 min
        excuse measured to the furnace start)."""
        occupant = 25.0
        arm = occupant + arm_gap
        start = occupant + occupant_to_furnace
        assert start > arm
        rs = [
            rd(0, hvac_action="cooling", indoor_f=75.0),
            rd(15, hvac_action="idle", indoor_f=72.0),
            rd(occupant, hvac_mode="off", hvac_action="off", indoor_f=70.0, setpoint_f=68.0),
            rd(arm, hvac_mode="heat", hvac_action="idle", indoor_f=67.5, setpoint_f=68.0),
            rd(start, hvac_mode="heat", hvac_action="heating", indoor_f=67.0, setpoint_f=68.0),
        ]
        return make_input(rs, [cmd(arm, mode="heat")])

    def test_1150_anchor_flag_defaults_off_and_keeps_the_original_excuse(self):
        assert _iw.P1_EXCUSE_ANCHOR_ON_ARMING_COMMAND is False
        (h,) = hits_for("settling_flip", self._occupant_then_ca_arms_then_furnace())
        assert dict(h.evidence)["side"] == "heat"

    def test_1150_anchor_flag_on_excuses_when_the_occupant_spoke_within_30_min_of_the_arming_command(self, monkeypatch):
        monkeypatch.setattr(_iw, "P1_EXCUSE_ANCHOR_ON_ARMING_COMMAND", True)
        assert hits_for("settling_flip", self._occupant_then_ca_arms_then_furnace()) == []

    def test_1150_anchor_flag_on_does_not_excuse_when_the_occupant_was_over_30_min_before_the_command(
        self, monkeypatch
    ):
        monkeypatch.setattr(_iw, "P1_EXCUSE_ANCHOR_ON_ARMING_COMMAND", True)
        inp = self._occupant_then_ca_arms_then_furnace(arm_gap=31.0, occupant_to_furnace=40.0)
        assert len(hits_for("settling_flip", inp)) == 1

    def test_1150_anchor_flag_on_only_a_set_hvac_mode_into_the_family_counts_as_arming(self, monkeypatch):
        monkeypatch.setattr(_iw, "P1_EXCUSE_ANCHOR_ON_ARMING_COMMAND", True)
        base = self._occupant_then_ca_arms_then_furnace()
        other = make_input(base.readings, [cmd(50, service="set_temperature", mode="heat", setpoint_f=68.0)])
        assert len(hits_for("settling_flip", other)) == 1


# ─────────────────────────────────────────────────────────────────────────────
# P2 ac_whf_mutex  (#739, #748, #1057)
# ─────────────────────────────────────────────────────────────────────────────
class TestP2AcWhfMutex:
    WHF = PromiseConfig(fan_mode=FAN_MODE_WHOLE_HOUSE)

    def test_negative_control_ac_cooling_while_whf_runs(self):
        inp = make_input([rd(0, hvac_action="cooling", fan_on=True)])
        (h,) = hits_for("ac_whf_mutex", inp, self.WHF)
        assert h.kind == "state" and "must never run at the same time" in h.detail

    def test_twin_ac_idle(self):
        assert hits_for("ac_whf_mutex", make_input([rd(0, hvac_action="idle", fan_on=True)]), self.WHF) == []

    def test_twin_hvac_fan_archetype_coexists_with_the_compressor(self):
        inp = make_input([rd(0, hvac_action="cooling", fan_on=True)])
        assert hits_for("ac_whf_mutex", inp, PromiseConfig(fan_mode=FAN_MODE_HVAC)) == []

    def test_twin_unknown_fan_state(self):
        assert hits_for("ac_whf_mutex", make_input([rd(0, hvac_action="cooling", fan_on=None)]), self.WHF) == []

    def test_min_overlap_requires_a_sustained_overlap(self):
        cfg = PromiseConfig(fan_mode=FAN_MODE_WHOLE_HOUSE, p2_min_overlap_s=120.0)
        blip = [rd(0, hvac_action="idle", fan_on=True), rd(1, hvac_action="cooling", fan_on=True)]
        assert hits_for("ac_whf_mutex", make_input(blip), cfg) == []
        sustained = [
            rd(0, hvac_action="cooling", fan_on=True),
            rd(1, hvac_action="cooling", fan_on=True),
            rd(2.5, hvac_action="cooling", fan_on=True),
        ]
        assert len(hits_for("ac_whf_mutex", make_input(sustained), cfg)) == 1

    def test_only_the_latest_reading_matters(self):
        rs = [rd(0, hvac_action="cooling", fan_on=True), rd(5, hvac_action="idle", fan_on=True)]
        assert hits_for("ac_whf_mutex", make_input(rs), self.WHF) == []


# ─────────────────────────────────────────────────────────────────────────────
# P9 whf_sealed  (#1144: owner rule 1 -- the whole-house fan never runs on a sealed house)
# ─────────────────────────────────────────────────────────────────────────────
class TestP9WhfSealed:
    WHF = PromiseConfig(fan_mode=FAN_MODE_WHOLE_HOUSE)

    def test_negative_control_fan_runs_on_a_sealed_house_for_a_minute(self):
        inp = make_input([rd(0, fan_on=True, contacts_open=False), rd(1, fan_on=True, contacts_open=False)])
        (h,) = hits_for("whf_sealed", inp, self.WHF)
        assert h.kind == "state" and "closed" in h.detail

    def test_negative_control_the_incident_55_minutes(self):
        rs = [rd(m, fan_on=True, contacts_open=False) for m in range(0, 56, 5)]
        assert len(hits_for("whf_sealed", make_input(rs), self.WHF)) == 1

    def test_twin_a_short_run_inside_the_settle_and_grace_is_fine(self):
        inp = make_input([rd(0, fan_on=True, contacts_open=False), rd(0.5, fan_on=False, contacts_open=False)])
        assert hits_for("whf_sealed", inp, self.WHF) == []

    def test_twin_a_window_is_open(self):
        rs = [rd(m, fan_on=True, contacts_open=True) for m in range(0, 30, 5)]
        assert hits_for("whf_sealed", make_input(rs), self.WHF) == []

    def test_twin_zero_sensors_the_rule_does_not_apply(self):
        # Issue #1200: a whole-house fan with zero door/window sensors is an unsupported configuration;
        # this pins today's unchanged behaviour, not a supported promise.
        rs = [rd(m, fan_on=True, contacts_open=None) for m in range(0, 30, 5)]
        assert hits_for("whf_sealed", make_input(rs), self.WHF) == []

    def test_twin_hvac_blower_install_is_out_of_scope(self):
        rs = [rd(m, fan_on=True, contacts_open=False) for m in range(0, 30, 5)]
        assert hits_for("whf_sealed", make_input(rs), PromiseConfig(fan_mode=FAN_MODE_HVAC)) == []

    def test_twin_fan_off(self):
        rs = [rd(m, fan_on=False, contacts_open=False) for m in range(0, 30, 5)]
        assert hits_for("whf_sealed", make_input(rs), self.WHF) == []

    def test_a_window_opening_ends_the_run(self):
        rs = [rd(0, fan_on=True, contacts_open=False), rd(0.5, fan_on=True, contacts_open=True)]
        assert hits_for("whf_sealed", make_input(rs), self.WHF) == []

    def test_1215_a_closed_run_is_measured_to_the_reading_that_closed_it_not_the_last_sample_inside_it(self):
        """2026-11-01: the fan ran 15:04:04 -> 15:07:01 (177 s) and the promise reported 87 s, because the last STORED
        reading inside the run was at +87 s and the window-open reading that ended it was not counted."""
        rs = [
            rd(0.0, fan_on=True, contacts_open=False),
            rd(87 / 60, fan_on=True, contacts_open=False),
            rd(177 / 60, fan_on=True, contacts_open=True),  # 15:06:44 window opens (reading taken at the transition)
        ]
        (h,) = hits_for("whf_sealed", make_input(rs), self.WHF)
        assert "177 seconds" in h.detail, h.detail

    def test_1215_a_run_with_a_single_stored_reading_that_was_closed_late_is_no_longer_invisible(self):
        rs = [rd(0.0, fan_on=True, contacts_open=False), rd(3.0, fan_on=False, contacts_open=False)]
        (h,) = hits_for("whf_sealed", make_input(rs), self.WHF)
        assert "180 seconds" in h.detail, h.detail

    def test_twin_observe_only_and_the_occupant_was_notified_is_accepted(self):
        """Owner decision 1: with automation off CA cannot stop the fan; the promise there is 'you were told'."""
        rs = [rd(m, fan_on=True, contacts_open=False) for m in range(0, 6)]
        notices = ((at(0.3), None),)
        assert hits_for("whf_sealed", make_input(rs, notices=notices), self.WHF) == []

    def test_negative_control_no_notice_mark_means_the_run_is_still_a_miss(self):
        rs = [rd(m, fan_on=True, contacts_open=False) for m in range(0, 6)]
        assert len(hits_for("whf_sealed", make_input(rs), self.WHF)) == 1

    def test_twin_a_long_run_whose_start_aged_out_is_still_the_noticed_one(self):
        """The 3 h window slid past the run start and the notice: the span still covers the surviving tail."""
        rs = [rd(m, fan_on=True, contacts_open=False) for m in range(20, 60, 5)]
        notices = ((at(12.0), None),)
        assert hits_for("whf_sealed", make_input(rs, notices=notices), self.WHF) == []

    def test_a_notice_from_an_earlier_episode_does_not_excuse_a_later_run(self):
        rs = [rd(0, fan_on=True, contacts_open=True)] + [rd(m, fan_on=True, contacts_open=False) for m in range(10, 16)]
        notices = ((at(0.3), at(1.0)),)  # that episode ended (a window opened) before the later run began
        assert len(hits_for("whf_sealed", make_input(rs, notices=notices), self.WHF)) == 1

    def test_registered_hard_in_tests_and_alert_at_home(self):
        spec = next(p for p in PROMISES if p.key == "whf_sealed")
        assert spec.test_severity == SEVERITY_HARD and spec.home_level == LEVEL_ALERT


# ─────────────────────────────────────────────────────────────────────────────
# P3 observe_only_silence  (#1108; family #589, #1102, #1109)
# ─────────────────────────────────────────────────────────────────────────────
class TestP3ObserveOnlySilence:
    def test_negative_control_1108_fan_off_sent_while_automation_was_off(self):
        c = cmd(0, target="fan", service="turn_off", fan_on=False, automation_enabled=False)
        (h,) = hits_for("observe_only_silence", make_input(commands=[c]))
        assert "switched off" in h.detail

    def test_thermostat_command_while_off_is_also_a_hit(self):
        c = cmd(0, service="set_temperature", automation_enabled=False)
        assert len(hits_for("observe_only_silence", make_input(commands=[c]))) == 1

    def test_twin_same_command_with_automation_on(self):
        c = cmd(0, target="fan", service="turn_off", fan_on=False, automation_enabled=True)
        assert hits_for("observe_only_silence", make_input(commands=[c])) == []

    def test_twin_occupant_command_while_off_is_not_ca(self):
        c = cmd(0, target="fan", service="turn_off", origin="external", automation_enabled=False)
        assert hits_for("observe_only_silence", make_input(commands=[c])) == []

    def test_two_commands_have_distinct_keys(self):
        cs = [cmd(0, automation_enabled=False), cmd(1, automation_enabled=False)]
        hits = hits_for("observe_only_silence", make_input(commands=cs))
        assert len({h.key for h in hits}) == 2


# ─────────────────────────────────────────────────────────────────────────────
# P4 override_respected  (#1027, #1045, #1055, #1006, #1119)
# ─────────────────────────────────────────────────────────────────────────────
def _thermostat_override(extra_events=(), commands=(), readings=None):
    marks = events(
        (0, "override_detected", {"detected_mode": "heat"}),
        (0, "grace_started", {"source": "manual", "trigger": "manual", "duration_seconds": 1800}),
        *extra_events,
    )
    rs = readings or [rd(-1, hvac_mode="cool"), rd(0, hvac_mode="heat", hvac_action="heating", setpoint_f=70.0)]
    return make_input(rs, commands, marks, now=at(40))


class TestP4OverrideRespected:
    def test_negative_control_1119_wakeup_switched_heat_off_inside_the_override(self):
        """#1119: the occupant set heat, then the wake-up routine switched HVAC off through an open window."""
        inp = _thermostat_override(commands=[cmd(5, mode="off")])
        (h,) = hits_for("override_respected", inp)
        assert dict(h.evidence)["reversed_to"] == "off"
        assert "before your manual change was due to end" in h.detail

    def test_twin_re_affirming_the_occupants_mode_is_not_a_reversal(self):
        assert hits_for("override_respected", _thermostat_override(commands=[cmd(5, mode="heat")])) == []

    def test_twin_command_after_natural_grace_expiry(self):
        inp = _thermostat_override(extra_events=[(30, "grace_expired", {})], commands=[cmd(31, mode="off")])
        assert hits_for("override_respected", inp) == []

    def test_twin_dashboard_end_grace_button_excuses_the_command(self):
        extra = [(5, "override_cleared", {"was_mode": "heat", "reason": "user_cancel_override"})]
        inp = _thermostat_override(extra_events=extra, commands=[cmd(5, mode="off")])
        assert hits_for("override_respected", inp) == []

    def test_twin_occupancy_away_excuses_it(self):
        extra = [(5, "override_cleared", {"was_mode": "heat", "reason": "occupancy_away"})]
        inp = _thermostat_override(extra_events=extra, commands=[cmd(5, mode="off")])
        assert hits_for("override_respected", inp) == []

    def test_twin_a_newer_occupant_action_excuses_it(self):
        rs = [
            rd(-1, hvac_mode="cool"),
            rd(0, hvac_mode="heat", hvac_action="heating", setpoint_f=70.0),
            rd(3, hvac_mode="cool", hvac_action="cooling", setpoint_f=70.0),  # the occupant again, no CA command
        ]
        inp = _thermostat_override(commands=[cmd(5, mode="cool")], readings=rs)
        assert hits_for("override_respected", inp) == []

    def test_bedtime_ending_a_thermostat_override_early_is_a_violation(self):
        """K3: bedtime/wake-up only clear FAN overrides; a thermostat override must survive them."""
        extra = [(10, "override_cleared", {"was_mode": "heat", "reason": "bedtime"})]
        hits = hits_for("override_respected", _thermostat_override(extra_events=extra))
        assert [h.key.split(":")[1] for h in hits] == ["early_end"]

    def test_bedtime_then_a_reversing_command_inside_the_remaining_grace_is_also_caught(self):
        extra = [(10, "override_cleared", {"was_mode": "heat", "reason": "bedtime"})]
        inp = _thermostat_override(extra_events=extra, commands=[cmd(10.1, mode="off")])
        assert len(hits_for("override_respected", inp)) == 2

    def test_unlisted_end_with_less_than_a_minute_of_grace_left_is_tolerated(self):
        extra = [(29.5, "override_cleared", {"was_mode": "heat", "reason": "bedtime"})]
        assert hits_for("override_respected", _thermostat_override(extra_events=extra)) == []

    def test_stuck_grace_recovery_killing_a_protected_grace_is_not_excused(self):
        extra = [(10, "stuck_grace_recovered", {"reason": "orphan"})]
        assert len(hits_for("override_respected", _thermostat_override(extra_events=extra))) == 1

    def test_setpoint_reversal_without_a_mode_change(self):
        rs = [rd(-1, setpoint_f=74.0), rd(0, hvac_mode="cool", hvac_action="cooling", setpoint_f=70.0)]
        marks = events((0, "override_detected", {"detected_mode": "cool"}))
        inp = make_input(rs, [cmd(5, service="set_temperature", mode="cool", setpoint_f=75.0)], marks, now=at(10))
        assert len(hits_for("override_respected", inp)) == 1

    def test_small_setpoint_difference_is_not_a_reversal(self):
        rs = [rd(-1, setpoint_f=74.0), rd(0, hvac_mode="cool", hvac_action="cooling", setpoint_f=70.0)]
        marks = events((0, "override_detected", {"detected_mode": "cool"}))
        inp = make_input(rs, [cmd(5, service="set_temperature", mode="cool", setpoint_f=71.0)], marks, now=at(10))
        assert hits_for("override_respected", inp) == []

    # ── fan overrides: bedtime / wake-up are legitimate endings (#1027) ──
    def _fan_override(self, extra=(), commands=()):
        marks = events((0, "fan_manual_override", {"fan_before": "off", "fan_after": "on"}), *extra)
        return make_input([rd(-1, fan_on=False), rd(0, fan_on=True)], commands, marks, now=at(30))

    def test_fan_override_negative_control_ca_turned_the_occupants_fan_off(self):
        inp = self._fan_override(commands=[cmd(5, target="fan", service="turn_off", fan_on=False)])
        assert len(hits_for("override_respected", inp)) == 1

    def test_fan_override_twin_bedtime_turning_it_off_is_legitimate(self):
        extra = [(5, "override_cleared", {"was_mode": None, "reason": "bedtime"})]
        inp = self._fan_override(extra, [cmd(5, target="fan", service="turn_off", fan_on=False)])
        assert hits_for("override_respected", inp) == []

    def test_fan_override_twin_command_matching_the_occupant_is_fine(self):
        inp = self._fan_override(commands=[cmd(5, target="fan", service="turn_on", fan_on=True)])
        assert hits_for("override_respected", inp) == []

    def test_fan_off_grace_negative_control_ca_turned_the_fan_back_on(self):
        marks = events((0, "grace_started", {"trigger": "fan_off", "duration_seconds": 1800}))
        inp = make_input(
            [rd(0, fan_on=False)], [cmd(5, target="fan", service="turn_on", fan_on=True)], marks, now=at(10)
        )
        assert len(hits_for("override_respected", inp)) == 1

    def test_fan_off_grace_twin_bedtime_does_not_excuse_it(self):
        marks = events(
            (0, "grace_started", {"trigger": "fan_off", "duration_seconds": 1800}),
            (5, "grace_cancelled", {"reason": "bedtime", "trigger": "fan_off"}),
        )
        inp = make_input([rd(0, fan_on=False)], [], marks, now=at(10))
        assert [h.key.split(":")[1] for h in hits_for("override_respected", inp)] == ["early_end"]

    def _hold_with_replaced_grace(self, fan_start_min):
        return events(
            (0, "grace_started", {"trigger": "fan_off", "source": "manual", "duration_seconds": 1800}),
            (2, "grace_cancelled", {"reason": "superseded", "trigger": "fan_off", "continues": True}),
            (2, "grace_started", {"trigger": "override_confirmed", "source": "manual", "duration_seconds": 1800}),
            (fan_start_min + 20, "grace_expired", {}),
        )

    def test_1205_ca_fan_start_inside_the_hold_after_its_grace_was_replaced_is_a_miss(self):
        marks = self._hold_with_replaced_grace(0)
        inp = make_input(
            [rd(0, fan_on=False)], [cmd(20, target="fan", service="turn_on", fan_on=True)], marks, now=at(25)
        )
        assert len(hits_for("override_respected", inp)) == 1

    def test_1205_ca_fan_start_after_the_hold_deadline_is_fine(self):
        marks = self._hold_with_replaced_grace(0)
        inp = make_input(
            [rd(0, fan_on=False)], [cmd(35, target="fan", service="turn_on", fan_on=True)], marks, now=at(40)
        )
        assert hits_for("override_respected", inp) == []

    # ── Issue #1151: one hit per reversal instant; wording for overrides with no end ──
    def test_1151_mode_and_setpoint_reversal_in_the_same_tick_is_one_hit(self):
        inp = _thermostat_override(
            commands=[cmd(5, mode="off"), cmd(5, service="set_temperature", mode="off", setpoint_f=60.0)]
        )
        (h,) = hits_for("override_respected", inp)
        assert h.ts == at(5)

    def test_1151_reversals_at_different_instants_are_separate_hits(self):
        inp = _thermostat_override(
            commands=[cmd(5, mode="off"), cmd(8, mode="off"), cmd(8, service="set_temperature", mode="off")]
        )
        assert [h.ts for h in hits_for("override_respected", inp)] == [at(5), at(8)]

    def test_1151_hit_key_no_longer_depends_on_the_service(self):
        a = _thermostat_override(commands=[cmd(5, mode="off")])
        b = _thermostat_override(commands=[cmd(5, service="set_temperature", mode="off", setpoint_f=60.0)])
        assert hits_for("override_respected", a)[0].key == hits_for("override_respected", b)[0].key

    def test_1151_an_override_with_no_end_does_not_claim_minutes_before_it_was_due_to_end(self):
        rs = [rd(-1, setpoint_f=74.0), rd(0, hvac_mode="cool", hvac_action="cooling", setpoint_f=70.0)]
        marks = events((0, "override_detected", {"detected_mode": "cool"}))
        inp = make_input(rs, [cmd(5, service="set_temperature", mode="cool", setpoint_f=75.0)], marks, now=at(10))
        (h,) = hits_for("override_respected", inp)
        assert (
            h.detail == "Climate Advisor changed your thermostat setting while your manual change was still in force."
        )

    def test_1151_minutes_remaining_round_half_up(self):
        # grace is 30 min from t=0; a command at t=5.5 leaves 24.5 min, which must read 25 (not banker's 24).
        inp = _thermostat_override(commands=[cmd(5.5, mode="off")])
        (h,) = hits_for("override_respected", inp)
        assert "25 min before your manual change was due to end" in h.detail


class TestP4Rule2FanPressEndsThermostatOverride:
    """Issue #1144 (owner rule 2): the occupant's NEWER fan press legitimately ends their thermostat change.

    Occupant story: you set heat, then switch the whole-house fan on. The fan wins; Climate Advisor turns the heat
    off. That must not read as Climate Advisor undoing your thermostat change. A CA-initiated off with no fan press
    from you still must.
    """

    SUPERSEDED = [(5, "grace_cancelled", {"reason": "superseded", "trigger": "manual", "protects_override": True})]

    def _history(self, *, occupant_fan_press: bool, ca_off: bool = True, ca_fan_cmd: bool = False):
        rs = [
            rd(-1, hvac_mode="cool"),
            rd(0, hvac_mode="heat", hvac_action="heating", setpoint_f=70.0),
            rd(4, hvac_mode="heat", hvac_action="heating", setpoint_f=70.0, fan_on=False),
            rd(5, hvac_mode="off", hvac_action="off", setpoint_f=70.0, fan_on=occupant_fan_press),
        ]
        cmds = [cmd(5, mode="off")] if ca_off else []
        if ca_fan_cmd:
            cmds.append(cmd(5, target="fan", service="turn_on", fan_on=True, mode=None))
        return _thermostat_override(extra_events=self.SUPERSEDED, commands=cmds, readings=rs)

    def test_the_occupants_newer_fan_press_with_the_rule_2_off_is_a_legitimate_ending(self):
        assert hits_for("override_respected", self._history(occupant_fan_press=True)) == []

    def test_a_ca_off_with_no_occupant_fan_press_is_still_a_miss(self):
        hits = hits_for("override_respected", self._history(occupant_fan_press=False))
        assert hits, "CA switching HVAC off on its own must still be reported"

    def test_a_fan_climate_advisor_started_itself_does_not_excuse_it(self):
        hits = hits_for("override_respected", self._history(occupant_fan_press=True, ca_fan_cmd=True))
        assert hits, "CA's own fan start is not an occupant action (owner decision 7)"

    def test_a_fan_press_before_the_override_does_not_excuse_a_later_off(self):
        rs = [
            rd(-3, hvac_mode="cool", fan_on=False),
            rd(-2, hvac_mode="cool", fan_on=True),
            rd(0, hvac_mode="heat", hvac_action="heating", setpoint_f=70.0, fan_on=True),
            rd(5, hvac_mode="off", hvac_action="off", setpoint_f=70.0, fan_on=True),
        ]
        inp = _thermostat_override(extra_events=self.SUPERSEDED, commands=[cmd(5, mode="off")], readings=rs)
        assert hits_for("override_respected", inp), "the fan press must be newer than the thermostat change"


# ─────────────────────────────────────────────────────────────────────────────
# P5 / P5b blind fan  (#1042, #1037, #1043)
# ─────────────────────────────────────────────────────────────────────────────
class TestP5BlindFan:
    def test_negative_control_1042_economizer_started_the_fan_with_indoor_unreadable(self):
        c = cmd(0, target="fan", service="turn_on", fan_on=True, indoor_f=None)
        (h,) = hits_for("no_blind_fan_start", make_input(commands=[c]))
        assert "could not be read" in h.detail

    def test_twin_same_start_with_a_readable_indoor(self):
        c = cmd(0, target="fan", service="turn_on", fan_on=True, indoor_f=71.0)
        assert hits_for("no_blind_fan_start", make_input(commands=[c])) == []

    def test_blind_stop_is_fine(self):
        c = cmd(0, target="fan", service="turn_off", fan_on=False, indoor_f=None)
        assert hits_for("no_blind_fan_start", make_input(commands=[c])) == []

    def test_thermostat_fan_mode_on_counts_as_a_start(self):
        c = cmd(0, service="set_fan_mode", mode="on", indoor_f=None)
        assert len(hits_for("no_blind_fan_start", make_input(commands=[c]))) == 1

    def test_thermostat_speed_named_fan_start_counts_1556(self):
        """Issue #1556: a T6 Pro's fan ON is "Low" -- before, only a literal "on" was seen as a start."""
        c = cmd(0, service="set_fan_mode", mode="Low", indoor_f=None)
        assert len(hits_for("no_blind_fan_start", make_input(commands=[c]))) == 1

    def test_thermostat_auto_variant_is_not_a_start_1556(self):
        c = cmd(0, service="set_fan_mode", mode="Auto low", indoor_f=None)
        assert hits_for("no_blind_fan_start", make_input(commands=[c])) == []

    def test_adapter_stamp_wins_over_the_name_1556(self):
        """The production hook stamps fan_on from the learned profile; that beats the name guess both ways."""
        c = cmd(0, service="set_fan_mode", mode="Smart", fan_on=True, indoor_f=None)
        assert len(hits_for("no_blind_fan_start", make_input(commands=[c]))) == 1
        c = cmd(0, service="set_fan_mode", mode="low", fan_on=False, indoor_f=None)
        assert hits_for("no_blind_fan_start", make_input(commands=[c])) == []

    def test_occupant_start_is_not_ca(self):
        c = cmd(0, target="fan", service="turn_on", fan_on=True, indoor_f=None, origin="external")
        assert hits_for("no_blind_fan_start", make_input(commands=[c])) == []

    def _blind_run(self, minutes, *, ongoing_until=None):
        rs = [rd(m, fan_on=True, indoor_f=None) for m in range(0, minutes + 1, 5)]
        return make_input(rs, now=at(ongoing_until if ongoing_until is not None else minutes))

    def test_p5b_negative_control_fan_kept_running_blind_for_forty_minutes(self):
        (h,) = hits_for("blind_fan_continue", self._blind_run(40))
        assert dict(h.evidence)["minutes"] == pytest.approx(40.0)

    def test_p5b_twin_thirty_minutes_matches_production_auto_stop(self):
        assert hits_for("blind_fan_continue", self._blind_run(30)) == []

    def test_p5b_an_ongoing_run_counts_up_to_now(self):
        assert len(hits_for("blind_fan_continue", self._blind_run(10, ongoing_until=50))) == 1

    def test_p5b_twin_indoor_comes_back(self):
        rs = [rd(0, fan_on=True, indoor_f=None), rd(20, fan_on=True, indoor_f=71.0), rd(50, fan_on=True, indoor_f=None)]
        assert hits_for("blind_fan_continue", make_input(rs, now=at(60))) == []

    def test_p5b_twin_fan_off(self):
        rs = [rd(m, fan_on=False, indoor_f=None) for m in range(0, 60, 5)]
        assert hits_for("blind_fan_continue", make_input(rs)) == []


# ─────────────────────────────────────────────────────────────────────────────
# P6 mode_flip_rate  (#1066 / #1073 flip-flop)
# ─────────────────────────────────────────────────────────────────────────────
def _flips(times_modes, *, with_commands=True):
    rs, cs = [], []
    for m, mode in times_modes:
        rs.append(rd(m, hvac_mode=mode))
        if with_commands:
            cs.append(cmd(m - 0.02, mode=mode))
    return make_input(rs, cs)


class TestP6ModeFlipRate:
    def test_negative_control_three_flips_in_an_hour(self):
        inp = _flips([(0, "heat"), (10, "cool"), (20, "heat"), (30, "cool")])
        (h,) = hits_for("mode_flip_rate", inp)
        assert dict(h.evidence)["flips"] == 3

    def test_twin_two_flips_in_an_hour(self):
        assert hits_for("mode_flip_rate", _flips([(0, "heat"), (10, "cool"), (20, "heat")])) == []

    def test_twin_flips_spread_over_more_than_an_hour(self):
        assert hits_for("mode_flip_rate", _flips([(0, "heat"), (30, "cool"), (70, "heat"), (110, "cool")])) == []

    def test_twin_occupant_flipping_the_thermostat_is_excused(self):
        inp = _flips([(0, "heat"), (10, "cool"), (20, "heat"), (30, "cool")], with_commands=False)
        assert hits_for("mode_flip_rate", inp) == []

    def test_pausing_through_off_and_returning_to_the_same_family_is_not_a_flip(self):
        inp = _flips([(0, "heat"), (10, "off"), (20, "heat"), (30, "off"), (40, "heat"), (50, "off"), (55, "heat")])
        assert hits_for("mode_flip_rate", inp) == []

    def test_heat_off_cool_is_a_flip(self):
        inp = _flips([(0, "heat"), (5, "off"), (10, "cool"), (20, "heat"), (30, "cool")])
        assert len(hits_for("mode_flip_rate", inp)) == 1


# ─────────────────────────────────────────────────────────────────────────────
# P7 comfort_kept  (#1066: the house sat past an edge while armed on the wrong side)
# ─────────────────────────────────────────────────────────────────────────────
def _cold_house(minutes, *, action="idle", indoor=64.0, **kw):
    """Readings every 10 min, indoor 64 F with the floor at 68 F (3 F past the 1 F slack)."""
    return [
        rd(m, hvac_mode="heat", hvac_action=action, indoor_f=indoor, setpoint_f=66.0, forecast_high_f=50.0, **kw)
        for m in range(0, minutes + 1, 10)
    ]


def _ca_heat_at_start():
    """CA itself switched cool -> heat when the cold stretch begins, so it is not an occupant action."""
    return cmd(-0.02, mode="heat")


class TestP7ComfortKept:
    def test_negative_control_house_sat_below_the_floor_while_ca_was_in_control(self):
        (h,) = hits_for("comfort_kept", make_input(_cold_house(60)))
        assert dict(h.evidence)["side"] == "below" and dict(h.evidence)["minutes"] > 45

    def test_twin_forty_minutes_is_inside_the_allowance(self):
        assert hits_for("comfort_kept", make_input(_cold_house(40))) == []

    def test_twin_furnace_is_running_so_it_is_just_undersized_equipment(self):
        assert hits_for("comfort_kept", make_input(_cold_house(60, action="heating"))) == []

    def test_twin_a_door_is_open(self):
        assert hits_for("comfort_kept", make_input(_cold_house(60, contacts_open=True))) == []

    def test_twin_occupant_is_away(self):
        marks = events((-5, "occupancy_setback", {"mode": "away"}))
        assert hits_for("comfort_kept", make_input(_cold_house(60), marks=marks)) == []

    def test_twin_returning_home_restores_control(self):
        marks = events((-30, "occupancy_setback", {}), (-20, "occupancy_comfort_restored", {}))
        assert len(hits_for("comfort_kept", make_input(_cold_house(60), marks=marks))) == 1

    def test_twin_manual_override_in_effect(self):
        marks = events((-1, "override_detected", {"detected_mode": "heat"}))
        inp = make_input(_cold_house(60), marks=marks, now=at(60))
        assert hits_for("comfort_kept", inp) == []

    def test_twin_the_whole_house_fan_is_running(self):
        """A running fan is ventilating on purpose; the cold stretch is not the thermostat's failure."""
        assert hits_for("comfort_kept", make_input(_cold_house(60, fan_on=True))) == []

    def test_twin_inside_an_active_nat_vent_session(self):
        marks = events((-5, "nat_vent_activated", {}))
        assert hits_for("comfort_kept", make_input(_cold_house(60), marks=marks)) == []

    def test_twin_after_the_nat_vent_session_ended_control_returns(self):
        marks = events((-30, "nat_vent_activated", {}), (-20, "nat_vent_comfort_floor_exit", {}))
        assert len(hits_for("comfort_kept", make_input(_cold_house(60), marks=marks))) == 1

    def test_twin_the_ac_ran_recently_so_a_settling_hold_explains_the_dip(self):
        pre = [rd(-60, hvac_mode="cool", hvac_action="cooling", indoor_f=74.0)]
        assert hits_for("comfort_kept", make_input(pre + _cold_house(60), [_ca_heat_at_start()])) == []

    def test_a_big_excursion_is_not_explained_by_settling(self):
        pre = [rd(-60, hvac_mode="cool", hvac_action="cooling", indoor_f=74.0)]
        deep = _cold_house(60, indoor=55.0)  # 12 F below the slackened floor
        assert len(hits_for("comfort_kept", make_input(pre + deep, [_ca_heat_at_start()]))) == 1

    def test_twin_within_the_range_slack(self):
        assert hits_for("comfort_kept", make_input(_cold_house(90, indoor=67.2))) == []

    def test_twin_automation_switched_off(self):
        c = cmd(0, service="set_hvac_mode", automation_enabled=False)
        assert hits_for("comfort_kept", make_input(_cold_house(60), [c])) == []

    def test_twin_just_after_a_restart(self):
        marks = events((-5, "system_restarted", {}))
        assert hits_for("comfort_kept", make_input(_cold_house(60), marks=marks, now=at(60))) == []

    def test_twin_a_gap_in_readings_breaks_the_stretch(self):
        rs = [r for r in _cold_house(120) if not (40 <= (r.ts - T0).total_seconds() / 60 <= 80)]
        assert hits_for("comfort_kept", make_input(rs)) == []

    def test_aggressive_savings_widens_the_range(self):
        cfg = PromiseConfig.from_config({"aggressive_savings": True})
        assert hits_for("comfort_kept", make_input(_cold_house(60, indoor=66.0)), cfg) == []
        assert len(hits_for("comfort_kept", make_input(_cold_house(60, indoor=66.0)))) == 1
        assert len(hits_for("comfort_kept", make_input(_cold_house(60, indoor=64.0)), cfg)) == 1

    def test_hot_side_is_symmetric(self):
        rs = [rd(m, hvac_mode="cool", hvac_action="idle", indoor_f=79.0, setpoint_f=74.0) for m in range(0, 61, 10)]
        (h,) = hits_for("comfort_kept", make_input(rs))
        assert dict(h.evidence)["side"] == "above"

    def test_celsius_user_sees_the_excess_in_celsius_but_evidence_stays_fahrenheit(self):
        cfg = PromiseConfig.from_config({"temp_unit": "celsius"})
        (h,) = hits_for("comfort_kept", make_input(_cold_house(60)), cfg)
        assert dict(h.evidence)["worst_f"] == pytest.approx(3.0)  # past the 1 F slack (evidence, unchanged)
        assert dict(h.evidence)["depth_f"] == pytest.approx(4.0)  # Issue #1678: past the band edge
        assert "2.2" in h.detail  # Issue #1678: the 4 F depth past the band edge, as a delta in C


# ─────────────────────────────────────────────────────────────────────────────
# P7 thermostat-deadband exception (Issue #1260; owner-approved wording in the issue)
# ─────────────────────────────────────────────────────────────────────────────


def _db_house(minutes, *, indoor=66.6, mode="heat", action="idle", setpoint=68.0, step=10, **kw):
    """Readings every ``step`` min; the heat floor is 68 F and the cool ceiling 74 F (P7's own 1 F slack on top)."""
    kw.setdefault("forecast_high_f", 50.0)
    return [
        rd(m, hvac_mode=mode, hvac_action=action, indoor_f=indoor, setpoint_f=setpoint, **kw)
        for m in range(0, minutes + 1, step)
    ]


def _excused(inp, cfg=None, scope=SCOPE_TEST):
    return [x for x in _iw.run_promise_excused(inp, cfg or PromiseConfig(), scope=scope) if x.promise == "comfort_kept"]


class TestP7ThermostatDeadband:
    # ── must stop hitting ────────────────────────────────────────────────────
    def test_heat_idle_setpoint_at_floor_room_1_4_below_is_the_thermostats_own_deadband(self):
        assert hits_for("comfort_kept", make_input(_db_house(60))) == []

    def test_cool_mirror(self):
        rs = _db_house(60, indoor=75.4, mode="cool", setpoint=74.0)
        assert hits_for("comfort_kept", make_input(rs)) == []

    def test_exactly_2_5_past_the_edge_is_still_excused(self):
        assert hits_for("comfort_kept", make_input(_db_house(60, indoor=65.5))) == []

    def test_heat_cool_uses_the_low_setpoint_below_the_floor(self):
        rs = _db_house(60, mode="heat_cool", setpoint=None, setpoint_low_f=68.0, setpoint_high_f=76.0)
        assert hits_for("comfort_kept", make_input(rs)) == []

    def test_auto_uses_the_high_setpoint_above_the_ceiling(self):
        rs = _db_house(60, indoor=75.4, mode="auto", setpoint=None, setpoint_low_f=66.0, setpoint_high_f=74.0)
        assert hits_for("comfort_kept", make_input(rs)) == []

    def test_setpoint_inside_the_band_edge_also_qualifies(self):
        # 69 F is inside the band and the room (66.6) is 2.4 F from it (condition 5). At 70 F it would be 3.4 F.
        assert hits_for("comfort_kept", make_input(_db_house(60, setpoint=69.0))) == []

    # ── must STILL hit ───────────────────────────────────────────────────────
    def test_thermostat_off_still_hits(self):
        assert len(hits_for("comfort_kept", make_input(_db_house(60, mode="off")))) == 1

    def test_opposite_mode_still_hits(self):
        assert len(hits_for("comfort_kept", make_input(_db_house(60, mode="cool")))) == 1
        rs = _db_house(60, indoor=75.4, mode="heat", setpoint=74.0)
        assert len(hits_for("comfort_kept", make_input(rs))) == 1

    def test_unknown_mode_still_hits(self):
        assert len(hits_for("comfort_kept", make_input(_db_house(60, mode="dry")))) == 1
        assert len(hits_for("comfort_kept", make_input(_db_house(60, mode="fan_only")))) == 1

    def test_idle_beyond_2_5_still_hits(self):
        (h,) = hits_for("comfort_kept", make_input(_db_house(60, indoor=65.4)))
        assert dict(h.evidence)["side"] == "below"

    def test_setpoint_written_below_the_floor_still_hits(self):
        assert len(hits_for("comfort_kept", make_input(_db_house(60, setpoint=64.0)))) == 1

    def test_cool_setpoint_written_above_the_ceiling_still_hits(self):
        rs = _db_house(60, indoor=75.4, mode="cool", setpoint=78.0)
        assert len(hits_for("comfort_kept", make_input(rs))) == 1

    def test_unknown_setpoint_is_strict(self):
        assert len(hits_for("comfort_kept", make_input(_db_house(60, setpoint=None)))) == 1

    def test_heat_cool_without_the_matching_dual_setpoint_is_strict(self):
        rs = _db_house(60, mode="heat_cool", setpoint=68.0)  # only the single setpoint is known
        assert len(hits_for("comfort_kept", make_input(rs))) == 1
        rs = _db_house(60, mode="heat_cool", setpoint=None, setpoint_low_f=64.0, setpoint_high_f=76.0)
        assert len(hits_for("comfort_kept", make_input(rs))) == 1

    def test_not_idle_is_not_the_new_exception(self):
        # heating is excused by the existing equipment rule; an unknown action is not "idle"
        assert hits_for("comfort_kept", make_input(_db_house(60, action="heating"))) == []
        assert len(hits_for("comfort_kept", make_input(_db_house(60, action="fan")))) == 1

    def test_an_off_action_in_the_matching_mode_is_not_idle(self):
        # P7's equipment() reads "off" as idle (the room is in control), but the exception needs exactly "idle".
        assert len(hits_for("comfort_kept", make_input(_db_house(60, action="off")))) == 1
        rs = _db_house(60, indoor=75.4, mode="cool", action="off", setpoint=74.0)
        assert len(hits_for("comfort_kept", make_input(rs))) == 1

    def test_an_unreported_action_is_not_idle_but_unknown(self):
        """Issue #1537 (owner decision 2026-11-13: never infer equipment from mode or temperature): an unreported
        action is not the deadband's "idle"; it is UNKNOWN. While the mode could be correcting the room, the time is
        not judged and is recorded as ``equipment_unknown`` instead (never as the deadband)."""
        rs = _db_house(60, mode="heat_cool", action=None, setpoint=None, setpoint_low_f=68.0, setpoint_high_f=76.0)
        inp = make_input(rs)
        assert hits_for("comfort_kept", inp) == []
        (x,) = _excused(inp)
        assert x.excused_by == _iw.EXCUSED_BY_EQUIPMENT_UNKNOWN
        assert x.minutes == pytest.approx(60.0)

    def test_unreported_action_in_heat_far_below_the_floor_is_not_judged(self):
        # The old inference called this "heating" (excused); now it is unknown: still never a hit, but recorded.
        inp = make_input(_db_house(90, indoor=60.0, action=None))
        assert hits_for("comfort_kept", inp) == []
        assert [x.excused_by for x in _excused(inp)] == [_iw.EXCUSED_BY_EQUIPMENT_UNKNOWN]

    def test_unreported_action_in_a_mode_that_cannot_correct_the_room_is_judged(self):
        # Off (or the opposite mode) cannot be correcting a cold room, reported or not: the promise still applies.
        assert len(hits_for("comfort_kept", make_input(_db_house(90, indoor=60.0, mode="off", action=None)))) == 1
        rs = _db_house(90, indoor=60.0, mode="cool", action=None, setpoint=74.0)
        assert len(hits_for("comfort_kept", make_input(rs))) == 1

    def test_unknown_equipment_time_keeps_the_run_clock_going(self):
        """Owner decision 2026-11-13 on #1537 ("Keep it running"): equipment_unknown time is not judged, but it does
        not reset the run either. The room has been out of range since minute 0 (heat, no hvac_action); the first
        judged reading (CA switched the thermostat Off at minute 70) crosses at once, timed from minute 0."""
        rs = _db_house(60, indoor=60.0, action=None) + [
            rd(70, hvac_mode="off", hvac_action=None, indoor_f=60.0, setpoint_f=68.0, forecast_high_f=50.0)
        ]
        (h,) = hits_for("comfort_kept", make_input(rs, [cmd(69.97, mode="off")]))  # CA switched it Off
        assert dict(h.evidence)["minutes"] == pytest.approx(70.0)
        assert h.ts == at(70)

    def test_a_reported_action_is_never_the_unknown_exception(self):
        inp = make_input(_db_house(60))
        assert {x.excused_by for x in _excused(inp)} == {_iw.EXCUSED_BY_THERMOSTAT_DEADBAND}

    def test_auto_above_the_ceiling_without_the_high_setpoint_is_strict(self):
        rs = _db_house(60, indoor=75.4, mode="auto", setpoint=74.0)  # only the single setpoint is known
        assert len(hits_for("comfort_kept", make_input(rs))) == 1

    # ── condition 5 (owner-approved tightening): within 2.5 F of the thermostat's own setpoint too ──────────
    def test_heat_idle_far_below_its_own_setpoint_is_not_its_deadband(self):
        # 2.4 F under the floor (inside condition 4) but 8.4 F under the thermostat's own setpoint: a real miss.
        assert len(hits_for("comfort_kept", make_input(_db_house(60, indoor=65.6, setpoint=74.0)))) == 1
        assert len(hits_for("comfort_kept", make_input(_db_house(60, setpoint=70.0)))) == 1  # 3.4 F from 70

    def test_cool_idle_far_above_its_own_setpoint_is_not_its_deadband(self):
        rs = _db_house(60, indoor=76.4, mode="cool", setpoint=68.0)
        assert len(hits_for("comfort_kept", make_input(rs))) == 1

    def test_heat_cool_measures_from_the_matching_low_or_high_setpoint(self):
        below = _db_house(60, indoor=65.6, mode="heat_cool", setpoint=None, setpoint_low_f=72.0, setpoint_high_f=76.0)
        assert len(hits_for("comfort_kept", make_input(below))) == 1
        above = _db_house(60, indoor=76.4, mode="auto", setpoint=None, setpoint_low_f=64.0, setpoint_high_f=70.0)
        assert len(hits_for("comfort_kept", make_input(above))) == 1
        # the same rooms with the matching setpoint at the band edge are the thermostat's own deadband
        ok_lo = _db_house(60, indoor=65.6, mode="heat_cool", setpoint=None, setpoint_low_f=68.0, setpoint_high_f=76.0)
        assert hits_for("comfort_kept", make_input(ok_lo)) == []
        ok_hi = _db_house(60, indoor=76.4, mode="auto", setpoint=None, setpoint_low_f=64.0, setpoint_high_f=74.0)
        assert hits_for("comfort_kept", make_input(ok_hi)) == []

    def test_exactly_2_5_from_the_setpoint_is_excused_and_2_6_is_not(self):
        assert hits_for("comfort_kept", make_input(_db_house(60, indoor=66.5, setpoint=69.0))) == []
        assert len(hits_for("comfort_kept", make_input(_db_house(60, indoor=66.4, setpoint=69.0)))) == 1
        cool_ok = _db_house(60, indoor=75.5, mode="cool", setpoint=73.0)
        assert hits_for("comfort_kept", make_input(cool_ok)) == []
        cool_miss = _db_house(60, indoor=75.6, mode="cool", setpoint=73.0)
        assert len(hits_for("comfort_kept", make_input(cool_miss))) == 1

    def test_the_edge_limit_still_binds_when_the_setpoint_sits_a_float_hair_under_the_edge(self):
        # Condition 4 is implied by 3 + 5 except inside the 0.01 F edge epsilon: 67.99 counts as "at" the 68 floor,
        # the room is 2.50 F from that setpoint but 2.51 F past the edge, so it is NOT the deadband.
        assert len(hits_for("comfort_kept", make_input(_db_house(60, indoor=65.49, setpoint=67.99)))) == 1

    def test_the_setpoint_at_the_edge_case_is_still_excused(self):
        inp = make_input(_db_house(60, indoor=66.6, setpoint=68.0))
        assert hits_for("comfort_kept", inp) == []
        assert _excused(inp)

    def test_aggressive_savings_does_not_widen_the_exception_edge(self):
        cfg = PromiseConfig.from_config({"aggressive_savings": True})
        assert len(hits_for("comfort_kept", make_input(_db_house(60, indoor=64.0)), cfg)) == 1

    # ── no clock reset ───────────────────────────────────────────────────────
    def test_a_run_that_starts_excused_and_leaves_is_timed_from_the_first_reading_out_of_band(self):
        rs = _db_house(40) + [
            rd(m, hvac_mode="heat", hvac_action="idle", indoor_f=64.0, setpoint_f=68.0, forecast_high_f=50.0)
            for m in (50, 60)
        ]
        (h,) = hits_for("comfort_kept", make_input(rs))
        assert h.ts == at(50)  # crosses 45 min after the FIRST out-of-band reading at 0, not 45 after the exit
        assert dict(h.evidence)["minutes"] == pytest.approx(50.0)

    def test_control_twenty_minutes_out_of_band_is_inside_the_allowance(self):
        rs = [
            rd(m, hvac_mode="heat", hvac_action="idle", indoor_f=64.0, setpoint_f=68.0, forecast_high_f=50.0)
            for m in (40, 50, 60)
        ]
        assert hits_for("comfort_kept", make_input(rs)) == []

    def test_an_excused_reading_does_not_end_the_run_or_restart_the_clock(self):
        rs = (
            _db_house(10, indoor=64.0)  # 0..10 unexcused (beyond 2.5)
            + [rd(m, hvac_mode="heat", hvac_action="idle", indoor_f=66.6, setpoint_f=68.0) for m in (20, 30, 40)]
            + [rd(50, hvac_mode="heat", hvac_action="idle", indoor_f=64.0, setpoint_f=68.0)]
        )
        (h,) = hits_for("comfort_kept", make_input(rs))
        assert h.ts == at(50) and dict(h.evidence)["minutes"] == pytest.approx(50.0)

    def test_leaving_by_mode_change_or_setpoint_or_equipment_keeps_the_original_start(self):
        # Climate Advisor itself makes the change (an occupant's change would be excluded for an hour).
        base = {"hvac_mode": "heat", "hvac_action": "idle", "indoor_f": 66.6, "setpoint_f": 68.0}
        for tail, ca in (
            ({"hvac_mode": "off"}, cmd(49.9, service="set_hvac_mode", mode="off")),
            ({"setpoint_f": 64.0}, cmd(49.9, service="set_temperature", setpoint_f=64.0)),
            ({"hvac_action": "fan"}, None),
        ):
            rs = _db_house(40) + [rd(50, **{**base, **tail})]
            (h,) = hits_for("comfort_kept", make_input(rs, [ca] if ca else []))
            assert h.ts == at(50), tail

    def test_a_fully_excused_run_never_hits_however_long_it_lasts(self):
        assert hits_for("comfort_kept", make_input(_db_house(300, step=10))) == []

    # ── visible: the excused time is counted apart from hits ────────────────
    def test_excused_time_is_recorded_as_thermostat_deadband(self):
        (x,) = _excused(make_input(_db_house(60)))
        assert x.excused_by == "thermostat_deadband" and x.minutes == pytest.approx(60.0)
        assert dict(x.evidence)["side"] == "below"

    def test_excused_time_is_not_a_hit(self):
        inp = make_input(_db_house(60))
        assert hits_for("comfort_kept", inp) == []
        assert _excused(inp)

    def test_a_run_that_later_hits_still_reports_its_excused_part_separately(self):
        rs = _db_house(40) + [rd(50, hvac_mode="heat", hvac_action="idle", indoor_f=64.0, setpoint_f=68.0)]
        inp = make_input(rs)
        assert len(hits_for("comfort_kept", inp)) == 1
        (x,) = _excused(inp)
        assert x.minutes == pytest.approx(50.0)  # the 40 excused min plus the interval to the next reading

    def test_nothing_is_excused_when_the_house_is_strictly_out(self):
        inp = make_input(_cold_house(60))
        assert len(hits_for("comfort_kept", inp)) == 1
        assert _excused(inp) == []

    def test_excused_key_is_stable_while_the_run_is_open(self):
        a = _excused(make_input(_db_house(30)))[0]
        b = _excused(make_input(_db_house(60)))[0]
        assert a.key.series == b.key.series and b.key.start <= a.key.end

    def test_home_scope_also_reports_excused_time(self):
        assert _excused(make_input(_db_house(60)), scope=SCOPE_HOME)

    def test_journal_records_excused_minutes_once_per_run_growth(self):
        stats: dict = {}
        j = PromiseJournal()
        for upto in (30, 60):
            (x,) = _excused(make_input(_db_house(upto)))
            new_run, added = j.excused_progress(x.key, x.intervals)
            _pj.bump_promise_excused(stats, x.promise, x.excused_by, x.ts, added, new_run=new_run, now=x.ts)
        e = stats["comfort_kept"]["excused"]["thermostat_deadband"]
        assert e["runs"] == 1 and e["minutes"] == pytest.approx(60.0)
        assert stats["comfort_kept"]["hits"] == 0


class TestPromiseConfig:
    def test_malformed_values_fall_back_to_defaults(self):
        cfg = PromiseConfig.from_config({"comfort_heat": "warm", "sleep_time": "late", "wake_time": 7})
        assert cfg.comfort_heat == 68.0 and cfg.sleep_minute is None and cfg.wake_minute is None

    def test_non_dict_config_is_safe(self):
        assert PromiseConfig.from_config(None).fan_mode == "disabled"  # type: ignore[arg-type]

    def test_sleep_window_wraps_midnight(self):
        cfg = PromiseConfig.from_config({"sleep_time": "22:30", "wake_time": "06:30"})
        assert cfg.in_sleep(datetime(2026, 7, 15, 23, 0)) and cfg.in_sleep(datetime(2026, 7, 15, 3, 0))
        assert not cfg.in_sleep(datetime(2026, 7, 15, 12, 0))

    def test_night_owl_schedule_is_supported(self):
        cfg = PromiseConfig.from_config({"sleep_time": "02:00", "wake_time": "10:00"})
        assert cfg.in_sleep(datetime(2026, 7, 15, 5, 0)) and not cfg.in_sleep(datetime(2026, 7, 15, 23, 0))

    def test_transition_takes_the_extreme_that_keeps_each_check_looser(self):
        cfg = PromiseConfig.from_config(
            {
                "sleep_time": "22:00",
                "wake_time": "06:00",
                "comfort_heat": 70,
                "sleep_heat": 64,
                "comfort_cool": 74,
                "sleep_cool": 78,
            }
        )
        t = datetime(2026, 7, 15, 21, 30)  # inside the hour before bedtime
        assert cfg.floor_hi(t) == 70 and cfg.floor_lo(t) == 64
        assert cfg.ceiling_lo(t) == 74 and cfg.ceiling_hi(t) == 78


class TestP2ObserveOnly:
    """Issue #1144: with automation off CA commands nothing, so an AC/fan overlap is not its failure."""

    WHF = PromiseConfig(fan_mode=FAN_MODE_WHOLE_HOUSE)

    def _inp(self, *, automation_enabled):
        return make_input(
            [
                rd(0, hvac_action="cooling", fan_on=True, automation_enabled=automation_enabled),
                rd(1, hvac_action="cooling", fan_on=True, automation_enabled=automation_enabled),
            ]
        )

    def test_twin_automation_off_overlap_is_not_a_miss(self):
        assert hits_for("ac_whf_mutex", self._inp(automation_enabled=False), self.WHF) == []

    def test_negative_control_automation_on_overlap_is_still_a_miss(self):
        assert len(hits_for("ac_whf_mutex", self._inp(automation_enabled=True), self.WHF)) == 1

    TOL = PromiseConfig(fan_mode=FAN_MODE_WHOLE_HOUSE, p2_min_overlap_s=30.0)

    def test_the_tolerance_clock_starts_when_automation_comes_back_on(self):
        """Issue #1288 (seed 7010000139): an overlap from observe-only gets the full 30 s after automation is on."""
        rs = [
            rd(0, hvac_action="heating", hvac_mode="heat", fan_on=True, automation_enabled=False),
            rd(100, hvac_action="heating", hvac_mode="heat", fan_on=True, automation_enabled=False),
            rd(106, hvac_action="heating", hvac_mode="heat", fan_on=True, automation_enabled=True),
        ]
        assert hits_for("ac_whf_mutex", make_input(rs), self.TOL) == []

    def test_an_overlap_still_running_30_s_after_automation_is_back_on_is_a_miss(self):
        rs = [
            rd(0, hvac_action="heating", hvac_mode="heat", fan_on=True, automation_enabled=False),
            rd(106, hvac_action="heating", hvac_mode="heat", fan_on=True, automation_enabled=True),
            rd(107, hvac_action="heating", hvac_mode="heat", fan_on=True, automation_enabled=True),
        ]
        assert len(hits_for("ac_whf_mutex", make_input(rs), self.TOL)) == 1
