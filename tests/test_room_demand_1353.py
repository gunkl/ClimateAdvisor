"""Per-room demand decision table (Issue #1353, R3a PR 2): hysteresis, dwell, stale, units, band changes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor import room_demand as rd
from custom_components.climate_advisor.const import (
    ROOM_DROPOUT_GRACE_MINUTES,
    ROOM_ENTER_MARGIN_F,
    ROOM_MIN_HOLD_MINUTES,
    ROOM_RELEASE_MARGIN_F,
    ROOM_STALE_MINUTES,
)
from custom_components.climate_advisor.temperature import to_fahrenheit

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
BAND = {"heat": 68.0, "cool": 75.0, "context": "comfort", "provisional": False}
H, C, S = rd.STATE_HEAT_NEEDED, rd.STATE_COOL_NEEDED, rd.STATE_SATISFIED
LONG_AGO = NOW - timedelta(hours=1)  # a latch well past the minimum hold


def decide(temp, *, latch=None, since=None, band=BAND, last_seen=NOW, available=True, now=NOW):
    return rd.decide_room_demand(
        temp_f=temp,
        band=band,
        latch_state=latch,
        latch_since=since,
        last_seen=last_seen,
        available=available,
        now=now,
    )


def test_constants():
    assert (ROOM_ENTER_MARGIN_F, ROOM_RELEASE_MARGIN_F, ROOM_MIN_HOLD_MINUTES, ROOM_STALE_MINUTES) == (
        0.5,
        0.5,
        10,
        120,
    )


# ---- entry thresholds (fresh latch), each edge +/- epsilon ----
@pytest.mark.parametrize(
    ("temp", "state"),
    [
        (67.4999, H),
        (67.5, S),  # exactly low - 0.5: not past it
        (67.5001, S),
        (72.0, S),
        (75.4999, S),
        (75.5, S),  # exactly high + 0.5
        (75.5001, C),
    ],
)
def test_entry_edges(temp, state):
    assert decide(temp).state == state


def test_fresh_entry_latches_with_now():
    r = decide(60.0)
    assert (r.state, r.latch_state, r.latch_since) == (H, H, NOW)


def test_delta_signed_and_unrounded():
    assert decide(66.25).delta_f == pytest.approx(-1.75)
    assert decide(77.3).delta_f == pytest.approx(2.3)
    assert decide(70.0).delta_f == 0.0
    assert decide(68.0).delta_f == 0.0
    assert decide(75.0).delta_f == 0.0
    # delta is distance outside the band, not outside the hysteresis margin
    assert decide(67.8).state == S
    assert decide(67.8).delta_f == pytest.approx(-0.2)


# ---- units: a C-origin sensor is converted to F by the caller ----
@pytest.mark.parametrize(
    ("celsius", "state"),
    [(19.0, H), (19.8, S), (20.0, S), (23.0, S), (24.1, S), (24.2, C), (24.5, C)],
)
def test_celsius_origin_inputs(celsius, state):
    # Band 68..75 F = 20.0..23.89 C
    assert decide(to_fahrenheit(celsius, "celsius")).state == state


def test_celsius_and_fahrenheit_same_real_temp_agree():
    for f in (66.0, 67.4, 67.6, 70.0, 75.4, 75.6, 80.0):
        c = (f - 32) * 5 / 9
        assert decide(to_fahrenheit(c, "celsius")).state == decide(f).state


# ---- hysteresis: release only once 0.5 F back inside ----
@pytest.mark.parametrize(
    ("temp", "state"),
    [(67.0, H), (68.0, H), (68.4999, H), (68.5, S), (68.5001, S), (70.0, S)],
)
def test_heat_release(temp, state):
    assert decide(temp, latch=H, since=LONG_AGO).state == state


@pytest.mark.parametrize(
    ("temp", "state"),
    [(76.0, C), (75.0, C), (74.5001, C), (74.5, S), (74.4999, S), (72.0, S)],
)
def test_cool_release(temp, state):
    assert decide(temp, latch=C, since=LONG_AGO).state == state


def test_satisfied_does_not_reenter_inside_margin():
    # Released at 68.5; drifting to 67.6 (inside the entry margin) stays satisfied
    assert decide(67.6, latch=S, since=LONG_AGO).state == S
    assert decide(67.4, latch=S, since=LONG_AGO).state == H


def test_no_chatter_around_edge():
    # Walk a noisy trace around the low edge; with the dwell satisfied the state changes only at the margins
    state, since = None, None
    seen = []
    t = NOW
    for temp in (68.2, 67.6, 67.4, 67.9, 68.3, 68.49, 68.6, 68.1, 67.7, 67.45):
        t += timedelta(minutes=15)
        r = decide(temp, latch=state, since=since, now=t, last_seen=t)
        state, since = r.latch_state, r.latch_since
        seen.append(state)
    assert seen == [S, S, H, H, H, H, S, S, S, H]


# ---- 10-minute dwell ----
def test_dwell_blocks_release_before_ten_minutes():
    entered = NOW - timedelta(minutes=9, seconds=59)
    r = decide(70.0, latch=H, since=entered)
    assert (r.state, r.latch_state, r.latch_since) == (H, H, entered)


def test_dwell_allows_change_at_ten_minutes():
    entered = NOW - timedelta(minutes=10)
    r = decide(70.0, latch=H, since=entered)
    assert (r.state, r.latch_since) == (S, NOW)


def test_dwell_allows_change_after_ten_minutes():
    r = decide(70.0, latch=H, since=NOW - timedelta(minutes=10, seconds=1))
    assert r.state == S


def test_dwell_blocks_entry_from_satisfied():
    entered = NOW - timedelta(minutes=3)
    r = decide(60.0, latch=S, since=entered)
    assert (r.state, r.latch_since) == (S, entered)
    assert r.delta_f == pytest.approx(-8.0)  # delta still tracks the real reading


def test_dwell_applies_to_direct_flip():
    entered = NOW - timedelta(minutes=5)
    held = decide(80.0, latch=H, since=entered)
    assert held.state == H
    flipped = decide(80.0, latch=H, since=NOW - timedelta(minutes=10))
    assert (flipped.state, flipped.latch_since) == (C, NOW)
    flipped2 = decide(60.0, latch=C, since=NOW - timedelta(minutes=11))
    assert flipped2.state == H


def test_latch_without_entry_time_may_change_at_once():
    assert decide(70.0, latch=H, since=None).state == S


def test_unknown_latch_state_treated_as_fresh():
    r = decide(60.0, latch="bogus", since=NOW)
    assert (r.state, r.latch_since) == (H, NOW)


def test_clock_going_backwards_does_not_freeze():
    assert decide(70.0, latch=H, since=NOW + timedelta(minutes=1)).state == S


def test_naive_latch_since_against_aware_now_does_not_raise():
    r = decide(70.0, latch=H, since=datetime(2026, 12, 3, 11, 59))
    assert (r.state, r.latch_since) == (S, NOW)


def test_repeated_calls_keep_original_entry_time():
    t0 = NOW
    r = decide(60.0, now=t0, last_seen=t0)
    assert (r.state, r.latch_since) == (H, t0)
    # Recovered reading, polled every minute: the held state keeps the ORIGINAL entry time
    state, since = r.latch_state, r.latch_since
    for minute in range(1, 10):
        t = t0 + timedelta(minutes=minute)
        r = decide(70.0, latch=state, since=since, now=t, last_seen=t)
        assert (r.state, r.latch_since) == (H, t0), minute
        state, since = r.latch_state, r.latch_since
    t = t0 + timedelta(minutes=10)
    r = decide(70.0, latch=state, since=since, now=t, last_seen=t)
    assert (r.state, r.latch_since) == (S, t)


def test_repeated_calls_five_minute_steps_release_at_ten_not_fifteen():
    t0 = NOW
    r = decide(60.0, now=t0, last_seen=t0)
    seen = []
    for minute in (5, 10):
        t = t0 + timedelta(minutes=minute)
        r = decide(70.0, latch=r.latch_state, since=r.latch_since, now=t, last_seen=t)
        seen.append(r.state)
    assert seen == [H, S]


# ---- stale / unavailable / non-numeric ----
@pytest.mark.parametrize(("age", "state"), [(119, H), (120, H), (121, rd.STATE_UNAVAILABLE)])
def test_stale_boundary(age, state):
    r = decide(60.0, last_seen=NOW - timedelta(minutes=age))
    assert r.state == state


def test_stale_resets_latch_and_delta():
    r = decide(60.0, latch=H, since=LONG_AGO, last_seen=NOW - timedelta(minutes=130))
    assert r == rd.RoomDemand(rd.STATE_UNAVAILABLE, None, None, None)


def test_missing_last_seen_is_fresh_like_is_sensor_stale():
    assert decide(60.0, last_seen=None).state == H


def test_naive_last_seen_against_aware_now_is_fresh():
    assert decide(60.0, last_seen=datetime(2026, 12, 3, 1, 0)).state == H


def test_stale_rule_is_the_shared_helper():
    from custom_components.climate_advisor.temperature import is_timestamp_stale

    assert is_timestamp_stale(NOW - timedelta(minutes=120), 2.0, NOW) is False
    assert is_timestamp_stale(NOW - timedelta(minutes=121), 2.0, NOW) is True


def test_future_update_time_is_fresh():
    assert decide(60.0, last_seen=NOW + timedelta(minutes=5)).state == H


def test_unavailable_flag():
    r = decide(60.0, latch=H, since=LONG_AGO, available=False)
    assert r == rd.RoomDemand(rd.STATE_UNAVAILABLE, None, None, None)


@pytest.mark.parametrize("bad", [None, "unknown", "unavailable", "", "70.5", True, float("nan"), float("inf"), [1]])
def test_non_numeric(bad):
    r = decide(bad, latch=H, since=LONG_AGO)
    assert r == rd.RoomDemand(rd.STATE_UNAVAILABLE, None, None, None)


def test_recovery_after_unavailable_starts_fresh_without_dwell():
    gone = decide(None, latch=H, since=NOW)
    back = decide(70.0, latch=gone.latch_state, since=gone.latch_since)
    assert (back.state, back.latch_since) == (S, NOW)


def test_integer_reading_accepted():
    assert decide(60).state == H


# ---- band changes mid-latch ----
def test_band_change_reevaluates_latched_state():
    away = {"heat": 62.0, "cool": 80.0, "context": "away"}
    # 66 F is heat_needed under 68..75, but satisfied (and well inside) under the away band
    assert decide(66.0).state == H
    r = decide(66.0, latch=H, since=LONG_AGO, band=away)
    assert r.state == S and r.delta_f == 0.0


def test_band_change_still_obeys_dwell():
    away = {"heat": 62.0, "cool": 80.0}
    entered = NOW - timedelta(minutes=4)
    r = decide(66.0, latch=H, since=entered, band=away)
    assert (r.state, r.latch_since) == (H, entered)
    assert r.delta_f == 0.0


def test_band_change_can_flip_to_cool():
    summer = {"heat": 60.0, "cool": 64.0}
    assert decide(70.0, latch=H, since=LONG_AGO, band=summer).state == C


@pytest.mark.parametrize("band", [None, {}, {"heat": 68.0}, {"heat": None, "cool": 75.0}, {"heat": "x", "cool": 75.0}])
def test_bad_band_is_unavailable(band):
    assert decide(70.0, band=band).state == rd.STATE_UNAVAILABLE


def test_band_edges_helper():
    assert rd.band_edges(BAND) == (68.0, 75.0)
    assert rd.band_edges({"heat": 68, "cool": 75}) == (68.0, 75.0)
    assert rd.band_edges(None) is None


# ---- helpers ----
def test_offset_from_main():
    assert rd.offset_from_main(70.0, 68.5) == pytest.approx(1.5)
    assert rd.offset_from_main(66.0, 68.0) == pytest.approx(-2.0)
    assert rd.offset_from_main(None, 68.0) is None
    assert rd.offset_from_main(70.0, None) is None
    assert rd.offset_from_main("x", 68.0) is None
    assert rd.offset_from_main(70.0, float("nan")) is None


def test_translation_keys():
    assert rd.state_translation_key(H) == "heat_needed"
    assert rd.state_translation_key(C) == "cool_needed"
    assert rd.state_translation_key(S) == "satisfied"
    assert rd.state_translation_key(rd.STATE_UNAVAILABLE) is None
    assert rd.state_translation_key("nope") is None


def test_module_has_no_homeassistant_import():
    import inspect

    assert "homeassistant" not in inspect.getsource(rd)


def test_unchanged_state_keeps_original_entry_time_across_polls():
    r = decide(60.0, now=NOW, last_seen=NOW)
    for minute in (1, 5, 6, 11, 16):
        t = NOW + timedelta(minutes=minute)
        r = decide(60.0, latch=r.latch_state, since=r.latch_since, now=t, last_seen=t)
        assert (r.state, r.latch_since) == (H, NOW), minute


# ---- the dropout grace: the latch survives a short unavailable period ----
GAP_NOW = NOW + timedelta(minutes=30)
UNAVAILABLE = decide(None, available=False)


def test_dropout_grace_is_fifteen_minutes():
    assert ROOM_DROPOUT_GRACE_MINUTES == 15


@pytest.mark.parametrize(
    ("gap_minutes", "kept"),
    [
        (0, True),
        (5, True),
        (ROOM_DROPOUT_GRACE_MINUTES, True),  # exactly the grace is still remembered
        (ROOM_DROPOUT_GRACE_MINUTES + 0.01, False),
        (20, False),
        (-1, False),  # the clock moved back: never carry a latch across bad time
    ],
)
def test_latch_for_decision_forgets_only_after_the_grace(gap_minutes, kept):
    gap_start = GAP_NOW - timedelta(minutes=gap_minutes)
    latch = rd.RoomLatch(H, NOW, gap_start)
    assert rd.latch_for_decision(latch, GAP_NOW) == ((H, NOW) if kept else (None, None))


def test_latch_for_decision_without_a_gap_is_the_latch():
    assert rd.latch_for_decision(rd.RoomLatch(C, NOW), GAP_NOW) == (C, NOW)
    assert rd.latch_for_decision(rd.RoomLatch(), GAP_NOW) == (None, None)


def test_latch_for_decision_with_an_incomparable_gap_start_forgets():
    naive = datetime(2026, 12, 3, 12, 0)
    assert rd.latch_for_decision(rd.RoomLatch(H, NOW, naive), GAP_NOW) == (None, None)


def test_a_reading_decision_becomes_the_latch_and_ends_a_gap():
    reading = decide(60.0)
    assert rd.latch_after(rd.RoomLatch(S, LONG_AGO, NOW), reading, NOW) == rd.RoomLatch(H, NOW, None)


def test_an_unavailable_decision_keeps_the_latch_and_starts_the_gap():
    held = rd.RoomLatch(H, NOW)
    first = rd.latch_after(held, UNAVAILABLE, GAP_NOW)
    assert first == rd.RoomLatch(H, NOW, GAP_NOW)
    later = rd.latch_after(first, UNAVAILABLE, GAP_NOW + timedelta(minutes=ROOM_DROPOUT_GRACE_MINUTES))
    assert later == rd.RoomLatch(H, NOW, GAP_NOW), "the gap started once: it is not restarted by each unavailable"
    over = rd.latch_after(first, UNAVAILABLE, GAP_NOW + timedelta(minutes=ROOM_DROPOUT_GRACE_MINUTES, seconds=1))
    assert over == rd.RoomLatch(), "an outage past the grace drops the latch"


def test_unavailable_with_nothing_held_stays_nothing_held():
    assert rd.latch_after(rd.RoomLatch(), UNAVAILABLE, GAP_NOW).state is None


def _run(readings):
    """Feed (minutes, temp or None) readings through decide + the latch helpers; return the visible states."""
    held = rd.RoomLatch()
    out = []
    for minute, temp in readings:
        now = NOW + timedelta(minutes=minute)
        state, since = rd.latch_for_decision(held, now)
        decision = decide(temp, latch=state, since=since, last_seen=now, available=temp is not None, now=now)
        held = rd.latch_after(held, decision, now)
        out.append(decision.state)
    return out


def test_a_room_in_the_release_zone_survives_a_blip_and_returns_with_its_state():
    release_zone = BAND["heat"] + ROOM_RELEASE_MARGIN_F - 0.3  # inside the band, not yet far enough inside to release
    cold = BAND["heat"] - 2.0
    states = _run([(0, cold), (20, release_zone), (25, None), (30, release_zone)])
    assert states == [H, H, rd.STATE_UNAVAILABLE, H], "without the grace the room would return as satisfied"


def test_a_room_in_the_release_zone_after_a_long_outage_starts_fresh():
    release_zone = BAND["heat"] + ROOM_RELEASE_MARGIN_F - 0.3
    states = _run([(0, BAND["heat"] - 2.0), (20, release_zone), (25, None), (41, None), (45, release_zone)])
    assert states == [H, H, rd.STATE_UNAVAILABLE, rd.STATE_UNAVAILABLE, S]


def test_the_hold_clock_runs_through_the_gap():
    cold = BAND["heat"] - 2.0
    inside = BAND["heat"] + 2.0  # well inside: wants satisfied
    # entered at minute 0, blip from 2 to 7, back at minute 8 (inside the 10-minute hold), then at minute 11.
    assert _run([(0, cold), (2, None), (8, inside), (11, inside)]) == [H, rd.STATE_UNAVAILABLE, H, S]
