"""Issue #1956 follow-up: three gaps of Radiant overshoot control (alpha), all only with the setting on.

Occupant outcome:

* The overshoot limiter's own setpoint writes (the 1 F lowering and its release) no longer cut the heating rate
  learning's cycle samples (#1512): the comfort target did not move, the heating stopped as it would at that target,
  so the run and its coast (the stored heat the radiators give back, the part a radiator zone learns most from) are
  kept, exactly like the humid-overcool writes (#1694). A real target change (bedtime, the occupant) still cuts.
* The Status tab's thermostat card says in one line when the stored heat is let to coast (``coast_adjusted`` in the
  status payload; the line itself is checked in the browser by ``tests/status_card_links_1939.cjs``).
* The comfort promise (P7) raises no false alarm for the limiter's lowered target or a bedtime early stop, while a
  genuine comfort failure still alarms. No watchdog change was needed: these tests pin why.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import api
from custom_components.climate_advisor import emitter_limiter as el
from custom_components.climate_advisor.const import HEATING_SYSTEM_UNDERFLOOR
from custom_components.climate_advisor.cycle_recorder import CUT_SETPOINT_CHANGE, CycleRecorder
from custom_components.climate_advisor.invariant_watchdog import NUMBERS, PromiseConfig, check_p7_comfort_kept
from custom_components.climate_advisor.promise_journal import PromiseJournal, Reading, engine_comfort_target_f
from tests.test_emitter_alpha_1956 import ENTITY, T0, Env


# ── gap 1: the limiter's own writes are adjustment-only echoes ─────────────────────────────────────────────────────
class TestLimiterEcho:
    def test_lowering_and_release_are_echoes_of_an_adjustment_only_write(self):
        env = Env()
        env.write()
        env.check()
        assert env.sp() == [68.0, 67.0]
        commanded, at = env.engine.steering._overcool_echo
        assert commanded == 67.0
        assert env.engine.steering.overcool_adjustment_echo(67.0, at) is True  # the thermostat reporting the lowering
        assert env.engine.steering.overcool_adjustment_echo(66.0, at) is False  # any other value is a real change
        # the comfort guard releases: the write back to the plain target is an echo too
        env.set_room(67.4, "idle")
        env.advance(300)
        env.check()
        env.advance(300)
        env.check()
        assert env.sp()[-1] == 68.0
        commanded, at = env.engine.steering._overcool_echo
        assert commanded == 68.0 and env.engine.steering.overcool_adjustment_echo(68.0, at) is True

    def test_a_writer_resending_the_same_lowered_setpoint_and_a_new_target_renew_nothing(self):
        env = Env()
        env.write()
        env.check()
        first = env.engine.steering._overcool_echo
        env.write()  # the 30-minute band re-sends the target: the term is kept, nothing changed
        assert env.sp()[-1] == 67.0 and env.engine.steering._overcool_echo == first
        env.write(66.0)  # a new comfort target: a real setpoint change, never an echo
        assert env.sp()[-1] == 66.0 and env.engine.steering._overcool_echo == first
        assert env.engine.steering.overcool_adjustment_echo(66.0, first[1]) is False

    @pytest.mark.parametrize("enabled", [False, None])
    def test_alpha_off_sets_no_echo(self, enabled):
        env = Env(enabled=enabled)
        env.write()
        env.check()
        env.write(66.0)
        assert env.engine.steering._overcool_echo is None


def _cycle_coordinator(echo):
    from custom_components.climate_advisor import coordinator as co

    coord = object.__new__(co.ClimateAdvisorCoordinator)
    coord.config = {"temp_unit": "fahrenheit", "learning_enabled": True, "climate_entity": ENTITY}
    coord.cycles.recorder = CycleRecorder(True)
    coord.automation_engine = SimpleNamespace(
        fan_owner=SimpleNamespace(active=False, override_active=False),
        natural_vent=SimpleNamespace(active=False),
        steering=SimpleNamespace(overcool_adjustment_echo=echo),
    )
    coord._last_outdoor_temp = 30.0
    coord.openings.any_open = lambda: False
    coord.cycles.indoor_f = lambda: 67.8
    coord.readings.primary_indoor_entity = lambda: ENTITY
    closed: list[dict] = []
    coord.cycles._collect = closed.extend
    return coord, closed


def _heat(sp, action, *, dual=False):
    attrs = {"hvac_action": action, "current_temperature": 67.8}
    if dual:
        attrs.update({"target_temp_low": sp, "target_temp_high": 76.0})
    else:
        attrs["temperature"] = sp
    return SimpleNamespace(state="heat_cool" if dual else "heat", attributes=attrs)


def _drive(coord, frozen_now, *, dual=False):
    """A radiator run that the limiter lowers (68 -> 67), the stop seconds later, the coast, the release (67 -> 68)
    while coasting, then the next run."""

    def at(minutes):
        frozen_now(T0 + timedelta(minutes=minutes))

    at(0)
    coord.cycles.thermostat_event(_heat(68.0, "idle", dual=dual), _heat(68.0, "heating", dual=dual), False, True)
    at(25)
    coord.cycles.thermostat_event(_heat(68.0, "heating", dual=dual), _heat(67.0, "heating", dual=dual), True, True)
    at(25.2)
    coord.cycles.thermostat_event(_heat(67.0, "heating", dual=dual), _heat(67.0, "idle", dual=dual), True, False)
    rec = coord.cycles.recorder
    for m, temp in ((30, 68.1), (35, 68.4), (40, 68.5)):  # the stored heat keeps warming the room
        at(m)
        rec.reading((T0 + timedelta(minutes=m)).timestamp(), temp, ENTITY)
    at(42)
    coord.cycles.thermostat_event(_heat(67.0, "idle", dual=dual), _heat(68.0, "idle", dual=dual), False, False)
    at(50)
    coord.cycles.thermostat_event(_heat(68.0, "idle", dual=dual), _heat(68.0, "heating", dual=dual), False, True)


@pytest.mark.parametrize("dual", [False, True])
def test_the_cycle_sample_keeps_its_run_and_coast_across_the_limiter_writes(frozen_now, dual):
    coord, closed = _cycle_coordinator(lambda sp: sp in (67.0, 68.0))
    _drive(coord, frozen_now, dual=dual)
    assert len(closed) == 1
    cycle = closed[0]
    assert cycle["cut"] is None  # closed by the next run, not by a setpoint change
    assert cycle["t_off"] == pytest.approx((T0 + timedelta(minutes=25.2)).timestamp())
    after_off = [s for s in cycle["samples"] if s[0] > cycle["t_off"]]
    assert [s[1] for s in after_off][-3:] == [68.1, 68.4, 68.5]  # the coast is in the sample


def test_without_the_echo_the_limiter_cut_the_sample_and_lost_the_coast(frozen_now):
    """What happened before: the lowering read as a setpoint change, the stop seconds later ended the cycle there."""
    coord, closed = _cycle_coordinator(lambda sp: False)
    _drive(coord, frozen_now)
    cycle = closed[0]
    assert cycle["cut"] == CUT_SETPOINT_CHANGE
    assert not [s for s in cycle["samples"] if s[0] > cycle["t_off"]]


def test_a_real_setpoint_change_still_cuts(frozen_now):
    coord, _closed = _cycle_coordinator(lambda sp: sp == 67.0)
    frozen_now(T0)
    coord.cycles.thermostat_event(_heat(68.0, "idle"), _heat(68.0, "heating"), False, True)
    frozen_now(T0 + timedelta(minutes=10))
    coord.cycles.thermostat_event(_heat(68.0, "heating"), _heat(64.0, "heating"), True, True)  # bedtime / occupant
    assert coord.cycles.recorder._open["heat"].get("_sp") is not None


# ── gap 2: the status payload's coast_adjusted ──────────────────────────────────────────────────────────────────
def test_status_payload_coast_adjusted_in_the_display_unit():
    view = {"reason": "overshoot", "lowered_by_f": 1.0, "until": "2026-01-13T14:45:00+00:00", "heat_f": 67.0}
    coord = SimpleNamespace(
        automation_engine=SimpleNamespace(radiator=SimpleNamespace(coast_adjustment_view=lambda: view))
    )
    assert api._coast_adjusted_payload(coord, "fahrenheit") == {
        "reason": "overshoot",
        "lowered_by": 1.0,
        "until": "2026-01-13T14:45:00+00:00",
    }
    assert api._coast_adjusted_payload(coord, "celsius")["lowered_by"] == pytest.approx(0.6)
    view["lowered_by_f"] = None
    assert api._coast_adjusted_payload(coord, "celsius")["lowered_by"] is None
    idle = SimpleNamespace(
        automation_engine=SimpleNamespace(radiator=SimpleNamespace(coast_adjustment_view=lambda: None))
    )
    assert api._coast_adjusted_payload(idle, "fahrenheit") is None


def test_status_payload_from_the_real_engine_while_the_limiter_acts():
    env = Env()
    env.write()
    env.check()
    out = api._coast_adjusted_payload(SimpleNamespace(automation_engine=env.engine), "fahrenheit")
    assert out is not None and out["reason"] == el.REASON_OVERSHOOT and out["lowered_by"] == 1.0 and out["until"]
    off = Env(enabled=False)
    off.write()
    off.check()
    assert api._coast_adjusted_payload(SimpleNamespace(automation_engine=off.engine), "fahrenheit") is None


# ── gap 3: the comfort promise (P7) ─────────────────────────────────────────────────────────────────────────────
CFG = PromiseConfig.from_config(
    {"comfort_heat": 68, "comfort_cool": 76, "sleep_heat": 64, "sleep_time": "22:30", "wake_time": "06:30"}
)


def _p7_hits(readings):
    j = PromiseJournal()
    for r in readings:
        j.record_reading(r)
    return check_p7_comfort_kept(j.window(readings[-1].ts), CFG)


def _reading(start, minutes, indoor, *, setpoint, comfort_target):
    return Reading(
        ts=start + timedelta(minutes=minutes),
        hvac_mode="heat",
        hvac_action="idle",
        indoor_f=indoor,
        outdoor_f=30.0,
        forecast_high_f=40.0,
        setpoint_f=setpoint,
        comfort_target_f=comfort_target,
        occupancy="home",
    )


class TestComfortPromise:
    def _limiter_target(self):
        env = Env()
        env.write()
        env.check()
        assert env.sp()[-1] == 67.0
        target = engine_comfort_target_f(env.engine)  # what the coordinator's promise reading carries
        assert target == 68.0
        return target

    def test_the_limiters_lowered_target_is_no_false_alarm(self):
        target = self._limiter_target()
        # the stored heat carries the room past the target, then it falls slowly under the floor's slack for an hour
        # (a slow emitter, longer than the limiter would ever hold): the thermostat idles at its own deadband
        temps = [68.6, 68.5, 68.2, 67.8, 67.4, 67.0] + [66.6] * 14
        rs = [_reading(T0, 5 * i, t, setpoint=67.0, comfort_target=target) for i, t in enumerate(temps)]
        assert not _p7_hits(rs)

    def test_a_genuine_comfort_failure_under_the_limiter_still_alarms(self):
        target = self._limiter_target()
        rs = [_reading(T0, 5 * i, 64.8, setpoint=67.0, comfort_target=target) for i in range(14)]
        hits = _p7_hits(rs)
        assert hits and hits[0].promise == "comfort_kept"

    def test_the_comfort_target_is_what_keeps_it_quiet(self):
        """Without the target behind the lowered setpoint the same hour is a hit: the excuse relies on it, and the
        engine reports it while the limiter acts (``remote_comfort_target_f``)."""
        rs = [_reading(T0, 5 * i, 66.6, setpoint=67.0, comfort_target=None) for i in range(14)]
        assert _p7_hits(rs)

    def test_a_bedtime_early_stop_is_no_false_alarm(self):
        start = T0.replace(hour=21, minute=0)  # 90 minutes before the 22:30 bedtime: the longest early stop
        temps = [68.0, 67.6, 67.2, 66.9, 66.7, 66.5, 66.4, 66.3, 66.2, 66.1, 66.0, 65.9, 65.8, 65.8, 65.7, 65.7]
        rs = [_reading(start, 6 * i, t, setpoint=64.0, comfort_target=None) for i, t in enumerate(temps)]
        assert not _p7_hits(rs)

    def test_the_same_drop_in_the_afternoon_alarms(self):
        temps = [68.0, 67.6, 67.2, 66.9, 66.7, 66.5, 66.4, 66.3, 66.2, 66.1, 66.0, 65.9, 65.8, 65.8, 65.7, 65.7]
        rs = [_reading(T0, 6 * i, t, setpoint=64.0, comfort_target=None) for i, t in enumerate(temps)]
        assert _p7_hits(rs)

    @pytest.mark.parametrize("system", ["radiators", HEATING_SYSTEM_UNDERFLOOR])
    def test_why_the_early_stop_cannot_alarm(self, system):
        """Before the bedtime's transition band the day floor is judged for at most cap - 60 minutes, shorter than
        the 45 minutes P7 allows; inside the band the lower of the day and sleep floors is judged."""
        assert el.early_stop_cap_minutes(system) - NUMBERS.TRANSITION_MIN < NUMBERS.P7_MAX_MIN
