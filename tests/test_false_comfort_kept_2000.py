"""Issue #2000: "Promises missed" blamed Climate Advisor for two nights on which it had kept its promise.

Occupant experience: the Analysis tab said "The house stayed 1.5 °F outside your comfort range for 59 minutes while
Climate Advisor was in control" for a night on which the bedroom correction worked as planned, and the same for a night
on which the occupant's own 3 h thermostat hold was running.

* The bedroom loop raises the thermostat above the comfort target. The thermostat shows the raised setpoint while the
  write is still being awaited, so the engine must know the target by then, not after.
* A hold that lasted as long as the journal's window lost its opening mark the moment it ended, and the readings inside
  it looked as if Climate Advisor had been in control. The same went for what excuses the hour after a change.

The readings are those nights' recorded sensor values. Each fix has a negative control: a real miss is still reported.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor.invariant_watchdog import PromiseConfig, check_p7_comfort_kept
from custom_components.climate_advisor.promise_journal import (
    JOURNAL_CONTEXT,
    JOURNAL_MAX_AGE,
    Command,
    PromiseJournal,
    Reading,
    engine_comfort_target_f,
)
from tests.test_remote_offset_gates_1194b import Night

CFG = PromiseConfig.from_config({"comfort_heat": 65, "comfort_cool": 76})
T0 = datetime(2026, 1, 13, 22, 0, tzinfo=UTC)
HOLD_MIN = 190  # 10 min confirmation + the 3 h grace


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def rd(minutes: float, indoor: float, setpoint: float, *, target: float | None = None, action: str = "idle") -> Reading:
    return Reading(
        ts=at(minutes),
        hvac_mode="heat",
        hvac_action=action,
        indoor_f=indoor,
        setpoint_f=setpoint,
        comfort_target_f=target,
        fan_on=False,
        contacts_open=False,
        occupancy="home",
        serves_heat=True,
    )


def _judge(j: PromiseJournal, readings: list[Reading], events: list[tuple[float, str, dict]]) -> list:
    """Feed readings and events in time order and check after every reading, as the coordinator does."""
    todo = sorted(events, key=lambda e: e[0])
    hits = []
    for r in readings:
        while todo and at(todo[0][0]) <= r.ts:
            m, kind, payload = todo.pop(0)
            j.on_event(at(m), kind, payload)
        j.record_reading(r)
        for h in check_p7_comfort_kept(j.window(r.ts), CFG):
            if j.is_new(h.key):  # one report per run, as at home
                hits.append(h)
    return hits


# ── the bedroom correction's own raise (Dec 21) ──────────────────────────────
@pytest.mark.parametrize("direction", ["heat", "cool"])
def test_the_target_is_known_while_the_raised_setpoint_is_being_written(direction: str) -> None:
    """The thermostat's echo lands during the service call: the target must be readable then, and after."""
    n = Night("hvac_fan", direction)
    seen: list[tuple[float, float | None]] = []
    real = n.ae._call_climate

    async def _spy(service, data, *a, **k):
        result = await real(service, data, *a, **k)  # the thermostat now shows the new setpoint
        if service == "set_temperature":
            seen.append((data["temperature"], engine_comfort_target_f(n.ae)))
        return result

    n.ae._call_climate = _spy
    n.ca_writes()
    n.wait(61)  # the loop's first raise
    raised = [(sp, target) for sp, target in seen if abs(sp - n.target) > 1e-6]
    assert raised, f"precondition: the loop raised the setpoint, writes were {seen}"
    assert all(target == pytest.approx(n.target) for _sp, target in raised)
    assert engine_comfort_target_f(n.ae) == pytest.approx(n.target)
    assert n.ae._comfort_target_in_flight_f is None, "only while the write is on its way"


def _dec_21(target_at_the_echo: float | None) -> list:
    j = PromiseJournal()
    readings = [rd(m, 63.86 if m < 30 else 63.68, 65.0) for m in range(0, 60, 5)]
    readings += [rd(59, 63.5, 67.0, target=target_at_the_echo), rd(59.2, 63.5, 67.0, target=65.0, action="heating")]
    j.record_command(Command(at(59), "thermostat", "set_temperature", mode="heat", setpoint_f=67.0))
    return _judge(j, readings, [])


def test_the_bedroom_corrections_own_raise_is_not_a_miss() -> None:
    assert _dec_21(65.0) == []


def test_negative_control_a_room_far_below_a_plain_setpoint_is_a_miss() -> None:
    """With no loop behind it, 67 is what the thermostat should reach: idle 3.5 F below it still counts."""
    (h,) = _dec_21(None)
    assert dict(h.evidence)["depth_f"] == pytest.approx(1.5) and dict(h.evidence)["minutes"] == pytest.approx(59)


# ── a hold that ended (Dec 18) ───────────────────────────────────────────────
_HOLD = [
    (0, "override_detected", {"detected_mode": "heat", "source": "setpoint"}),
    (10, "override_confirmed", {"mode": "heat"}),
    (10, "grace_started", {"source": "manual", "duration_seconds": 10800, "trigger": "override_confirmed"}),
    (HOLD_MIN, "override_cleared", {"was_mode": "heat", "reason": "grace_expired"}),
    (HOLD_MIN, "grace_expired", {"source": "manual"}),
]


def _hold_night() -> list[Reading]:
    """65 -> 66 by the occupant at 0; the bedroom 2.7 F below 66 from 95 to 140 min with the thermostat idle."""
    out = [rd(-5, 64.2, 65.0)]
    out += [rd(m, 63.86 if m < 65 else 63.5 if m < 95 else 63.32, 66.0) for m in range(0, 140, 5)]
    out += [rd(m, 64.8, 66.0) for m in range(140, HOLD_MIN, 5)]
    out += [rd(m, 64.8, 65.0) for m in range(HOLD_MIN, HOLD_MIN + 240, 5)]
    return out


def test_a_hold_that_just_ended_still_covers_its_readings() -> None:
    j = PromiseJournal()
    j.record_command(Command(at(HOLD_MIN), "thermostat", "set_temperature", mode="heat", setpoint_f=65.0))
    assert _judge(j, _hold_night(), _HOLD) == []


def test_negative_control_the_same_night_without_the_hold_is_a_miss() -> None:
    """Effectiveness: only the hold excuses these readings."""
    j = PromiseJournal()
    j.record_command(Command(at(0), "thermostat", "set_temperature", mode="heat", setpoint_f=66.0))
    j.record_command(Command(at(HOLD_MIN), "thermostat", "set_temperature", mode="heat", setpoint_f=65.0))
    assert len(_judge(j, _hold_night(), [])) == 1


def test_a_closed_hold_is_dropped_once_no_reading_it_covers_is_left() -> None:
    j = PromiseJournal()
    for m, kind, payload in _HOLD:
        j.on_event(at(m), kind, payload)
    age = JOURNAL_MAX_AGE.total_seconds() / 60
    assert [e.end_reason for e in j.window(at(HOLD_MIN + age - 1)).episodes] == ["grace_expired"]
    assert j.window(at(HOLD_MIN + age + 1)).episodes == ()
    assert len(j._episode_marks) == 0, "nothing accumulates"


# ── what excuses the hour after a change ─────────────────────────────────────
def _after_a_change(command: bool) -> list:
    """A setpoint change at 0, then 55 minutes of an idle, too cold room; warm afterwards."""
    j = PromiseJournal()
    if command:
        j.record_command(Command(at(0), "thermostat", "set_temperature", mode="heat", setpoint_f=68.0))
    cold = [rd(m, 63.0, 68.0) for m in range(0, 56, 5)]
    warm = [rd(m, 68.0, 68.0) for m in range(60, 400, 5)]
    return _judge(j, [rd(-5, 68.0, 72.0), *cold, *warm], [])


def test_the_hour_after_an_occupants_change_stays_excused_when_the_change_ages_out() -> None:
    assert _after_a_change(command=False) == []


def test_negative_control_the_same_hour_after_climate_advisors_own_change_is_a_miss() -> None:
    assert len(_after_a_change(command=True)) == 1


def test_the_hour_after_a_start_stays_excused_when_its_mark_ages_out() -> None:
    readings = [rd(m, 63.0, 68.0) for m in range(1, 60, 5)] + [rd(m, 68.0, 68.0) for m in range(61, 400, 5)]
    assert _judge(PromiseJournal(), readings, [(0, "startup_coalesced", {})]) == []
    assert len(_judge(PromiseJournal(), readings, [])) == 1


def test_the_context_is_bounded_and_apart_from_the_window() -> None:
    j = PromiseJournal()
    for m in range(0, 600, 5):
        j.record_reading(rd(m, 68.0, 68.0))
        j.record_command(Command(at(m), "thermostat", "set_temperature", setpoint_f=68.0))
    now = at(600)
    w = j.window(now)
    cutoff = now - JOURNAL_MAX_AGE
    assert min(r.ts for r in w.readings) >= cutoff and min(c.ts for c in w.commands) >= cutoff
    assert cutoff - JOURNAL_CONTEXT <= w.prior_readings[0].ts and w.prior_readings[-1].ts < cutoff
    assert cutoff - JOURNAL_CONTEXT <= w.prior_commands[0].ts and w.prior_commands[-1].ts < cutoff
