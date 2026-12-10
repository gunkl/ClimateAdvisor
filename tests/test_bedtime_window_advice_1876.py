"""Issue #1876: bedtime window advice (advice only; Climate Advisor cannot close windows).

Occupant view: on a cool autumn evening with the windows open, Climate Advisor projects the bedroom (the sleep-window
comfort sensor) to wake time with the learned open-window rate and the forecast overnight low. If it would pass the
sleep floor before morning, the open-window advice is withdrawn and the occupant is told once that night: "Close the
windows before bed - the bedroom would drop to about X by morning". Not on a warm night, not while cooling is still
needed, not while away.

Each test fails if the behaviour it names is deleted.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.climate_advisor.bedtime_window_advice import (
    ADVICE_CLOSE,
    ADVICE_COOLING_NEEDED,
    ADVICE_NO_DATA,
    ADVICE_STAYS_ABOVE,
    BedtimeWindowInputs,
    cooling_still_needed,
    decide_bedtime_window_advice,
    open_window_rate,
    projected_temp,
)
from custom_components.climate_advisor.const import DEFAULT_OPEN_WINDOW_RATE_PER_H
from custom_components.climate_advisor.nat_vent_gate import (
    VENT_RATE_SOURCE_DEFAULT,
    VENT_RATE_SOURCE_WINDOW,
    hours_to_threshold,
)
from tools.sim_harness.run_production import FakeHassSession

# ── the pure projection ──────────────────────────────────────────────────────────────────────────────────────────


def _inputs(**over: Any) -> BedtimeWindowInputs:
    base: dict[str, Any] = {
        "bedroom_f": 67.0,
        "overnight_low_f": 48.0,
        "hours_to_wake": 9.0,
        "sleep_floor_f": 66.0,
        "rate": open_window_rate(None),
        "cooling_needed": False,
    }
    base.update(over)
    return BedtimeWindowInputs(**base)


class TestProjection:
    def test_cold_night_crosses_the_floor_before_wake(self):
        a = decide_bedtime_window_advice(_inputs())
        assert a.outcome == ADVICE_CLOSE and a.close_before_bed
        assert a.projected_wake_f == pytest.approx(48.0 + 19.0 * math.exp(-0.025 * 9.0))
        assert a.hours_to_floor == pytest.approx(
            hours_to_threshold(indoor=67.0, outdoor=48.0, threshold=66.0, rate_per_h=0.025)
        )

    def test_warm_night_stays_above_the_floor(self):
        a = decide_bedtime_window_advice(_inputs(bedroom_f=70.5, overnight_low_f=62.0))
        assert a.outcome == ADVICE_STAYS_ABOVE and not a.close_before_bed
        assert a.projected_wake_f > 66.0

    def test_low_at_or_above_the_floor_never_crosses(self):
        a = decide_bedtime_window_advice(_inputs(overnight_low_f=66.5))
        assert a.outcome == ADVICE_STAYS_ABOVE and a.hours_to_floor == math.inf

    def test_cooling_still_needed_withholds_the_advice(self):
        a = decide_bedtime_window_advice(_inputs(cooling_needed=True))
        assert a.outcome == ADVICE_COOLING_NEEDED and not a.close_before_bed

    @pytest.mark.parametrize("over", [{"bedroom_f": None}, {"overnight_low_f": None}, {"hours_to_wake": 0.0}])
    def test_missing_data_says_nothing(self, over):
        assert decide_bedtime_window_advice(_inputs(**over)).outcome == ADVICE_NO_DATA

    def test_bedroom_already_at_the_floor_is_told_to_close(self):
        assert decide_bedtime_window_advice(_inputs(bedroom_f=65.8)).close_before_bed

    def test_projection_is_the_forward_form_of_the_time_to_floor_helper(self):
        h = hours_to_threshold(indoor=67.0, outdoor=48.0, threshold=66.0, rate_per_h=0.025)
        assert projected_temp(indoor=67.0, outdoor=48.0, rate_per_h=0.025, hours=h) == pytest.approx(66.0)


class TestRate:
    def test_learned_window_rate_is_used(self):
        r = open_window_rate({"k_vent_window": -0.023, "k_vent_fan": -0.103})
        assert r.per_h == pytest.approx(0.023) and r.source == VENT_RATE_SOURCE_WINDOW

    def test_fan_rate_never_stands_in_for_open_windows(self):
        r = open_window_rate({"k_vent_fan": -0.103})
        assert r.per_h == DEFAULT_OPEN_WINDOW_RATE_PER_H and r.source == VENT_RATE_SOURCE_DEFAULT

    def test_a_faster_learned_rate_advises_sooner(self):
        slow = decide_bedtime_window_advice(_inputs(bedroom_f=69.0, overnight_low_f=58.0))
        fast = decide_bedtime_window_advice(
            _inputs(bedroom_f=69.0, overnight_low_f=58.0, rate=open_window_rate({"k_vent_window": -0.08}))
        )
        assert not slow.close_before_bed and fast.close_before_bed


class TestCoolingNeed:
    def test_room_above_mid_band_still_needs_cooling(self):
        assert cooling_still_needed(
            bedroom_f=71.5, comfort_heat=68, comfort_cool=74, nat_vent_delta=3, forecast_max_24h_f=70
        )

    def test_hot_day_ahead_still_needs_cooling(self):
        assert cooling_still_needed(
            bedroom_f=67, comfort_heat=68, comfort_cool=74, nat_vent_delta=3, forecast_max_24h_f=77
        )

    def test_the_four_october_nights_do_not_count_as_cooling_need(self):
        """The harmful nights had a 74-75 F forecast max: below comfort_cool + delta (77 F)."""
        assert not cooling_still_needed(
            bedroom_f=67.1, comfort_heat=68, comfort_cool=74, nat_vent_delta=3, forecast_max_24h_f=75
        )


# ── the coordinator: surfaces, the notice, once per night (FakeHassSession = real coordinator + engine) ──────────

WINDOW = "binary_sensor.bedroom_window"


def _t(day: str, hhmm: str) -> str:
    return f"{day}T{hhmm}:00"


def _at(day: str, hhmm: str) -> datetime:
    return datetime.fromisoformat(_t(day, hhmm)).replace(tzinfo=UTC)


def _hourly(day: str, temps: list[float]) -> list[dict]:
    t0 = _at(day, "19:00")
    return [{"datetime": (t0 + timedelta(hours=i)).isoformat(), "temperature": v} for i, v in enumerate(temps)]


def _session(day: str, *, indoor: float, low: float, **config: Any) -> FakeHassSession:
    temps = [max(low, t) for t in (58, 56, 55, 54, 53, 52, 51, 50, 49)] + [low, low, low, low, low + 1]
    scenario = {
        "name": "bedtime_window_advice_1876",
        "use_coordinator": True,
        "skip_startup_coalesce": True,
        "hourly_forecast": _hourly(day, temps),
        "config": {
            "comfort_heat": 68,
            "comfort_cool": 74,
            "setback_heat": 60,
            "setback_cool": 80,
            "sleep_heat": 66,
            "sleep_time": "21:00",
            "wake_time": "06:30",
            "initial_thermostat_mode": "heat",
            "outdoor_temp_source": "sensor",
            "outdoor_temp_entity": "sensor.outdoor_temp",
            "door_window_sensors": [WINDOW],
            **config,
        },
        "events": [{"time": _t(day, "19:00"), "type": "temp_update", "indoor_f": indoor, "outdoor_f": 58.0}],
    }
    session = FakeHassSession(scenario, use_coordinator=True)
    session.feed(scenario["events"][0])
    _go(
        session,
        day,
        "19:01",
        {
            "type": "classification",
            "day_type": "mild",
            "hvac_mode": "heat",
            "today_high": 73,
            "today_low": 52,
            "tomorrow_low": low,
            "tomorrow_high": 70,
            "windows_recommended": True,
            "window_open_time": "17:00",
            "window_close_time": "23:00",
        },
    )
    return session


def _go(session: FakeHassSession, day: str, hhmm: str, event: dict, settle_s: int = 30) -> None:
    session.advance_to(_at(day, hhmm))
    session.feed({"time": _t(day, hhmm), **event})
    session.advance_to(_at(day, hhmm) + timedelta(seconds=settle_s))


def _notices(session: FakeHassSession) -> list[dict]:
    return [e for e in session.coordinator._event_log if e.get("type") == "bedtime_close_windows_advised"]


def _pushes(session: FakeHassSession) -> list[dict]:
    return [
        a
        for a in session.fake_hass.action_log
        if a.get("domain") == "notify" and "before bed" in str((a.get("data") or {}).get("message", ""))
    ]


DAY = "2026-10-24"


class TestCoordinator:
    def test_one_notice_per_night_with_the_window_open(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "19:55"))
            assert _notices(session) == [], "not before the advice period (60 min before bed)"
            session.advance_to(_at(DAY, "20:10"))
            assert len(_notices(session)) == 1
            assert _pushes(session)[0]["data"]["message"] == (
                "Close the windows before bed — the bedroom would drop to about 63°F by morning."
            )
            session.advance_to(_at(DAY, "23:30"))
            assert len(_notices(session)) == 1, "one per night"

    def test_open_window_advice_is_withdrawn(self):
        """69 F in a 68-74 band with cooler air outside: by the live readings alone the windows stay recommended."""
        with _session(DAY, indoor=69.0, low=48.0) as session:
            session.advance_to(_at(DAY, "20:10"))
            assert session.coordinator._current_classification.windows_recommended is False

    def test_card_with_the_window_open_says_close_before_bed(self):
        with _session(DAY, indoor=69.0, low=48.0) as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "20:10"))
            c = session.coordinator
            card = c._compute_next_action(
                c._current_classification,
                indoor_temp=69.0,
                outdoor_temp=56.0,
                windows_physically_open=True,
                ae=c.automation_engine,
            )
            assert card.code == "close_windows_before_bed"
            assert str(card).startswith("Close the windows before bed")

    def test_warm_night_sends_nothing(self):
        with _session(DAY, indoor=70.5, low=62.0) as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "22:00"))
            assert _notices(session) == []

    def test_not_sent_while_away(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            session.coordinator._occupancy_mode = "away"
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "22:00"))
            assert _notices(session) == []

    def test_windows_closed_sends_nothing(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            session.advance_to(_at(DAY, "22:00"))
            assert _notices(session) == []
