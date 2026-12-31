"""An old thermostat reading or a lost "auto" never leaves Climate Advisor's blower running.

Occupant story: a cloud thermostat (Ecobee) shows a fan change minutes late. Climate Advisor turned the blower on to
even out the rooms, read the old "auto", took that for the person's own change and let go of the blower. It could then
run all night.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor import blower_balance_live as bbl
from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS
from custom_components.climate_advisor.blower_handoff import ECHO_S, RESENDS, BlowerHandoff, OffStep
from tests.test_blower_balance_live_1587 import TSTAT, _step, clock, co  # noqa: F401 - fixtures
from tests.test_blower_balancing_runs_1587 import _home_live
from tests.test_fireplace_1545 import _thermostat, fires  # noqa: F401 - fixture

T0 = datetime(2026, 1, 15, 3, 0, tzinfo=UTC)


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


# ------------------------------------------------------------------------------------------------------ the pure rules


def test_an_old_reading_never_hands_the_blower_over():
    h = BlowerHandoff(started=T0)
    assert not h.taken_over(False, _at(1))
    assert not h.taken_over(None, _at(5))
    assert not h.taken_over(False, _at(14)), "never read on: still the reading from before the run"
    assert not h.taken_over(True, _at(15))
    assert h.taken_over(False, _at(16)), "read on, then changed: the person's"


def test_a_reading_that_bounces_back_right_after_the_start_is_not_the_person():
    h = BlowerHandoff(started=T0)
    h.taken_over(True, _at(0))
    assert not h.taken_over(False, _at(1))
    assert not h.taken_over(True, _at(3))


def test_the_off_settles_only_on_a_reading_that_can_be_new():
    h = BlowerHandoff(started=T0)
    h.taken_over(True, _at(5))
    h.off_sent(_at(15))
    assert h.off_step(False, _at(16)) is OffStep.WAIT
    assert h.off_step(None, _at(30)) is OffStep.WAIT
    assert h.off_step(False, _at(20)) is OffStep.DONE


def test_a_run_never_seen_on_waits_longer():
    h = BlowerHandoff(started=T0)
    h.off_sent(_at(2))
    assert h.off_step(False, _at(7)) is OffStep.WAIT
    assert h.off_step(True, _at(8)) is OffStep.SEND, "it did turn on after all"
    h = BlowerHandoff(started=T0)
    h.off_sent(_at(2))
    assert h.off_step(False, _at(12)) is OffStep.DONE


def test_a_lost_off_is_sent_again_and_then_given_up():
    h = BlowerHandoff(started=T0, seen_on=True)
    h.off_sent(_at(15))
    minute, sent = 15, 0
    while (step := h.off_step(True, _at(minute))) is not OffStep.GIVE_UP:
        if step is OffStep.SEND:
            sent += 1
            h.off_sent(_at(minute))
        minute += 1
        assert minute < 60
    assert sent == RESENDS
    assert minute == 15 + (RESENDS + 1) * ECHO_S / 60


def test_the_person_turning_the_fan_on_again_after_a_resend_keeps_it():
    h = BlowerHandoff(started=T0, seen_on=True)
    h.off_sent(_at(15))
    assert h.off_step(True, _at(20)) is OffStep.SEND  # the agreed trade-off: once
    h.off_sent(_at(20))
    assert h.off_step(False, _at(21)) is OffStep.WAIT
    assert h.off_step(True, _at(22)) is OffStep.DONE


def test_after_a_restart_the_first_reading_is_trusted():
    assert BlowerHandoff.restored().off_step(False, T0) is OffStep.DONE
    assert BlowerHandoff.restored().off_step(True, T0) is OffStep.SEND
    unsent = BlowerHandoff(started=T0)
    assert unsent.off_step(False, _at(5)) is OffStep.SEND
    assert unsent.off_step(False, _at(10)) is OffStep.DONE


# ------------------------------------------------------------------------------------------- tests and balancing runs


@pytest.fixture
def slow(co, monkeypatch):  # noqa: F811
    """A thermostat that takes every fan command and shows it only when the test says so."""

    async def _command(entity: str, on: bool) -> bool:
        co.automation_engine.commands.append((entity, on))
        return True

    monkeypatch.setattr(co.automation_engine.fan_owner, "command_blower_trial", _command)
    return co


def _reads(co, value: str) -> None:  # noqa: F811
    co.hass.states.data[TSTAT].attributes["fan_mode"] = value


@pytest.mark.parametrize("home", [False, True])
def test_a_late_on_reading_does_not_leave_the_blower_running(slow, clock, home):  # noqa: F811
    """The night it ran: the thermostat still read "auto" a minute into the run."""
    live = _home_live(slow) if home else bbl.BlowerBalanceLive(slow)
    _step(live, slow)
    clock.advance(1)
    _step(live, slow, "thermostat")
    assert live.run is not None, "the old reading is not the person"
    clock.advance(2)
    _reads(slow, "on")
    clock.advance(5)
    _step(live, slow)
    clock.advance(22)
    clock.timers[-1][1](None)  # the run's time is up
    asyncio.run(slow.drain())
    assert slow.automation_engine.commands == [(TSTAT, True), (TSTAT, False)]
    _reads(slow, "auto")
    clock.advance(5)
    _step(live, slow)
    assert live.store.off_pending is None


def test_a_run_ended_on_an_old_reading_still_sends_the_off(slow, clock):  # noqa: F811
    live = bbl.BlowerBalanceLive(slow)
    _step(live, slow)
    clock.advance(1)
    slow.fire = True
    _step(live, slow)
    assert slow.automation_engine.commands == [(TSTAT, True), (TSTAT, False)]
    assert live.store.off_pending == TSTAT


def test_no_new_run_while_an_off_is_owed_and_a_dead_end_is_said(slow, clock, caplog):  # noqa: F811
    live = bbl.BlowerBalanceLive(slow)
    _step(live, slow)
    _reads(slow, "on")
    clock.advance(5)
    _step(live, slow)
    slow.fire = True
    _step(live, slow)
    slow.fire = False
    for _ in range(RESENDS):
        clock.advance(5)
        _step(live, slow)
        assert live.run is None and live.store.off_pending == TSTAT
    assert slow.automation_engine.commands == [(TSTAT, True)] + [(TSTAT, False)] * (RESENDS + 1)
    clock.advance(5)
    _step(live, slow)
    assert live.store.off_pending is None
    assert ("blower_balance_ended", {"context": None, "why": "off_unconfirmed"}) in slow.events
    assert "still reads its fan on" in caplog.text


def test_an_off_owed_at_a_restart_is_sent_again_until_it_works(slow, clock):  # noqa: F811
    live = bbl.BlowerBalanceLive(slow)
    live.restore({"version": 1, "off_pending": TSTAT})
    slow.config["blower_balance_learning"] = False
    _reads(slow, "on")
    _step(live, slow)
    clock.advance(5)
    _step(live, slow)
    assert slow.automation_engine.commands == [(TSTAT, False)] * 2
    _reads(slow, "auto")
    clock.advance(5)
    _step(live, slow)
    assert live.store.off_pending is None


# ------------------------------------------------------------------------------------------------------- the fireplace


def test_a_late_reading_does_not_hand_the_fireplace_blower_over(fires, monkeypatch):  # noqa: F811
    f = fires()
    live = f.coord.fireplace
    f.set_signal(30, "on")
    with monkeypatch.context() as m:
        m.setattr(live, "_blower_live_on", lambda: False)
        f.room(40, 72.0)
        f.room(46, 72.5)
        assert f.fan_modes() == ["on"] and not live._session.blower_declined
    f.room(50, 72.5)
    f.set_signal(60, "off")
    assert f.fan_modes() == ["on", "auto"]


def test_a_lost_fireplace_off_is_sent_again(fires):  # noqa: F811
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    f.go(50)
    f.set_signal(55, "off")
    assert f.fan_modes() == ["on", "auto"] and f.coord.fireplace._session.blower_off_pending
    _thermostat(f, 56, "heat", fan_mode="on")  # the off never arrived
    f.go(66)
    assert f.fan_modes() == ["on", "auto", "auto"]
    f.go(76)
    assert not f.coord.fireplace._session.blower_off_pending


# ----------------------------------------------------------------------------------------------------------- Activity


@pytest.mark.parametrize(
    ("kind", "why", "words"),
    [
        ("blower_trial_ended", "released", "changed outside Climate Advisor"),
        ("blower_balance_ended", "released", "changed outside Climate Advisor"),
        ("blower_balance_ended", "off_unconfirmed", "check its fan setting"),
        ("fireplace_circulation_stopped", "off_unconfirmed", "check its fan setting"),
        ("blower_trial_ended", "finished", "Blower test ended"),
        ("blower_balance_ended", "finished", "Blower balancing ended"),
    ],
)
def test_activity_says_who_has_the_blower(kind, why, words):
    assert words in str(EVENT_RENDERERS[kind]({"why": why}, "fahrenheit")[0])
