"""Issue #1981: the arrival window's own rules (pure)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import arrival_window as aw

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)


def test_a_window_is_kept_as_set_and_survives_a_restart():
    window = aw.new_window(NOW + 5 * H, NOW + 7 * H, NOW)
    assert (window.earliest, window.latest, window.started_at) == (NOW + 5 * H, NOW + 7 * H, None)
    assert aw.window_from_state(window.to_state()) == window
    started = aw.ArrivalWindow(window.earliest, window.latest, NOW + 3 * H)
    assert aw.window_from_state(started.to_state()) == started


def test_a_start_already_past_means_from_now_on():
    assert aw.new_window(NOW - H, NOW + H, NOW).earliest == NOW


@pytest.mark.parametrize(
    ("first", "last", "code"),
    [
        (2 * H, H, aw.ERROR_ORDER),
        (H, H, aw.ERROR_ORDER),
        (-3 * H, -H, aw.ERROR_PAST),
        (H, 13 * H + timedelta(minutes=1), aw.ERROR_WIDE),
    ],
)
def test_a_window_that_makes_no_sense_is_refused(first, last, code):
    with pytest.raises(aw.ArrivalWindowError) as err:
        aw.new_window(NOW + first, NOW + last, NOW)
    assert err.value.code == code


def test_twelve_hours_and_a_year_ahead_are_fine():
    ahead = timedelta(days=365)
    assert aw.new_window(NOW + ahead, NOW + ahead + 12 * H, NOW).latest == NOW + ahead + 12 * H


def test_the_width_is_real_hours_across_a_clock_change():
    rome = ZoneInfo("Europe/Rome")
    first = datetime(2026, 10, 24, 20, 0, tzinfo=rome)  # the clocks go back that night: 13 real hours until 8:00
    with pytest.raises(aw.ArrivalWindowError):
        aw.new_window(first, datetime(2026, 10, 25, 8, 0, tzinfo=rome), NOW - timedelta(days=90))
    assert aw.new_window(first, datetime(2026, 10, 25, 7, 0, tzinfo=rome), NOW - timedelta(days=90))


@pytest.mark.parametrize("raw", [None, [], {}, {"earliest": "x", "latest": "y"}, {"earliest": NOW.isoformat()}])
def test_an_unreadable_saved_window_is_no_window(raw):
    assert aw.window_from_state(raw) is None


def _span(started: bool, now: datetime = NOW) -> aw.ArrivalSpan:
    return aw.ArrivalSpan(NOW, NOW + 2 * H, NOW + 4 * H, started, lambda: now)


def test_a_planned_start_counts_only_for_instants_ahead():
    assert not _span(False).covers(NOW)
    assert _span(False).covers(NOW + H)
    assert _span(True).covers(NOW)
    assert not _span(True).covers(NOW + 4 * H)
    assert not _span(True).covers(NOW - H)


def test_the_band_is_the_openings_until_the_window_opens():
    span = _span(True)
    assert span.band_time(NOW + H) == NOW + 2 * H
    assert span.band_time(NOW + 3 * H) == NOW + 3 * H


def test_the_config_reader():
    assert aw.arrival_span({}) is None
    assert aw.arrival_span({aw.ARRIVAL_KEY: _span(False)}) is None
    assert aw.arrival_span({aw.ARRIVAL_KEY: _span(False)}, NOW + H) is not None
    assert aw.arrival_span({aw.ARRIVAL_KEY: _span(True)}) is not None
