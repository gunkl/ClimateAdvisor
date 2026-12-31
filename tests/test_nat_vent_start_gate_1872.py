"""Issue #1872: the whole-house fan must not start on a cold morning the occupant is heating.

Occupant view (2026-12-10 09:20): 44 °F outside, the occupant had switched the heat on by hand with a window open and
the house had just reached 69.6 °F. After a restart Climate Advisor turned the heat off and started the whole-house
fan. These tests drive the pure start veto and the REAL ``AutomationEngine`` window-open handler with that morning's
numbers (68/74 band, hysteresis 1, a low-confidence model), and check that a mild day that needs cooling still
starts the fan. Each would fail if its guard were deleted.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.climate_advisor.const import CONF_FAN_MODE, FAN_MODE_WHOLE_HOUSE
from custom_components.climate_advisor.nat_vent_cycling import nat_vent_band
from custom_components.climate_advisor.nat_vent_gate import (
    FLOOR_IMMINENT,
    NO_COOLING_DAY,
    RECENT_HEATING,
    NatVentStartVetoInputs,
    decide_nat_vent_start_veto,
    nat_vent_cooling_need,
)
from tests.test_door_pause_recorded_1132 import _DAY, _open
from tests.test_restore_resolved_band import _classification, _make_engine

# The morning of 2026-12-10, Zone 1: 68/74 band, hysteresis 1 -> cycle-off point 70, mid-band 71.
_INCIDENT = {
    "outdoor": 44.4,
    "indoor": 69.6,
    "comfort_heat": 70.0,  # the band's cycle-off point (the start floor)
    "comfort_cool": 74.0,
    "nat_vent_delta": 3.0,
    "forecast_peak_2h": 46.0,
    "heat_side_guards": True,
    "band": nat_vent_band(
        comfort_heat_raw=68.0, comfort_cool=74.0, sleep_heat=66.0, in_sleep_window=False, hysteresis=1
    ),
    "forecast_high_24h": 48.0,
    "forecast_24h_full": True,
    "heating_minutes_recent": 104.0,
    "occupant_heat_recent": True,
    "vent_rate_per_h": 0.103,
    "vent_rate_source": "k_vent_fan",
}


def _veto(**kw) -> object:
    return decide_nat_vent_start_veto(NatVentStartVetoInputs(**{**_INCIDENT, **kw}))


class TestPureVeto:
    def test_incident_morning_is_refused(self) -> None:
        veto = _veto()
        assert veto is not None and veto.reason == NO_COOLING_DAY
        assert veto.forecast_high_24h == 48.0 and veto.outdoor == 44.4 and veto.floor == 68.0

    def test_each_heat_side_guard_blocks_the_incident_alone(self) -> None:
        # Recent heating alone (no forecast: the forecast and physics guards abstain).
        alone_heat = _veto(forecast_high_24h=None, indoor=70.5)
        assert alone_heat is not None and alone_heat.reason == RECENT_HEATING
        # Fix B alone: indoor at or below the cycle-off point, no forecast, no heating.
        alone_floor = _veto(forecast_high_24h=None, heating_minutes_recent=0.0, occupant_heat_recent=False)
        assert alone_floor is not None and alone_floor.reason == FLOOR_IMMINENT and alone_floor.time_to_floor_hr == 0
        # Physics alone: above the cycle-off point, a full forecast with no cooling day (73 is not < 72), no heating:
        # the fan would take the house to the 68 hard exit in ln(20.4/18)/0.3 = 0.42 h.
        physics = _veto(
            indoor=70.4,
            outdoor=50.0,
            forecast_high_24h=73.0,
            heating_minutes_recent=0.0,
            occupant_heat_recent=False,
            vent_rate_per_h=0.3,
        )
        assert physics is not None and physics.reason == FLOOR_IMMINENT and 0 < physics.time_to_floor_hr < 1.0
        assert physics.vent_rate_source == "k_vent_fan" and physics.floor == 68.0

    def test_a_partial_forecast_may_permit_but_never_block(self) -> None:
        """Review B#7: a 12 h forecast misses tomorrow's afternoon, so it must not confidently refuse."""
        assert (
            _veto(indoor=70.5, forecast_24h_full=False, heating_minutes_recent=0.0, occupant_heat_recent=False) is None
        )
        hot_partial = NatVentStartVetoInputs(**{**_INCIDENT, "forecast_high_24h": 80.0, "forecast_24h_full": False})
        assert decide_nat_vent_start_veto(hot_partial) is None  # a cooling need even from partial data

    def test_low_confidence_model_no_longer_silences_the_guard(self) -> None:
        """#1872 root cause 2: the old guard only ran at medium/high confidence."""
        veto = _veto(forecast_high_24h=None, heating_minutes_recent=0.0, occupant_heat_recent=False)
        assert veto is not None and veto.reason == FLOOR_IMMINENT

    def test_forecast_cooling_need_lets_a_pre_cool_start(self) -> None:
        """A summer morning at the floor with a hot day coming: the fan must still start (replay: 49 pre-cools)."""
        inputs = NatVentStartVetoInputs(
            **{
                **_INCIDENT,
                "forecast_high_24h": 88.0,
                "outdoor": 60.0,
                "heating_minutes_recent": 0.0,
                "occupant_heat_recent": False,
            }
        )
        assert (
            nat_vent_cooling_need(
                indoor=inputs.indoor,
                band=inputs.band,
                comfort_cool=inputs.comfort_cool,
                forecast_high_24h=inputs.forecast_high_24h,
                day_high_max=None,
            )
            is True
        )
        assert decide_nat_vent_start_veto(inputs) is None

    def test_warm_house_lets_the_fan_start(self) -> None:
        assert _veto(indoor=72.5, forecast_high_24h=None) is None

    def test_heating_guard_needs_cold_outdoor_air(self) -> None:
        assert _veto(indoor=70.5, outdoor=69.0, forecast_high_24h=None, occupant_heat_recent=False) is None

    def test_guards_not_asked_keep_todays_behaviour(self) -> None:
        assert _veto(heat_side_guards=False) is None

    @pytest.mark.parametrize("minutes", [9.0, 0.0])
    def test_short_heating_without_occupant_does_not_block(self, minutes: float) -> None:
        assert (
            _veto(indoor=70.5, forecast_high_24h=None, heating_minutes_recent=minutes, occupant_heat_recent=False)
            is None
        )


def _incident_engine(*, hourly: list[dict] | None, indoor: float = 69.6, outdoor: float = 44.4, mode: str = "heat"):
    engine = _make_engine(indoor=indoor, mode=mode, **{CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
    engine._last_outdoor_temp = outdoor
    engine.inputs.hourly_forecast = hourly or []
    engine.inputs.thermal = {"confidence": "low", "k_passive": -0.05, "k_vent_fan": -0.103}
    engine._current_classification = _classification("cool")
    engine._sensor_check_callback = lambda: True
    engine._sensor_debounce_pending_callback = lambda: False
    return engine


def _hourly(temp: float, first_two_hours: float | None = None) -> list[dict]:
    """24 hourly points; the first two at ``first_two_hours`` (below the forecast-peak guard) when given."""
    return [
        {
            "temperature": first_two_hours if first_two_hours is not None and h <= 2 else temp,
            "datetime": (_DAY + timedelta(hours=h)).isoformat(),
        }
        for h in range(1, 25)
    ]


class TestEngineWindowOpen:
    def test_incident_numbers_do_not_start_the_fan(self) -> None:
        engine = _incident_engine(hourly=_hourly(48.0))
        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))
        _open(engine)
        assert engine._natural_vent_active is False
        assert engine._paused_by_door is True
        assert [d for n, d in events if n == "nat_vent_no_cooling_day_skip"]

    def test_incident_without_forecast_still_does_not_start_the_fan(self) -> None:
        """Fix B: 69.6 is below the 70 point a session would switch the fan off at."""
        engine = _incident_engine(hourly=None)
        _open(engine)
        assert engine._natural_vent_active is False and engine._paused_by_door is True

    def test_mild_day_pre_cool_still_starts(self) -> None:
        """69.5 indoor (below the cycle-off point), 60 outdoor, an 85 °F day coming: the pre-cool starts."""
        engine = _incident_engine(hourly=_hourly(85.0, first_two_hours=62.0), indoor=69.5, outdoor=60.0, mode="cool")
        _open(engine)
        assert engine._natural_vent_active is True

    def test_recent_heating_blocks_without_forecast(self) -> None:
        engine = _incident_engine(hourly=None, indoor=70.5, outdoor=55.0)
        engine.radiator.note_heating_state(True, _DAY - timedelta(minutes=50))
        engine.radiator.note_heating_state(False, _DAY - timedelta(minutes=20))
        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))
        _open(engine)
        assert engine._natural_vent_active is False
        payloads = [d for n, d in events if n == "nat_vent_recent_heat_skip"]
        assert payloads and payloads[0]["heating_minutes"] == 30


class TestHeatingRuns:
    def test_minutes_in_window_counts_overlap_and_open_run(self) -> None:
        engine = _incident_engine(hourly=None)
        engine.radiator.note_heating_state(True, _DAY - timedelta(hours=4))
        engine.radiator.note_heating_state(False, _DAY - timedelta(hours=2, minutes=30))  # 30 min inside the 3 h window
        engine.radiator.note_heating_state(True, _DAY - timedelta(minutes=10))  # still running
        assert engine.radiator.heating_minutes_in_window(_DAY) == pytest.approx(40.0)

    def test_runs_survive_a_restart_and_an_open_run_closes_at_last_seen(self) -> None:
        engine = _incident_engine(hourly=None)
        engine.radiator.note_heating_state(True, _DAY - timedelta(minutes=60))
        engine.heat_or_cool._last_hvac_heating_active = (_DAY - timedelta(minutes=20)).isoformat()
        state = engine.get_serializable_state()
        fresh = _incident_engine(hourly=None)
        fresh.restore_state(state)
        assert fresh.radiator.heating_minutes_in_window(_DAY) == pytest.approx(40.0)


class TestHeatingWindowAcrossDst:
    """Review A5: the 3 h window is real time. On the fall-back night a zoneinfo ``now - 3 h`` is 4 real hours."""

    @pytest.mark.parametrize("when_utc", ["2026-11-01T10:30:00+00:00", "2026-03-08T10:30:00+00:00"])
    def test_window_is_three_real_hours(self, when_utc: str) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/Los_Angeles")
        now = datetime.fromisoformat(when_utc).astimezone(tz)  # 02:30 local after the clock change
        engine = _incident_engine(hourly=None)
        engine.radiator.note_heating_state(True, now - timedelta(hours=5))  # heating the whole time, 5 real hours
        assert engine.radiator.heating_minutes_in_window(now) == pytest.approx(180.0)


def test_away_thresholds_use_the_setback_ceiling() -> None:
    """Review C N4: while away the cooling need compares against the away cool edge (79 F), not the home 74 F."""
    away = nat_vent_band(comfort_heat_raw=63.0, comfort_cool=79.0, sleep_heat=63.0, in_sleep_window=False, hysteresis=1)
    base = {
        **_INCIDENT,
        "band": away,
        "comfort_heat": away.off,
        "indoor": 70.5,
        "outdoor": 50.0,
        "forecast_high_24h": 76.0,
        "heating_minutes_recent": 0.0,
        "occupant_heat_recent": False,
    }
    # At home 76 >= 74 is a cooling need (no veto). Away 76 < 79 is not, and 76 < 77 with 50 < 58 is a no-cooling day.
    assert decide_nat_vent_start_veto(NatVentStartVetoInputs(**base)) is None
    veto = decide_nat_vent_start_veto(NatVentStartVetoInputs(**base, heat_guard_cool=79.0))
    assert veto is not None and veto.reason == NO_COOLING_DAY and veto.threshold == 79.0
