"""Issue #1872 (review C N1/N2): the plan simulation runs the whole-house fan the way the live fan does.

Occupant view: on a warm day with a window open, the predicted-indoor chart and plan must not show the fan cooling the
house below the point where Climate Advisor's own fan switches off (the cycle-off point); after it stops, the fan
comes back only at the cycle-on point, as the live session's cycling does.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.climate_advisor.nat_vent_cycling import nat_vent_band
from custom_components.climate_advisor.operation_timeline import (
    Segment,
    TimelineSnapshot,
    _forecast_at,
    fan_session_step,
)

_NOW = datetime(2026, 7, 20, 18, 0, tzinfo=UTC)


def _snap(peak: float = 90.0) -> TimelineSnapshot:
    hourly = [(_NOW + timedelta(hours=h), 60.0 if h <= 2 else peak) for h in range(1, 25)]
    return TimelineSnapshot(now=_NOW, fan_mode="whole_house_fan", comfort_cool=75.0, hourly=hourly)


def _seg() -> Segment:
    return Segment(
        start=_NOW,
        end=_NOW + timedelta(hours=24),
        floor=68.0,
        ceiling=75.0,
        active="floor",
        context="comfort",
        mode="off",
        asleep=False,
        occupancy="home",
    )


def test_the_fan_never_runs_below_the_cycle_off_point_and_restarts_at_the_on_point() -> None:
    snap, seg = _snap(), _seg()
    band = nat_vent_band(comfort_heat_raw=68.0, comfort_cool=75.0, sleep_heat=68.0, in_sleep_window=False, hysteresis=1)
    session, fan = False, False
    at = _NOW.timestamp()
    # indoor falls from 73 F to 69 F, then warms back to 73 F (outdoor 60 F, a 90 F day ahead: a cooling need)
    path = [73.0, 72.0, 71.0, 70.6, 70.4, 70.0, 69.6, 69.2, 69.6, 70.4, 71.5, 72.4, 72.6, 73.0]
    seen: list[tuple[float, bool]] = []
    for indoor in path:
        session, fan = fan_session_step(snap, seg, 60.0, indoor, session_active=session, fan_was_on=fan, at_epoch=at)
        seen.append((indoor, fan))
    assert all(not on for t, on in seen if t <= band.off), seen
    assert dict(seen)[72.4] is False and dict(seen)[72.6] is True  # back on only at the on point (72.5)
    assert session  # the session stays open while the window does


def test_the_session_ends_at_the_hard_exit() -> None:
    snap, seg = _snap(), _seg()
    session, fan = fan_session_step(snap, seg, 60.0, 73.0, session_active=False, fan_was_on=False, at_epoch=None)
    assert (session, fan) == (True, True)
    assert fan_session_step(snap, seg, 60.0, 68.0, session_active=True, fan_was_on=False) == (False, False)


def test_the_forecast_cache_follows_the_snapshot_list() -> None:
    """Review C N2: a new snapshot (a new hourly list) never reads the previous list's answers."""
    at = _NOW.timestamp()
    assert _forecast_at(_snap(90.0), at)[1] == 90.0
    assert _forecast_at(_snap(70.0), at)[1] == 70.0
