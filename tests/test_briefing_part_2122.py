"""The daily briefing part (``briefing_live.py``): what a person gets when the day or the zone changes (Issue #2122).

Occupant view: one briefing a day at the set time, another one only when somebody asks for it, and a text on the
dashboard that follows the day without another message. A reading that fails never costs the household its briefing.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from custom_components.climate_advisor import briefing
from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import (
    ATTR_BRIEFING_SHORT,
    BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES,
)
from tests.test_reload_lifecycle import _build, _seed_live_device_states
from tools.sim_harness._loop import run_coro

SLIGHTLY = timedelta(minutes=BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES - 5)
CLEARLY = timedelta(minutes=BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES + 5)


def _day(day_type: str = "warm", high: float = 82.0) -> DayClassification:
    return DayClassification(
        day_type=day_type,
        trend_direction="stable",
        trend_magnitude=1.0,
        today_high=high,
        today_low=60.0,
        tomorrow_high=high,
        tomorrow_low=60.0,
    )


@pytest.fixture
def zone():
    """A real zone on a warm day, its forecast just read: ``(coordinator, home assistant, clock)``."""
    coord, _entry, hass, clock = _build()
    with clock.installed():
        _seed_live_device_states(hass)
        coord.update_interval = timedelta(minutes=30)
        coord._current_classification = _day()
        coord._classification_fetched_at = clock.now()
        yield coord, hass, clock


def _messages(hass) -> list[str]:
    """The services that carried a briefing (a zone also sends other notices)."""
    sent = [a for a in hass.action_log if a["domain"] == "notify"]
    return [a["service"] for a in sent if "HVAC" in a["data"]["message"] and "responding" not in a["data"]["message"]]


def _plan(coord, cutoff, evening_open, reason="outdoor_rise") -> None:
    coord.window_advice._plan = {
        "nat_vent_cutoff": cutoff,
        "nat_vent_cutoff_reason": reason,
        "evening_open_time": evening_open,
    }


# ── sending ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_one_briefing_a_day_and_another_only_on_request(zone):
    coord, hass, clock = zone
    run_coro(coord.briefing.send(clock.now()))
    first = _messages(hass)
    assert len(first) == 2 and "send_email" in first  # the push and the email
    assert coord.briefing.sent_today is True and coord.briefing.short_en() == str(coord.briefing.short) != ""

    run_coro(coord.briefing.send(clock.now()))
    assert _messages(hass) == first
    run_coro(coord.briefing.resend(clock.now(), send_notifications=False))
    assert _messages(hass) == first  # written again for the dashboard only
    run_coro(coord.briefing.resend(clock.now()))
    assert _messages(hass) == first * 2


def test_no_forecast_no_briefing_and_the_next_try_still_sends(zone, monkeypatch):
    coord, hass, clock = zone

    async def nothing(*_a, **_k):
        return None

    coord._classification_fetched_at = None
    with monkeypatch.context() as m:
        m.setattr(coord.weather, "async_snapshot", nothing)
        m.setattr(coord.weather, "async_refresh_hourly", nothing)
        run_coro(coord.briefing.send(clock.now()))
    assert _messages(hass) == [] and coord.briefing.sent_today is False and coord.briefing.short_en() == ""

    coord._classification_fetched_at = clock.now()
    run_coro(coord.briefing.send(clock.now()))
    assert len(_messages(hass)) == 2


@pytest.mark.parametrize(("off", "left"), [("push_briefing", ["send_email"]), ("email_briefing", ["notify"])])
def test_each_channel_has_its_own_switch(zone, off, left):
    coord, hass, clock = zone
    coord.config["notify_service"] = "notify"  # a service name without its domain works too
    coord.config[off] = False
    run_coro(coord.briefing.send(clock.now()))
    assert _messages(hass) == left


@pytest.mark.parametrize("stopped", [False, True])
def test_the_daily_briefing_comes_by_itself_until_the_zone_stops(zone, stopped):
    coord, hass, clock = zone
    if stopped:
        coord.briefing.stop()
        coord.briefing.stop()  # a second call is harmless
    for _ in range(24 * 4):  # one day, its forecast always fresh
        coord._classification_fetched_at = clock.now()
        clock.advance_by(15 * 60)
    assert coord.briefing.sent_today is not stopped
    assert ("send_email" in _messages(hass)) is not stopped


# ── the text on the dashboard follows the day ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("closes", "opens", "rewritten"),
    [
        (SLIGHTLY, timedelta(0), False),
        (CLEARLY, timedelta(0), True),
        (timedelta(0), SLIGHTLY, False),
        (timedelta(0), CLEARLY, True),
        (None, timedelta(0), True),  # no closing time any more
        (timedelta(0), None, True),  # no evening opening any more
    ],
)
def test_the_window_times_are_rewritten_when_they_moved_clearly(zone, closes, opens, rewritten):
    coord, hass, clock = zone
    run_coro(coord.briefing.send(clock.now()))
    close, reopen = clock.now() + timedelta(hours=3), clock.now() + timedelta(hours=11)
    _plan(coord, close, reopen)
    coord.briefing.regenerate_if_stale()
    assert coord.briefing.regenerate_if_stale() is False
    sent = _messages(hass)

    _plan(coord, None if closes is None else close + closes, None if opens is None else reopen + opens)
    assert coord.briefing.regenerate_if_stale() is rewritten
    assert coord.briefing.regenerate_if_stale() is False  # once per change
    assert _messages(hass) == sent  # never another message


def test_nothing_is_rewritten_before_the_first_briefing_or_after_the_day_ended(zone):
    coord, _hass, clock = zone
    assert coord.briefing.regenerate_if_stale() is False
    run_coro(coord.briefing.send(clock.now()))
    text = coord.briefing.full
    coord.briefing.new_day()
    coord._current_classification = _day("hot", 99.0)
    assert coord.briefing.regenerate_if_stale() is False
    assert coord.briefing.full == text  # yesterday's text stays until the next one


def test_the_briefing_goes_out_without_humidity_when_it_cannot_be_read(zone, monkeypatch):
    coord, hass, clock = zone

    def broken(*_a, **_k):
        raise RuntimeError("no sensor")

    monkeypatch.setattr(coord.outdoor_air, "humidity_display", broken)
    run_coro(coord.briefing.send(clock.now()))
    assert len(_messages(hass)) == 2 and "HVAC Mode" in coord.briefing.short


# ── a restart ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_restart_keeps_todays_briefing_and_what_it_was_written_from(zone):
    coord, hass, clock = zone
    _plan(coord, clock.now() + timedelta(hours=3), clock.now() + timedelta(hours=11))
    run_coro(coord.briefing.send(clock.now()))
    coord.briefing.regenerate_if_stale()
    saved = json.loads(json.dumps(coord._build_state_dict()["briefing_state"]))
    shown = coord.briefing.sensor_data()
    # The saved format is permanent: a zone goes back and forth between versions with it.
    assert set(saved) == {
        "sent_today",
        "last_text",
        "last_text_short",
        "last_msg",
        "last_msg_short",
        "briefing_day_type",
        "briefing_today_high",
        "briefing_windows_recommended",
        "briefing_humid_blocking",
        "briefing_outdoor_air_blocking",
        "briefing_nat_vent_cutoff",
        "briefing_nat_vent_cutoff_reason",
        "briefing_evening_open_time",
    }

    fresh = type(coord.briefing)(coord)
    fresh.restore(saved)
    assert fresh.to_state() == saved
    assert fresh.sensor_data() == shown and shown[ATTR_BRIEFING_SHORT]
    assert fresh.sent_today is True
    run_coro(fresh.send(clock.now()))
    assert len(_messages(hass)) == 2  # not sent twice on one day


def test_a_removed_sentence_inside_a_stored_list_still_shows_words():
    """A briefing saved by an older version may name a sentence that was replaced since, at any depth (Issue #2058)."""
    old = {"key": "briefing.cold.bedtime_conservative", "params": {}}
    assert briefing._current_keys({"key": "x", "params": {"lines": [old]}}) == {
        "key": "x",
        "params": {"lines": [{"key": "briefing.cold.bedtime", "params": {}}]},
    }
