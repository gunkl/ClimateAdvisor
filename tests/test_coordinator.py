"""Tests for coordinator helper methods (Issue #18 / Phase 1).

Tests for:
- _compute_next_action logic: HOT day morning/evening window opportunities
  and default closed-windows fallback.
- Briefing notification split: push gets TLDR, email gets full (Issue #34).
"""

from __future__ import annotations

import asyncio
import datetime
import importlib
import sys
import types
from datetime import time
from unittest.mock import AsyncMock, MagicMock, patch

# ── HA module stubs (must happen before importing climate_advisor) ──
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor.automation import ComfortBand
from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import (
    CONF_BRIEFING_NOTIFICATIONS_ENABLED,
    CONF_FAN_MODE,
    DAY_TYPE_COLD,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    DAY_TYPE_WARM,
    ECONOMIZER_EVENING_START_HOUR,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    OCCUPANCY_AWAY,
    OCCUPANCY_GUEST,
    OCCUPANCY_HOME,
    OCCUPANCY_VACATION,
    WARM_WINDOW_CLOSE_HOUR,
)
from custom_components.climate_advisor.weather_live import WeatherLive

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bind_refresh_hourly_forecast(coord):
    """Bind the REAL refresh of the hourly forecast onto a bare-MagicMock coordinator stub.

    Issue #1015/#1016: the three hourly-forecast refresh sites now go through
    ``weather.async_refresh_hourly()``; on a MagicMock() coordinator that attribute is not
    awaitable, so the real helper (which calls the stubbed ``_fetch_hourly``)
    is bound instead of weakening any assertion.
    """
    coord.weather.async_refresh_hourly = types.MethodType(WeatherLive.async_refresh_hourly, coord.weather)


def _make_classification(**overrides):
    """Build a DayClassification bypassing __post_init__."""
    c = object.__new__(DayClassification)
    defaults = {
        "day_type": DAY_TYPE_HOT,
        "trend_direction": "stable",
        "trend_magnitude": 0,
        "today_high": 95,
        "today_low": 72,
        "tomorrow_high": 93,
        "tomorrow_low": 70,
        "hvac_mode": "cool",
        "pre_condition": False,
        "pre_condition_target": None,
        "windows_recommended": False,
        "window_open_time": None,
        "window_close_time": None,
        "setback_modifier": 0.0,
        "window_opportunity_morning": False,
        "window_opportunity_evening": False,
        # Issue #876: production's classifier.py always sets these hour fields
        # alongside the boolean flags above (see _compute_recommendations()) — the
        # Next Automation card now reads them directly (via resolve_with_fallback())
        # instead of independently hardcoding ECONOMIZER_MORNING_END_HOUR/
        # ECONOMIZER_EVENING_START_HOUR a second time, so this fixture must supply
        # matching defaults rather than leaving them unset.
        "window_opportunity_morning_start": time(6, 0),
        "window_opportunity_morning_end": time(9, 0),
        "window_opportunity_evening_start": time(17, 0),
        "window_opportunity_evening_end": time(0, 0),
    }
    defaults.update(overrides)
    c.__dict__.update(defaults)
    return c


def _get_coordinator_class():
    """Return the current ClimateAdvisorCoordinator class.

    Always import fresh via importlib (rather than holding a module-level
    reference) — test_occupancy.py deletes and re-imports the coordinator
    module, and a stale reference would have __globals__ pointing at the old
    module, silently missing patches applied to the new one.
    """
    mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    return mod.ClimateAdvisorCoordinator


def _make_ae_stub(**overrides):
    """Automation-engine-like stub with every live-state flag explicitly False.

    Unset MagicMock attributes are truthy by default — leaving any of these
    unset would make _compute_next_action's guard branches fire unconditionally.
    """
    ae = MagicMock()
    ae._natural_vent_active = False
    ae._economizer_active = False
    ae.economizer_session_active = False  # Issue #1705: the one read accessor
    ae._manual_override_active = False
    ae._grace_active = False
    ae.is_paused_by_door = False
    # Issue #495: _compute_next_action() added an _override_confirm_pending branch (with a
    # _fan_override_active read inside it) — both must default False here for the same
    # reason as the flags above.
    ae._override_confirm_pending = False
    ae._fan_override_active = False
    for key, value in overrides.items():
        setattr(ae, key, value)
    if "_economizer_active" in overrides and "economizer_session_active" not in overrides:
        ae.economizer_session_active = bool(overrides["_economizer_active"])  # Issue #1705: the one read accessor
    return ae


def _compute_next_action(
    c: DayClassification | None,
    config: dict,
    now_time: time,
    indoor_temp: float | None = None,
    outdoor_temp: float | None = None,
    windows_physically_open: bool = False,
    ae=None,
    occupancy_mode: str = OCCUPANCY_HOME,
) -> str:
    """Call the real ClimateAdvisorCoordinator._compute_next_action (Issue #428).

    Previously this test file hand-copied the function's logic — a replica that
    could silently diverge from production and is exactly how the missing
    outdoor-temp check went uncaught through 20+ existing tests. This now
    exercises the real method against a minimal coordinator stub instead.
    """
    ClimateAdvisorCoordinator = _get_coordinator_class()
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.config = config
    coord._occupancy_mode = occupancy_mode
    fixed_dt = datetime.datetime(2026, 6, 1, now_time.hour, now_time.minute, now_time.second)
    with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=fixed_dt):
        return ClimateAdvisorCoordinator._compute_next_action(
            coord,
            c,
            indoor_temp=indoor_temp,
            outdoor_temp=outdoor_temp,
            windows_physically_open=windows_physically_open,
            ae=ae,
        )


# ---------------------------------------------------------------------------
# Tests: _compute_next_action
# ---------------------------------------------------------------------------


class TestComputeNextAction:
    """Tests for _compute_next_action logic in coordinator.py."""

    def test_next_action_no_classification_returns_waiting(self):
        """When classification is None → 'Waiting for forecast data...'."""
        result = _compute_next_action(None, {}, time(8, 0))
        assert result == "Waiting for forecast data..."

    def test_next_action_vacation_occupancy_short_circuits(self):
        """VACATION occupancy → rotating flavor message, bypassing all thermal/window logic (Issue #527).

        Asserts pool membership (not a literal "vacation" substring) since the pool
        deliberately mixes deadpan/playful lines that don't all repeat the mode name —
        the invariant under test is that occupancy mode short-circuits to the curated
        pool and never leaks the 78/80 temps into the message.
        """
        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        c = _make_classification(day_type=DAY_TYPE_MILD)
        result = _compute_next_action(
            c, {}, time(8, 0), indoor_temp=78.0, outdoor_temp=80.0, occupancy_mode=OCCUPANCY_VACATION
        )
        assert result.msg in mod._VACATION_ACTION_MESSAGES  # Issue #1341: catalog messages (result is their English)
        assert "78" not in result
        assert "80" not in result

    def test_next_action_away_occupancy_short_circuits(self):
        """AWAY occupancy → rotating flavor message, bypassing all thermal/window logic (Issue #527)."""
        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        c = _make_classification(day_type=DAY_TYPE_MILD)
        result = _compute_next_action(
            c, {}, time(8, 0), indoor_temp=78.0, outdoor_temp=80.0, occupancy_mode=OCCUPANCY_AWAY
        )
        assert result.msg in mod._AWAY_ACTION_MESSAGES  # Issue #1341: catalog messages (result is their English)
        assert "78" not in result
        assert "80" not in result

    def test_next_action_away_vacation_rotate_daily_stable_within_day(self):
        """Date-seeded rotation: same line across repeated calls same day, pool membership guaranteed."""
        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        c = _make_classification(day_type=DAY_TYPE_MILD)
        first = _compute_next_action(c, {}, time(8, 0), occupancy_mode=OCCUPANCY_AWAY)
        second = _compute_next_action(c, {}, time(20, 0), occupancy_mode=OCCUPANCY_AWAY)
        assert first == second
        assert first.msg in mod._AWAY_ACTION_MESSAGES  # Issue #1341: catalog messages (first is their English)

    def test_next_action_hot_morning_shows_threshold(self):
        """HOT day, morning opportunity, before 9 AM → threshold and cutoff time shown."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=True,
            window_opportunity_evening=False,
        )
        config = {"comfort_cool": 75}
        # Mock time: 7:30 AM — before ECONOMIZER_MORNING_END_HOUR (9:00 AM)
        result = _compute_next_action(c, config, time(7, 30))
        assert "78" in result  # threshold = 75 + 3
        assert "9:00 AM" in result  # ECONOMIZER_MORNING_END_HOUR formatted

    def test_next_action_hot_morning_at_exactly_morning_end_does_not_trigger(self):
        """HOT day, morning opportunity, at exactly 9:00 AM → morning branch not taken."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=True,
            window_opportunity_evening=False,
        )
        config = {"comfort_cool": 75}
        # now_time == time(9, 0) — NOT less than morning end, so morning branch skipped
        result = _compute_next_action(c, config, time(9, 0))
        assert "9:00 AM" not in result

    def test_next_action_hot_evening_shows_threshold(self):
        """HOT day, evening opportunity, at or after 5 PM → mechanism wording shown
        without cutoff. Issue #878-followup (Defect C): this branch used to reuse the
        CLOSE-side comfort_cool+delta constant (78 = 75+3) even though it was never
        the value actually gating reopening — now renders "cools back below indoor"
        instead of a numeric claim."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=False,
            window_opportunity_evening=True,
        )
        config = {"comfort_cool": 75}
        # Mock time: 5:00 PM — exactly ECONOMIZER_EVENING_START_HOUR (17:00)
        result = _compute_next_action(c, config, time(17, 0))
        assert "78" not in result
        assert "cools back below indoor" in result
        assert "9:00 AM" not in result  # no morning cutoff text

    def test_next_action_hot_evening_later_in_evening(self):
        """HOT day, evening opportunity, well into the evening → mechanism wording
        still shown (Issue #878-followup, Defect C)."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=False,
            window_opportunity_evening=True,
        )
        config = {"comfort_cool": 75}
        result = _compute_next_action(c, config, time(20, 0))
        assert "78" not in result
        assert "cools back below indoor" in result

    def test_next_action_hot_evening_before_start_hour_does_not_trigger(self):
        """HOT day, evening opportunity, before 5 PM → evening branch not taken."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=False,
            window_opportunity_evening=True,
        )
        config = {"comfort_cool": 75}
        # 3:00 PM — before ECONOMIZER_EVENING_START_HOUR (17:00)
        result = _compute_next_action(c, config, time(15, 0))
        assert "Keep windows and blinds closed" in result

    def test_next_action_hot_no_opportunity(self):
        """HOT day, both opportunity flags False → default closed-windows message."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=False,
            window_opportunity_evening=False,
        )
        result = _compute_next_action(c, {}, time(13, 0))
        assert "Keep windows and blinds closed" in result

    def test_next_action_hot_uses_custom_comfort_cool(self):
        """HOT day morning opportunity respects a non-default comfort_cool setting."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=True,
        )
        config = {"comfort_cool": 72}
        # threshold = 72 + 3 = 75
        result = _compute_next_action(c, config, time(8, 0))
        assert "75" in result

    def test_next_action_cold_day_doors_open(self):
        """COLD day, doors physically open → close-doors message."""
        c = _make_classification(day_type=DAY_TYPE_COLD)
        result = _compute_next_action(c, {}, time(12, 0), windows_physically_open=True)
        assert "Close doors" in result

    def test_next_action_cold_day_doors_already_closed(self):
        """COLD day, doors already physically closed → confirms nothing to change, no redundant ask."""
        c = _make_classification(day_type=DAY_TYPE_COLD)
        result = _compute_next_action(c, {}, time(12, 0), windows_physically_open=False)
        assert "Keep doors closed" in result

    def test_next_action_mild_day(self):
        """Mild day (not hot/cold) → no action needed message."""
        c = _make_classification(day_type="mild")
        result = _compute_next_action(c, {}, time(12, 0))
        assert "Comfortable" in result

    # Issue #1094: with Prefer savings the thermostat is armed 2 F wider on BOTH sides and is idle on
    # purpose inside it, so the card must not ask the occupant to act for a drift the system accepts.
    _SAVINGS_BAND = {"comfort_heat": 70, "comfort_cool": 75}

    def test_next_action_savings_hot_side_inside_widened_ceiling_is_comfortable(self):
        """Prefer savings on, indoor 76 (past 75, inside 77): no cooling suggestion."""
        c = _make_classification(day_type=DAY_TYPE_MILD)
        result = _compute_next_action(
            c, {**self._SAVINGS_BAND, "aggressive_savings": True}, time(12, 0), indoor_temp=76.0, outdoor_temp=60.0
        )
        assert "Comfortable" in result

    def test_next_action_savings_hot_side_past_widened_ceiling_suggests_cooling(self):
        """Prefer savings on, indoor 78 (past 77): the cooling suggestion still fires."""
        c = _make_classification(day_type=DAY_TYPE_MILD)
        result = _compute_next_action(
            c, {**self._SAVINGS_BAND, "aggressive_savings": True}, time(12, 0), indoor_temp=78.0, outdoor_temp=60.0
        )
        assert "Open windows" in result

    def test_next_action_no_savings_hot_side_past_plain_ceiling_suggests_cooling(self):
        """Prefer savings off, indoor 76 (past 75): unchanged behaviour, cooling suggested."""
        c = _make_classification(day_type=DAY_TYPE_MILD)
        result = _compute_next_action(c, self._SAVINGS_BAND, time(12, 0), indoor_temp=76.0, outdoor_temp=60.0)
        assert "Open windows" in result

    def test_next_action_savings_cold_side_inside_widened_floor_is_comfortable(self):
        """Prefer savings on, indoor 69 (under 70, inside 68): no heating suggestion (mirror side)."""
        c = _make_classification(day_type=DAY_TYPE_MILD)
        result = _compute_next_action(
            c, {**self._SAVINGS_BAND, "aggressive_savings": True}, time(12, 0), indoor_temp=69.0, outdoor_temp=60.0
        )
        assert "Comfortable" in result

    def test_next_action_savings_cold_side_past_widened_floor_suggests_heat_holding(self):
        """Prefer savings on, indoor 67 (under 68): the heating-side suggestion still fires."""
        c = _make_classification(day_type=DAY_TYPE_MILD)
        result = _compute_next_action(
            c, {**self._SAVINGS_BAND, "aggressive_savings": True}, time(12, 0), indoor_temp=67.0, outdoor_temp=60.0
        )
        assert "hold heat" in result

    def test_next_action_prefers_ode_cutoff_over_static_close_time(self):
        """Issue #817: when window_advice.plan has an ODE-adjusted cutoff earlier than
        the static classifier window_close_time, the card must show the earlier ODE
        time — the exact "Today's Strategy said close earlier, but Next User Action
        still said the old static hour" gap the plan closes. Also confirms the
        harmonized no-leading-zero format ("9:15 AM", not "09:15 AM")."""
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(6, 0),
            window_close_time=time(WARM_WINDOW_CLOSE_HOUR, 0),
        )
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.config = {}
        coord._occupancy_mode = OCCUPANCY_HOME
        coord.window_advice._plan = {"nat_vent_cutoff": datetime.datetime(2026, 6, 1, 9, 15)}
        fixed_dt = datetime.datetime(2026, 6, 1, 7, 0, 0)
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=fixed_dt):
            result = ClimateAdvisorCoordinator._compute_next_action(coord, c)
        assert "Close windows by 9:15 AM" in result

    def test_next_action_falls_back_to_static_close_time_without_plan(self):
        """No window_advice.plan cached (e.g. before the first cycle) → falls back to
        the static classifier window_close_time, not an exception."""
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(6, 0),
            window_close_time=time(WARM_WINDOW_CLOSE_HOUR, 0),
        )
        result = _compute_next_action(c, {}, time(7, 0))
        assert f"Close windows by {time(WARM_WINDOW_CLOSE_HOUR, 0).strftime('%I:%M %p').lstrip('0')}" in result

    def test_next_action_warm_day_after_close_before_evening(self):
        """WARM day after 10 AM close, before 5 PM — mid-day gap, no window guidance."""
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(6, 0),
            window_close_time=time(WARM_WINDOW_CLOSE_HOUR, 0),
        )
        result = _compute_next_action(c, {}, time(13, 0))
        assert "Comfortable" in result

    def test_next_action_warm_day_after_close_at_evening_start(self):
        """WARM day after 10 AM close, at exactly 5 PM — evening ventilation suggested."""
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(6, 0),
            window_close_time=time(WARM_WINDOW_CLOSE_HOUR, 0),
        )
        result = _compute_next_action(c, {}, time(ECONOMIZER_EVENING_START_HOUR, 0))
        assert "Open windows" in result

    def test_next_action_warm_day_after_close_in_evening(self):
        """WARM day, well into the evening — evening ventilation suggested."""
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(6, 0),
            window_close_time=time(WARM_WINDOW_CLOSE_HOUR, 0),
        )
        result = _compute_next_action(c, {}, time(20, 0))
        assert "Open windows" in result

    def test_next_action_indoor_above_comfort_outdoor_cooler_shows_guidance(self):
        """Indoor above comfort_cool, outdoor cooler → correct window/fan guidance with live outdoor shown."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=78.0, outdoor_temp=70.0)
        assert "78" in result
        assert "70" in result
        assert "open windows" in result.lower()
        assert "Comfortable" not in result

    def test_next_action_indoor_above_comfort_outdoor_hotter_suppresses_bug(self):
        """Regression test for Issue #428 — indoor 75/outdoor 80 must NOT suggest opening windows."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=75.5, outdoor_temp=80.0)
        assert "won't help" in result
        assert "open windows" not in result.lower()
        assert "turn on the fan" not in result.lower()

    def test_next_action_indoor_above_comfort_outdoor_hotter_logs_info(self, caplog):
        """The direction guard suppressing the naive suggestion logs at INFO (Issue #428;
        Issue #874 downgraded this and the other 3 _decide() next-action advisories from
        WARNING to INFO — these are routine advisory text, not anomalies)."""
        import logging

        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        with caplog.at_level(logging.INFO, logger="custom_components.climate_advisor.coordinator"):
            _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=75.5, outdoor_temp=80.0)
        assert any(r.levelno == logging.INFO and "Next-action" in r.message for r in caplog.records)
        assert not any(r.levelno == logging.WARNING for r in caplog.records)

    def test_next_action_indoor_above_comfort_outdoor_unavailable(self):
        """Outdoor reading unavailable → conservative message, never a guessed suggestion."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=78.0, outdoor_temp=None)
        assert "no outdoor reading" in result.lower()
        assert "open windows" not in result.lower()

    def test_next_action_indoor_above_comfort_fan_disabled_no_fan_mention(self):
        """Fan config disabled → advice never suggests an action the config doesn't support."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75, CONF_FAN_MODE: FAN_MODE_DISABLED},
            time(14, 0),
            indoor_temp=78.0,
            outdoor_temp=70.0,
        )
        assert "fan" not in result.lower()
        assert "open windows" in result.lower()

    def test_next_action_indoor_above_comfort_fan_enabled_mentions_fan(self):
        """Fan config enabled → advice may mention the fan as an alternative."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75, CONF_FAN_MODE: FAN_MODE_HVAC},
            time(14, 0),
            indoor_temp=78.0,
            outdoor_temp=70.0,
        )
        assert "fan" in result.lower()

    def test_next_action_cooling_needed_free_cooling_already_active(self):
        """Nat-vent/economizer already active → nothing for the occupant to do (Issue #527 regression)."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        ae = _make_ae_stub(_natural_vent_active=True)
        # The card reads the engine's resolved band (Issue #1136/#1094); the stub arms 68-75.
        ae._resolved_comfort_band = MagicMock(
            return_value=ComfortBand(floor=68.0, ceiling=75.0, active="ceiling", reason="test")
        )
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=78.0, outdoor_temp=70.0, ae=ae)
        assert result == "-"

    def test_next_action_cooling_needed_windows_open_direction_favorable(self):
        """Cooling needed, windows already open, outdoor favorable → confirm, don't repeat the ask."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75},
            time(14, 0),
            indoor_temp=78.0,
            outdoor_temp=70.0,
            windows_physically_open=True,
        )
        assert "windows open" in result.lower()
        assert "helping" in result.lower()

    def test_next_action_cooling_needed_windows_open_direction_unfavorable(self):
        """Cooling needed, windows already open, outdoor NOT favorable → suggest closing them."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75},
            time(14, 0),
            indoor_temp=75.5,
            outdoor_temp=80.0,
            windows_physically_open=True,
        )
        assert "close windows" in result.lower()

    def test_next_action_heating_needed_outdoor_warmer_suggests_windows(self):
        """Heating needed (indoor below comfort_heat), outdoor warmer → new heating-direction mirror."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75, "comfort_heat": 70},
            time(14, 0),
            indoor_temp=65.0,
            outdoor_temp=72.0,
        )
        assert "warmer" in result.lower()
        assert "open windows" in result.lower()

    def test_next_action_heating_needed_outdoor_not_warmer_keep_closed(self):
        """Heating needed, outdoor not warmer than indoor → keep closed, hold heat."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75, "comfort_heat": 70},
            time(14, 0),
            indoor_temp=65.0,
            outdoor_temp=60.0,
        )
        assert "keep windows and doors closed" in result.lower()

    def test_next_action_heating_needed_windows_already_open(self):
        """Heating needed, windows already open → suggest closing them to help the heater."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75, "comfort_heat": 70},
            time(14, 0),
            indoor_temp=65.0,
            outdoor_temp=72.0,
            windows_physically_open=True,
        )
        assert "close windows" in result.lower()

    def test_next_action_manual_override_active_does_not_preempt_schedule(self):
        """Manual override active → still shows real comfort guidance (Issue #527).

        Prior behavior (pre-#527) short-circuited to "Manual override active — automation
        is standing by," duplicating what the Status card already says and hiding the
        actual comfort guidance. Next User Action must never narrate automation mechanism
        state — see the card-ontology table in CLAUDE.md.
        """
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(9, 0),
        )
        ae = _make_ae_stub(_manual_override_active=True)
        result = _compute_next_action(c, {}, time(7, 0), ae=ae)
        assert "9:00 AM" in result
        assert "manual override" not in result.lower()

    def test_next_action_grace_active_does_not_preempt_schedule(self):
        """Grace period active → still shows real comfort guidance, not mechanism state (Issue #527)."""
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(9, 0),
        )
        ae = _make_ae_stub(_grace_active=True)
        result = _compute_next_action(c, {}, time(7, 0), ae=ae)
        assert "9:00 AM" in result
        assert "grace period" not in result.lower()

    def test_next_action_paused_by_door_does_not_preempt_schedule(self):
        """Paused by an open door → still shows real comfort guidance, not mechanism state (Issue #527).

        The Status card is the only place "paused" belongs (_compute_automation_status()).
        """
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(9, 0),
        )
        ae = _make_ae_stub(is_paused_by_door=True)
        result = _compute_next_action(c, {}, time(7, 0), ae=ae)
        assert "9:00 AM" in result
        assert "paused" not in result.lower()

    def test_next_action_hot_no_opportunity_free_cooling_active(self):
        """HOT day, no scheduled opportunity, nat-vent/economizer already active — nothing to do (Issue #527)."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=False,
            window_opportunity_evening=False,
        )
        ae = _make_ae_stub(_economizer_active=True)
        result = _compute_next_action(c, {}, time(13, 0), ae=ae)
        assert result == "-"

    def test_next_action_guest_occupancy_behaves_like_home(self):
        """GUEST occupancy mode is not short-circuited — full comfort logic applies same as HOME."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(
            c,
            {"comfort_cool": 75},
            time(14, 0),
            indoor_temp=78.0,
            outdoor_temp=70.0,
            occupancy_mode=OCCUPANCY_GUEST,
        )
        assert "open windows" in result.lower()

    def test_next_action_indoor_above_comfort_shows_guidance(self):
        """Indoor temp above comfort_cool, outdoor cooler → actionable guidance, not 'no action'."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=78.0, outdoor_temp=70.0)
        assert "78" in result
        assert "Comfortable" not in result

    def test_next_action_indoor_at_comfort_boundary_no_guidance(self):
        """Indoor temp exactly at comfort_cool boundary (not above) → no alert."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=75.0)
        assert "Comfortable" in result

    def test_next_action_indoor_none_falls_back_to_no_action(self):
        """When indoor_temp is None — no comfort alert, falls back to default."""
        c = _make_classification(day_type=DAY_TYPE_MILD, windows_recommended=False)
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=None)
        assert "Comfortable" in result

    def test_next_action_warm_day_midday_indoor_above_comfort(self):
        """WARM day mid-day with indoor above comfort, outdoor cooler — comfort guidance wins over 'no action'."""
        c = _make_classification(
            day_type=DAY_TYPE_WARM,
            windows_recommended=True,
            window_open_time=time(6, 0),
            window_close_time=time(WARM_WINDOW_CLOSE_HOUR, 0),
        )
        result = _compute_next_action(c, {"comfort_cool": 75}, time(13, 0), indoor_temp=79.0, outdoor_temp=72.0)
        assert "79" in result
        assert "Comfortable" not in result

    def test_next_action_hot_day_indoor_above_comfort_still_shows_ac_message(self):
        """HOT day: HOT branch always returns before indoor check — AC message wins."""
        c = _make_classification(
            day_type=DAY_TYPE_HOT,
            window_opportunity_morning=False,
            window_opportunity_evening=False,
        )
        result = _compute_next_action(c, {"comfort_cool": 75}, time(14, 0), indoor_temp=80.0)
        assert "Keep windows and blinds closed" in result


# ---------------------------------------------------------------------------
# Tests: Briefing notification split (Issue #34)
# ---------------------------------------------------------------------------

FULL_BRIEFING = "Full briefing with lots of detail " * 20  # > 250 chars
SHORT_BRIEFING = "TLDR summary table"


def _side_effect_generate_briefing(**kwargs):
    """Return different text based on verbosity kwarg."""
    if kwargs.get("verbosity") == "tldr_only":
        return SHORT_BRIEFING
    return FULL_BRIEFING


class TestBriefingNotificationSplit:
    """Tests for push (TLDR) vs email (full) briefing dispatch (Issue #34)."""

    def _make_coordinator_stub(self, config_overrides=None):
        """Build a minimal coordinator-like object for testing _async_send_briefing."""
        import types

        from custom_components.climate_advisor.coordinator import (
            ClimateAdvisorCoordinator,
        )

        coord = MagicMock()
        coord.hass = MagicMock()
        coord.hass.services = MagicMock()
        coord.hass.services.async_call = AsyncMock()

        config = {
            "notify_service": "notify.mobile_app_phone",
            "comfort_heat": 70,
            "comfort_cool": 75,
            "setback_heat": 60,
            "setback_cool": 80,
            "wake_time": "06:30",
            "sleep_time": "22:30",
            "push_briefing": True,
            "email_briefing": True,
        }
        if config_overrides:
            config.update(config_overrides)
        coord.config = config

        coord._briefing_sent_today = False
        coord._last_briefing = ""
        coord._last_briefing_short = ""
        coord._briefing_day_type = None
        coord._automation_enabled = True
        coord._today_record = None

        # Mock automation engine
        coord.automation_engine = MagicMock()
        coord.automation_engine._grace_active = False
        coord.automation_engine._last_resume_source = None
        coord.automation_engine._manual_override_active = False
        coord.automation_engine.is_paused_by_door = False
        coord.automation_engine.apply_classification = AsyncMock()

        # Issue #948: _build_briefing_text() now calls get_hvac_runtime_today()
        # directly (real coordinator method, computed live from hvac_action
        # transitions) — `coord` here is a bare MagicMock, not a real coordinator
        # instance, so it needs an explicit numeric stub rather than falling
        # through to a MagicMock child attribute.
        coord.get_hvac_runtime_today = MagicMock(return_value=0.0)

        # Mock learning engine
        coord.learning = MagicMock()
        coord.learning.generate_suggestions.return_value = []
        coord.learning.get_last_suggestion_keys.return_value = []
        coord.learning.get_thermal_model.return_value = {}
        coord.learning.start_day = MagicMock()

        # Mock state saving
        coord._async_save_state = AsyncMock()

        # Mock _current_classification
        coord._current_classification = None

        # Mock forecast methods
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)

        # Stubs for Phase 2 ceiling guard (not under test here)
        coord._get_indoor_temp = MagicMock(return_value=None)
        coord._occupancy_mode = "home"
        coord.window_advice.apply_outdoor_gate = MagicMock()
        coord._last_predicted_indoor = []
        # Issue #1230 R6b: the primary engine's prediction and rates feed the decisions. With v3 as the primary (what
        # this bare mock models) the curve is v3's and the model is the learning engine's, unchanged.
        coord._refresh_control_prediction = AsyncMock()
        coord.control_predicted_indoor = MagicMock(side_effect=lambda: coord._last_predicted_indoor)
        coord.control_thermal_model = MagicMock(side_effect=lambda base: base)

        # async_add_executor_job is now awaited by _async_send_briefing for ODE offload.
        # Execute the partial synchronously so patched _build_predicted_indoor_future is used.
        coord.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
        # Issue #812: _async_send_briefing/_async_update_data now route ODE offload
        # through self._executor_job() (zone-tags the executor call — see
        # coordinator.py/log_capture.py) instead of self.hass.async_add_executor_job()
        # directly. `coord` here is a bare MagicMock, not a real coordinator instance,
        # so `coord._executor_job` needs its own explicit stub with the same
        # synchronous-passthrough behavior as the hass-level stub above.
        coord._executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))

        # Bind the real methods to our mock
        coord._async_send_briefing = types.MethodType(ClimateAdvisorCoordinator._async_send_briefing, coord)
        coord._build_briefing_text = types.MethodType(ClimateAdvisorCoordinator._build_briefing_text, coord)

        return coord

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_briefing_refetch_mirrors_hourly_forecast_to_engine(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Issue #1016: the briefing's non-reuse branch refreshes the engine's hourly
        forecast copy too (it used to assign only the coordinator's)."""
        mock_classify.return_value = _make_classification()
        coord = self._make_coordinator_stub()
        known = [{"datetime": "2026-06-01T10:00:00+00:00", "temperature": 70.0}]
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=known)
        _bind_refresh_hourly_forecast(coord)
        coord.weather.hourly = []

        asyncio.run(coord._async_send_briefing(MagicMock()))

        coord.weather._fetch_hourly.assert_awaited_once()
        # Issue #1443: the coordinator's list is the only one (the engine reads it through its inputs provider).
        assert coord.weather.hourly is known

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_push_gets_tldr_email_gets_full(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Push notification receives short TLDR; email receives full briefing."""
        mock_classify.return_value = _make_classification()

        coord = self._make_coordinator_stub()
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)
        asyncio.run(coord._async_send_briefing(MagicMock()))

        calls = coord.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 2

        # Push (first call) should get short TLDR
        push_msg = notify_calls[0][0][2]["message"]
        assert push_msg == SHORT_BRIEFING

        # Email (second call) should get full briefing
        email_msg = notify_calls[1][0][2]["message"]
        assert email_msg == FULL_BRIEFING

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_shut_down_coordinator_sends_no_briefing(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Issue #1102: a coordinator replaced by a reload sends no briefing push or email.

        Same setup as test_push_gets_tldr_email_gets_full (which sends two notify calls);
        the only difference is the shut-down latch.
        """
        mock_classify.return_value = _make_classification()

        coord = self._make_coordinator_stub()
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)
        coord._shut_down = True
        asyncio.run(coord._async_send_briefing(MagicMock()))

        calls = coord.hass.services.async_call.call_args_list
        assert [c for c in calls if c[0][0] == "notify"] == []
        mock_gen.assert_not_called()

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_email_disabled_only_push(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """When email is disabled, only push notification is sent."""
        mock_classify.return_value = _make_classification()

        coord = self._make_coordinator_stub({"email_briefing": False})
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)
        asyncio.run(coord._async_send_briefing(MagicMock()))

        calls = coord.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 1
        assert notify_calls[0][0][2]["message"] == SHORT_BRIEFING

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_last_briefing_stores_full_version(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """_last_briefing should contain the full briefing, not the TLDR."""
        mock_classify.return_value = _make_classification()

        coord = self._make_coordinator_stub()
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)
        asyncio.run(coord._async_send_briefing(MagicMock()))

        assert coord._last_briefing == FULL_BRIEFING

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_dry_run_skips_notifications(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """In observe-only mode, no notifications are sent."""
        mock_classify.return_value = _make_classification()

        coord = self._make_coordinator_stub()
        coord._automation_enabled = False
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)
        asyncio.run(coord._async_send_briefing(MagicMock()))

        coord.hass.services.async_call.assert_not_called()
        assert coord._last_briefing == FULL_BRIEFING

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_last_briefing_short_populated_and_shorter(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """_last_briefing_short is populated after _async_send_briefing and shorter than _last_briefing."""
        mock_classify.return_value = _make_classification()

        coord = self._make_coordinator_stub()
        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)
        asyncio.run(coord._async_send_briefing(MagicMock()))

        assert coord._last_briefing_short  # non-empty string
        assert len(coord._last_briefing_short) < len(coord._last_briefing)


class TestBriefingSameCycleReuse:
    """Issue #817 Part 2: _async_send_briefing() reuses a fresh same-cycle classification
    instead of independently re-fetching forecast + re-running classify_day() — the source
    of two back-to-back weather.get_forecasts calls returning different today_high within
    under a second."""

    def _make_stub(self, *, fetched_at, config_overrides=None):
        coord = TestBriefingNotificationSplit()._make_coordinator_stub(config_overrides)
        coord._current_classification = _make_classification()
        coord._classification_fetched_at = fetched_at
        coord.update_interval = datetime.timedelta(minutes=30)
        return coord

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_fresh_classification_skips_forecast_refetch(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Within the update-interval window, no new forecast/classify_day call happens."""
        now = datetime.datetime.now()
        coord = self._make_stub(fetched_at=now - datetime.timedelta(minutes=5))
        coord._last_outdoor_temp = 65.0

        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=now):
            asyncio.run(coord._async_send_briefing(now))

        coord.weather.async_snapshot.assert_not_called()
        mock_classify.assert_not_called()
        # Briefing still generated and sent from the reused classification.
        assert coord._last_briefing == FULL_BRIEFING
        calls = coord.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 2

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_stale_classification_still_refetches(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Beyond the update-interval window, the original real-fetch behavior is preserved."""
        mock_classify.return_value = _make_classification()
        now = datetime.datetime.now()
        coord = self._make_stub(fetched_at=now - datetime.timedelta(minutes=45))

        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=now):
            asyncio.run(coord._async_send_briefing(now))

        coord.weather.async_snapshot.assert_called_once()
        mock_classify.assert_called_once()

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_no_prior_classification_refetches(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Cold start (no classification yet) always does a real fetch, never reuses."""
        mock_classify.return_value = _make_classification()
        coord = TestBriefingNotificationSplit()._make_coordinator_stub()
        coord.update_interval = datetime.timedelta(minutes=30)
        assert coord._current_classification is None

        asyncio.run(coord._async_send_briefing(MagicMock()))

        coord.weather.async_snapshot.assert_called_once()
        mock_classify.assert_called_once()


class TestBriefingNotificationGating:
    """Issue #817 Part 3/4: per-zone notification mute + Regenerate's notify=False."""

    def _make_stub(self, *, config_overrides=None):
        coord = TestBriefingNotificationSplit()._make_coordinator_stub(config_overrides)
        return coord

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_scheduled_trigger_respects_mute(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """The scheduled (respect_notification_mute=True) trigger sends nothing when muted."""
        mock_classify.return_value = _make_classification()
        coord = self._make_stub(config_overrides={CONF_BRIEFING_NOTIFICATIONS_ENABLED: False})

        asyncio.run(coord._async_send_briefing(MagicMock(), respect_notification_mute=True))

        coord.hass.services.async_call.assert_not_called()
        # Text is still generated/cached even though notifications were skipped.
        assert coord._last_briefing == FULL_BRIEFING
        assert coord._briefing_sent_today is True

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_manual_send_ignores_mute(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """A manual call (respect_notification_mute default False) always sends, even muted."""
        mock_classify.return_value = _make_classification()
        coord = self._make_stub(config_overrides={CONF_BRIEFING_NOTIFICATIONS_ENABLED: False})

        asyncio.run(coord._async_send_briefing(MagicMock()))

        calls = coord.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 2

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_scheduled_trigger_sends_when_not_muted(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """The notifying zone's scheduled trigger still sends normally."""
        mock_classify.return_value = _make_classification()
        coord = self._make_stub(config_overrides={CONF_BRIEFING_NOTIFICATIONS_ENABLED: True})

        asyncio.run(coord._async_send_briefing(MagicMock(), respect_notification_mute=True))

        calls = coord.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 2

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_send_notifications_false_generates_text_no_notify(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Regenerate (send_notifications=False) refreshes text but sends nothing."""
        mock_classify.return_value = _make_classification()
        coord = self._make_stub()

        asyncio.run(coord._async_send_briefing(MagicMock(), send_notifications=False))

        coord.hass.services.async_call.assert_not_called()
        assert coord._last_briefing == FULL_BRIEFING
        assert coord._briefing_sent_today is True

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_generate_briefing,
    )
    @patch("custom_components.climate_advisor.coordinator.classify_day")
    def test_send_notifications_true_still_sends(self, mock_classify, mock_gen, mock_pred, mock_outdoor):
        """Send Briefing (default send_notifications=True) sends normally."""
        mock_classify.return_value = _make_classification()
        coord = self._make_stub()

        asyncio.run(coord._async_send_briefing(MagicMock(), send_notifications=True))

        calls = coord.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 2


# ---------------------------------------------------------------------------
# Tests: Temperature normalization (Issue #58 — Celsius/Fahrenheit support)
# ---------------------------------------------------------------------------


class TestTemperatureNormalization:
    """Tests for inbound temperature conversion in coordinator helper methods.

    _get_outdoor_temp() and _get_indoor_temp() must convert sensor/entity
    values from the user's configured unit into internal Fahrenheit before
    returning them.
    """

    def _make_coord_stub(self, config_overrides: dict | None = None):
        """Build a minimal coordinator-like object for testing temperature helpers."""
        import types

        from custom_components.climate_advisor.coordinator import (
            ClimateAdvisorCoordinator,
        )

        coord = MagicMock()
        coord.hass = MagicMock()
        coord.hass.states = MagicMock()

        config = {
            "climate_entity": "climate.test_thermostat",
            "outdoor_temp_source": "sensor",
            "outdoor_temp_entity": "sensor.outdoor_temp",
            "indoor_temp_source": "climate_fallback",
            "temp_unit": "fahrenheit",
        }
        if config_overrides:
            config.update(config_overrides)
        coord.config = config

        # Bind the real methods under test to our mock coordinator
        coord._get_outdoor_temp = types.MethodType(ClimateAdvisorCoordinator._get_outdoor_temp, coord)
        # Issue #1032: _get_outdoor_temp now delegates to these helpers (sensor read, fallback state, weather tail);
        # Issue #1689: the sensor read checks the reconnect glitch through the last three.
        for _helper in (
            "_read_outdoor_sensor",
            "_note_outdoor_sensor_state",
            "_get_weather_outdoor_temp",
            "_outdoor_reading_glitched",
            "_cached_companions",
            "_reconnect_watch_for",
        ):
            setattr(coord, _helper, types.MethodType(getattr(ClimateAdvisorCoordinator, _helper), coord))
        coord._get_indoor_temp_with_provenance = types.MethodType(
            ClimateAdvisorCoordinator._get_indoor_temp_with_provenance, coord
        )
        coord._get_indoor_temp = types.MethodType(ClimateAdvisorCoordinator._get_indoor_temp, coord)
        return coord

    def _make_state(self, state_value: str, attributes: dict | None = None) -> MagicMock:
        """Create a mock HA state object."""
        mock = MagicMock()
        mock.state = state_value
        mock.attributes = attributes or {}
        return mock

    # ------------------------------------------------------------------
    # _get_outdoor_temp — sensor source
    # ------------------------------------------------------------------

    def test_celsius_outdoor_temp_normalized(self):
        """Sensor returns 25°C; with celsius config, _get_outdoor_temp returns ~77°F."""
        coord = self._make_coord_stub({"temp_unit": "celsius"})
        coord.hass.states.get.return_value = self._make_state("25")

        result = coord._get_outdoor_temp({})

        # 25°C × 9/5 + 32 = 77.0°F
        assert abs(result - 77.0) < 0.01

    def test_fahrenheit_outdoor_temp_passthrough(self):
        """Sensor returns 77°F; with fahrenheit config, _get_outdoor_temp returns 77.0."""
        coord = self._make_coord_stub({"temp_unit": "fahrenheit"})
        coord.hass.states.get.return_value = self._make_state("77")

        result = coord._get_outdoor_temp({})

        assert result == 77.0

    def test_celsius_outdoor_temp_fallback_from_weather_attrs(self):
        """When sensor entity is absent, weather_attrs temperature is also converted."""
        coord = self._make_coord_stub(
            {
                "temp_unit": "celsius",
                "outdoor_temp_source": "weather_service",
            }
        )

        # weather_attrs carries 20°C → expect 68°F internally
        result = coord._get_outdoor_temp({"temperature": 20})

        assert abs(result - 68.0) < 0.01

    def test_fahrenheit_outdoor_weather_attrs_passthrough(self):
        """weather_service source with fahrenheit config passes value through unchanged."""
        coord = self._make_coord_stub(
            {
                "temp_unit": "fahrenheit",
                "outdoor_temp_source": "weather_service",
            }
        )

        result = coord._get_outdoor_temp({"temperature": 68})

        assert result == 68.0

    # ------------------------------------------------------------------
    # _get_indoor_temp — climate_fallback source
    # ------------------------------------------------------------------

    def test_celsius_indoor_temp_normalized(self):
        """Climate entity current_temperature is 22°C; celsius config → ~71.6°F returned."""
        coord = self._make_coord_stub({"temp_unit": "celsius"})
        climate_state = self._make_state("heat", {"current_temperature": 22})
        coord.hass.states.get.return_value = climate_state

        result = coord._get_indoor_temp()

        # 22°C × 9/5 + 32 = 71.6°F
        assert result is not None
        assert abs(result - 71.6) < 0.01

    def test_fahrenheit_indoor_temp_passthrough(self):
        """Climate entity current_temperature is 77°F; fahrenheit config → 77.0 returned."""
        coord = self._make_coord_stub({"temp_unit": "fahrenheit"})
        climate_state = self._make_state("heat", {"current_temperature": 77})
        coord.hass.states.get.return_value = climate_state

        result = coord._get_indoor_temp()

        assert result == 77.0

    def test_indoor_temp_none_when_no_climate_state(self):
        """When climate entity state is unavailable, _get_indoor_temp returns None."""
        coord = self._make_coord_stub({"temp_unit": "celsius"})
        coord.hass.states.get.return_value = None

        result = coord._get_indoor_temp()

        assert result is None

    def test_indoor_temp_none_when_current_temperature_missing(self):
        """When current_temperature attribute is absent, _get_indoor_temp returns None."""
        coord = self._make_coord_stub({"temp_unit": "fahrenheit"})
        climate_state = self._make_state("heat", {})  # no current_temperature key
        coord.hass.states.get.return_value = climate_state

        result = coord._get_indoor_temp()

        assert result is None

    # ------------------------------------------------------------------
    # _get_indoor_temp — explicit sensor source
    # ------------------------------------------------------------------

    def test_celsius_indoor_sensor_source_normalized(self):
        """Explicit indoor sensor returning 20°C with celsius config → 68°F returned."""
        coord = self._make_coord_stub(
            {
                "temp_unit": "celsius",
                "indoor_temp_source": "sensor",
                "indoor_temp_entity": "sensor.indoor_temp",
            }
        )
        coord.hass.states.get.return_value = self._make_state("20")

        result = coord._get_indoor_temp()

        assert result is not None
        assert abs(result - 68.0) < 0.01

    def test_fahrenheit_indoor_sensor_source_passthrough(self):
        """Explicit indoor sensor returning 72°F with fahrenheit config → 72.0 returned."""
        coord = self._make_coord_stub(
            {
                "temp_unit": "fahrenheit",
                "indoor_temp_source": "sensor",
                "indoor_temp_entity": "sensor.indoor_temp",
            }
        )
        coord.hass.states.get.return_value = self._make_state("72")

        result = coord._get_indoor_temp()

        assert result == 72.0


# ---------------------------------------------------------------------------
# Tests: Briefing regeneration on day-type change (Issue #78)
# ---------------------------------------------------------------------------

REGEN_FULL = "Full briefing (regenerated)"
REGEN_SHORT = "TLDR (regenerated)"


def _side_effect_regen(**kwargs):
    if kwargs.get("verbosity") == "tldr_only":
        return REGEN_SHORT
    return REGEN_FULL


class TestBriefingRegeneration:
    """Verify that the briefing text is regenerated when day_type changes."""

    def _make_coord(self):
        """Build a minimal coordinator stub for regeneration tests."""
        import types

        from custom_components.climate_advisor.coordinator import (
            ClimateAdvisorCoordinator,
        )

        coord = MagicMock()
        coord.hass = MagicMock()
        coord.hass.services = MagicMock()
        coord.hass.services.async_call = AsyncMock()

        coord.config = {
            "notify_service": "notify.mobile_app_phone",
            "comfort_heat": 70,
            "comfort_cool": 75,
            "setback_heat": 60,
            "setback_cool": 80,
            "wake_time": "06:30",
            "sleep_time": "22:30",
            "push_briefing": True,
            "email_briefing": True,
        }

        coord._briefing_sent_today = True
        coord._briefing_day_type = DAY_TYPE_WARM
        coord._briefing_today_high = 85
        coord._briefing_windows_recommended = None  # Issue #1211 drift trigger: bare MagicMock otherwise
        # Issue #847: _maybe_regenerate_briefing_for_drift() gained a third
        # nat_vent_cutoff/nat_vent_cutoff_reason drift trigger, which reads these
        # three fields via getattr(..., None)/window_advice.plan directly. `coord`
        # here is a bare MagicMock() (not object.__new__()), so any unstubbed
        # attribute silently returns a child MagicMock instead of None — comparing
        # that against a real float/datetime in the new drift math raises. Stub
        # them the same way _briefing_today_high already is.
        coord.window_advice.plan = None
        coord._briefing_nat_vent_cutoff = None
        coord._briefing_nat_vent_cutoff_reason = None
        # Issue #876: evening_open_time drift trigger, same MagicMock-autospec hazard
        # as nat_vent_cutoff/nat_vent_cutoff_reason above — must be stubbed explicitly.
        coord._briefing_evening_open_time = None
        coord._last_briefing = "Old warm briefing"
        coord._last_briefing_short = "Old warm TLDR"
        coord._automation_enabled = True

        coord.automation_engine = MagicMock()
        coord.automation_engine._grace_active = False
        coord.automation_engine._last_resume_source = None
        coord.automation_engine._manual_override_active = False
        coord.automation_engine.is_paused_by_door = False
        coord.automation_engine.apply_classification = AsyncMock()

        # Issue #948: _build_briefing_text() now calls get_hvac_runtime_today()
        # directly — see the identical stub/comment in
        # TestBriefingNotificationSplit._make_coordinator_stub() above.
        coord.get_hvac_runtime_today = MagicMock(return_value=0.0)

        coord.learning = MagicMock()
        coord.learning.generate_suggestions.return_value = []
        coord.learning.get_thermal_model.return_value = {}

        coord._async_save_state = AsyncMock()
        # Issue #511: _async_end_of_day now refetches the hourly forecast immediately
        # after clearing it, to close the midnight interpolation data gap.
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)

        # Stubs for Phase 2 ceiling guard (not under test here)
        coord._get_indoor_temp = MagicMock(return_value=None)
        coord._occupancy_mode = "home"
        coord.window_advice.apply_outdoor_gate = MagicMock()
        coord._last_predicted_indoor = []
        # Issue #1230 R6b: v3 as the primary (what this bare mock models): v3's curve and model, unchanged.
        coord._refresh_control_prediction = AsyncMock()
        coord.control_predicted_indoor = MagicMock(side_effect=lambda: coord._last_predicted_indoor)
        coord.control_thermal_model = MagicMock(side_effect=lambda base: base)
        coord._current_classification = None

        # async_add_executor_job is now awaited by _async_update_data/_async_send_briefing for ODE offload.
        coord.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
        # Issue #812: _async_send_briefing/_async_update_data now route ODE offload
        # through self._executor_job() (zone-tags the executor call — see
        # coordinator.py/log_capture.py) instead of self.hass.async_add_executor_job()
        # directly. `coord` here is a bare MagicMock, not a real coordinator instance,
        # so `coord._executor_job` needs its own explicit stub with the same
        # synchronous-passthrough behavior as the hass-level stub above.
        coord._executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))

        coord._build_briefing_text = types.MethodType(ClimateAdvisorCoordinator._build_briefing_text, coord)
        coord._maybe_regenerate_briefing_for_drift = types.MethodType(
            ClimateAdvisorCoordinator._maybe_regenerate_briefing_for_drift, coord
        )

        return coord

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_regen,
    )
    def test_regenerated_on_day_type_change(self, mock_gen, mock_pred, mock_outdoor):
        """When day_type changes and briefing was already sent, text is regenerated.

        Calls the real _maybe_regenerate_briefing_for_drift() — not a copy of its
        condition — so this test actually exercises production logic.
        """
        coord = self._make_coord()
        coord._current_classification = _make_classification(day_type=DAY_TYPE_HOT, today_high=85)

        regenerated = coord._maybe_regenerate_briefing_for_drift()

        assert regenerated is True
        assert coord._last_briefing == REGEN_FULL
        assert coord._last_briefing_short == REGEN_SHORT
        assert coord._briefing_day_type == DAY_TYPE_HOT

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_regen,
    )
    def test_regenerated_when_the_classifiers_windows_answer_flips(self, mock_gen, mock_pred, mock_outdoor):
        """Issue #1211: the header/windows row/tips depend on whether windows are recommended, so a flip of
        the CLASSIFIER's answer (same day type, same high) must regenerate the text."""
        coord = self._make_coord()
        coord._briefing_windows_recommended = False
        c = _make_classification(day_type=DAY_TYPE_WARM, today_high=85)
        c.forecast_windows_recommended = True
        coord._current_classification = c

        assert coord._maybe_regenerate_briefing_for_drift() is True
        assert coord._briefing_windows_recommended is True

    def test_not_regenerated_when_only_the_live_gated_flag_flaps(self):
        """Issue #1211: the live outdoor gate clears ``windows_recommended`` several times a day; that must
        not regenerate (the classifier's own answer is unchanged)."""
        coord = self._make_coord()
        coord._briefing_windows_recommended = True
        c = _make_classification(day_type=DAY_TYPE_WARM, today_high=85)
        c.forecast_windows_recommended = True
        c.windows_recommended = False  # cleared by the live gate
        coord._current_classification = c

        assert coord._maybe_regenerate_briefing_for_drift() is False

    def test_not_regenerated_when_same_day_type_and_high(self):
        """When neither day_type nor today_high has meaningfully changed, no regeneration."""
        coord = self._make_coord()
        coord._current_classification = _make_classification(day_type=DAY_TYPE_WARM, today_high=85)

        regenerated = coord._maybe_regenerate_briefing_for_drift()

        assert regenerated is False
        assert coord._last_briefing == "Old warm briefing"

    def test_not_regenerated_on_small_today_high_jitter(self):
        """A small forecast jitter (below the drift threshold) must not spam regeneration."""
        coord = self._make_coord()
        # _make_coord() bakes in _briefing_today_high=85; 1.5°F is below
        # BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F (3.0) — should be treated as noise.
        coord._current_classification = _make_classification(day_type=DAY_TYPE_WARM, today_high=86.5)

        regenerated = coord._maybe_regenerate_briefing_for_drift()

        assert regenerated is False
        assert coord._last_briefing == "Old warm briefing"

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_regen,
    )
    def test_regenerated_on_today_high_drift_same_day_type(self, mock_gen, mock_pred, mock_outdoor):
        """Reproduces the reported bug: today_high drifts within the same category.

        Before this fix, the regen gate only fired on a day_type category
        change — a same-category drift (e.g. 85°F baked into the briefing vs.
        the classifier now computing 90°F, still "warm") never regenerated,
        so the displayed high could go stale for hours.
        """
        coord = self._make_coord()
        # _make_coord() bakes in _briefing_today_high=85; 5°F drift is above
        # BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F (3.0).
        coord._current_classification = _make_classification(day_type=DAY_TYPE_WARM, today_high=90)

        regenerated = coord._maybe_regenerate_briefing_for_drift()

        assert regenerated is True
        assert coord._last_briefing == REGEN_FULL
        assert coord._briefing_today_high == 90

    def test_not_regenerated_before_first_briefing(self):
        """Before briefing has been sent today, no regeneration."""
        coord = self._make_coord()
        coord._briefing_sent_today = False
        coord._briefing_day_type = None
        coord._current_classification = _make_classification(day_type=DAY_TYPE_HOT)

        regenerated = coord._maybe_regenerate_briefing_for_drift()

        assert regenerated is False
        assert coord._last_briefing == "Old warm briefing"

    def test_briefing_day_type_set_after_send(self):
        """After _async_send_briefing, _briefing_day_type matches classification."""
        import types

        from custom_components.climate_advisor.coordinator import (
            ClimateAdvisorCoordinator,
        )

        coord = self._make_coord()
        coord._briefing_sent_today = False
        coord._briefing_day_type = None
        coord._today_record = None

        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock())
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        _bind_refresh_hourly_forecast(coord)

        coord._async_send_briefing = types.MethodType(ClimateAdvisorCoordinator._async_send_briefing, coord)

        with (
            patch(
                "custom_components.climate_advisor.coordinator.classify_day",
                return_value=_make_classification(day_type=DAY_TYPE_HOT),
            ),
            patch(
                "custom_components.climate_advisor.coordinator.generate_briefing",
                side_effect=_side_effect_regen,
            ),
            patch(
                "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
                return_value=[],
            ),
            patch(
                "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
                return_value=[],
            ),
        ):
            asyncio.run(coord._async_send_briefing(MagicMock()))

        assert coord._briefing_day_type == DAY_TYPE_HOT

    @patch(
        "custom_components.climate_advisor.coordinator._build_future_forecast_outdoor",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator._build_predicted_indoor_future",
        return_value=[],
    )
    @patch(
        "custom_components.climate_advisor.coordinator.generate_briefing",
        side_effect=_side_effect_regen,
    )
    def test_regeneration_does_not_send_notifications(self, mock_gen, mock_pred, mock_outdoor):
        """Regeneration updates cached text but does NOT call notify services."""
        coord = self._make_coord()
        new_classification = _make_classification(day_type=DAY_TYPE_HOT)

        coord._current_classification = new_classification
        if (
            coord._briefing_sent_today
            and coord._briefing_day_type is not None
            and coord._current_classification.day_type != coord._briefing_day_type
        ):
            coord._last_briefing, coord._last_briefing_short = coord._build_briefing_text(coord._current_classification)
            coord._briefing_day_type = coord._current_classification.day_type

        # Briefing text was updated
        assert coord._last_briefing == REGEN_FULL
        # But no notification services were called
        coord.hass.services.async_call.assert_not_called()

    def test_state_persistence_round_trip(self):
        """_briefing_day_type survives save → restore cycle."""
        coord = self._make_coord()
        coord._briefing_day_type = DAY_TYPE_WARM

        # Simulate _build_state_dict briefing_state section
        briefing_state = {
            "sent_today": coord._briefing_sent_today,
            "last_text": coord._last_briefing,
            "last_text_short": coord._last_briefing_short,
            "briefing_day_type": coord._briefing_day_type,
        }

        # Simulate _restore_state for briefing section
        restored_coord = self._make_coord()
        restored_coord._briefing_day_type = None  # start clean
        restored_coord._briefing_day_type = briefing_state.get("briefing_day_type")

        assert restored_coord._briefing_day_type == DAY_TYPE_WARM

    def test_state_persistence_backward_compatible(self):
        """Old state files without briefing_day_type restore as None."""
        coord = self._make_coord()
        coord._briefing_day_type = "something"

        # Old state file has no briefing_day_type key
        old_briefing_state = {
            "sent_today": True,
            "last_text": "old briefing",
            "last_text_short": "old tldr",
        }
        coord._briefing_day_type = old_briefing_state.get("briefing_day_type")

        assert coord._briefing_day_type is None

    def test_pred_archive_persistence_round_trip(self):
        """pred_archive survives _build_state_dict → async_restore_state cycle.

        Verifies:
        - int keys are serialized as str (JSON compatibility)
        - str keys round-trip back to int on restore
        - float values are preserved
        - invalid/non-numeric keys in corrupted state are skipped
        """
        coord = self._make_coord()

        # Populate archive with two int-keyed entries
        key1 = 1747202400  # 2026-05-14 22:40:00 UTC (30-min boundary)
        key2 = 1747204200  # 2026-05-14 23:10:00 UTC (30-min boundary)
        coord._pred_archive = {key1: 71.5, key2: 72.3}

        # Simulate _build_state_dict pred_archive serialization
        serialized = {str(k): v for k, v in coord._pred_archive.items()}

        # Verify JSON key types
        for k in serialized:
            assert isinstance(k, str), f"Serialized key must be str, got {type(k)}"

        # Simulate async_restore_state restore block
        restored_coord = self._make_coord()
        restored_coord._pred_archive = {}

        raw_archive = serialized
        if isinstance(raw_archive, dict):
            restored: dict[int, float] = {}
            for k, v in raw_archive.items():
                try:
                    restored[int(k)] = float(v)
                except ValueError, TypeError:
                    continue
            restored_coord._pred_archive = restored

        assert restored_coord._pred_archive[key1] == 71.5
        assert restored_coord._pred_archive[key2] == 72.3
        assert len(restored_coord._pred_archive) == 2

    def test_pred_archive_persistence_skips_invalid_keys(self):
        """Corrupted state dict with non-numeric keys is restored safely."""
        coord = self._make_coord()
        coord._pred_archive = {}

        # Simulated corrupted state containing non-numeric keys
        bad_archive = {"not_a_number": 70.0, "also_bad": 71.0, "1747202400": 72.5}

        if isinstance(bad_archive, dict):
            restored: dict[int, float] = {}
            for k, v in bad_archive.items():
                try:
                    restored[int(k)] = float(v)
                except ValueError, TypeError:
                    continue
            coord._pred_archive = restored

        # Only the valid numeric key survives
        assert len(coord._pred_archive) == 1
        assert coord._pred_archive[1747202400] == 72.5

    def test_end_of_day_resets_briefing_day_type(self):
        """_async_end_of_day resets _briefing_day_type to None."""
        import types

        from custom_components.climate_advisor.coordinator import (
            ClimateAdvisorCoordinator,
        )

        coord = self._make_coord()
        coord._briefing_day_type = DAY_TYPE_HOT
        coord._briefing_sent_today = True
        coord._today_record = None
        coord._hvac_on_since = None
        coord._last_violation_check = None
        coord._outdoor_temp_history = MagicMock()
        coord._indoor_temp_history = MagicMock()
        coord.weather.hourly = MagicMock()

        coord._async_end_of_day = types.MethodType(ClimateAdvisorCoordinator._async_end_of_day, coord)

        asyncio.run(coord._async_end_of_day(MagicMock()))

        assert coord._briefing_day_type is None
        assert coord._briefing_sent_today is False

    def test_end_of_day_watchdog_not_triggered_by_fan_only_only_night(self):
        """Issue #912 direct regression: a fan-only-only night must NOT trip the
        thermal_learning_no_observations watchdog.

        Occupant impact: before this fix, an all-night whole-house-fan / thermostat
        fan_only run (the compressor/burner never turned on) got reported to the
        occupant as if 402 minutes of real heat/cool runtime had occurred with zero
        thermal observations recorded — a false, alarming claim about energy use the
        system never incurred. With hvac_runtime_minutes correctly at 0 for a
        fan-only-only day, this watchdog (gated on hvac_runtime_minutes > 30.0) must
        not fire at all.
        """
        import types

        from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
        from custom_components.climate_advisor.learning import DailyRecord

        coord = self._make_coord()
        coord._today_record = DailyRecord(
            date="2026-04-05",
            day_type="mild",
            trend_direction="stable",
            hvac_runtime_minutes=0.0,
            thermostat_fan_only_runtime_minutes=402.0,
            thermal_session_count=0,
        )
        coord._hvac_session_mode = None
        coord._hvac_on_since = None
        coord._thermostat_fan_only_on_since = None
        coord._last_violation_check = None
        coord._outdoor_temp_history = []
        coord._indoor_temp_history = []
        coord.weather.hourly = []
        coord._emit_event = MagicMock()

        coord._async_end_of_day = types.MethodType(ClimateAdvisorCoordinator._async_end_of_day, coord)

        asyncio.run(coord._async_end_of_day(MagicMock()))

        emitted_event_names = [call.args[0] for call in coord._emit_event.call_args_list]
        assert "thermal_learning_no_observations" not in emitted_event_names
        # The record itself must still show the true split after end-of-day processing.
        # (record_day()/save_state() are MagicMock/AsyncMock on this stub, so
        # _today_record is not reset to None here — only the watchdog gate matters.)

    def test_end_of_day_watchdog_still_triggers_for_real_heat_runtime_regression_guard(self):
        """Regression guard: real heat/cool runtime with zero observations must
        still trip the watchdog exactly as before this fix."""
        import types

        from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
        from custom_components.climate_advisor.learning import DailyRecord

        coord = self._make_coord()
        coord._today_record = DailyRecord(
            date="2026-04-05",
            day_type="cold",
            trend_direction="stable",
            hvac_runtime_minutes=45.0,
            thermostat_fan_only_runtime_minutes=0.0,
            thermal_session_count=0,
        )
        coord._hvac_session_mode = None
        coord._hvac_on_since = None
        coord._thermostat_fan_only_on_since = None
        coord._last_violation_check = None
        coord._outdoor_temp_history = []
        coord._indoor_temp_history = []
        coord.weather.hourly = []
        coord._emit_event = MagicMock()

        coord._async_end_of_day = types.MethodType(ClimateAdvisorCoordinator._async_end_of_day, coord)

        asyncio.run(coord._async_end_of_day(MagicMock()))

        emitted_event_names = [call.args[0] for call in coord._emit_event.call_args_list]
        assert "thermal_learning_no_observations" in emitted_event_names

    def test_end_of_day_watchdog_points_to_real_log_string(self, caplog):
        """Issue #986: the watchdog previously told the user to search HA logs for
        'Thermal obs skipped' — a string never emitted anywhere in the codebase.
        The watchdog must point at a line that is really logged, or anyone following
        its own advice searches for a phrase that will never match (Issue #1775: the real line for a
        heating/cooling cycle is "Thermal HVAC cycle excluded", written by `CycleRecordingLive`)."""
        import logging
        import types

        from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
        from custom_components.climate_advisor.learning import DailyRecord

        coord = self._make_coord()
        coord._today_record = DailyRecord(
            date="2026-04-05",
            day_type="cold",
            trend_direction="stable",
            hvac_runtime_minutes=45.0,
            thermostat_fan_only_runtime_minutes=0.0,
            thermal_session_count=0,
        )
        coord._hvac_session_mode = None
        coord._hvac_on_since = None
        coord._thermostat_fan_only_on_since = None
        coord._last_violation_check = None
        coord._outdoor_temp_history = []
        coord._indoor_temp_history = []
        coord.weather.hourly = []
        coord._emit_event = MagicMock()
        coord._structural_watchdog_warned = False
        coord.cycles.exclusions_for_day = lambda _day: {"cycle_setpoint_change": 1}  # a fault-like reason

        coord._async_end_of_day = types.MethodType(ClimateAdvisorCoordinator._async_end_of_day, coord)

        with caplog.at_level(logging.WARNING):
            asyncio.run(coord._async_end_of_day(MagicMock()))

        watchdog_records = [r for r in caplog.records if "Thermal learning watchdog" in r.message]
        assert len(watchdog_records) == 1, f"Expected one watchdog warning, got: {caplog.text}"
        # Issue #1775: heating/cooling cycles log "Thermal HVAC cycle excluded", not "Thermal obs abandoned" (that line
        # belongs to passive/ventilation/solar stretches), so the watchdog points at the cycle line.
        assert "Thermal HVAC cycle excluded" in watchdog_records[0].message
        assert "Thermal obs abandoned" not in watchdog_records[0].message
        assert "Thermal obs skipped" not in watchdog_records[0].message


# ---------------------------------------------------------------------------
# TestStateContradictionEvent — Fix 2: state_contradiction_warning event bridge
# ---------------------------------------------------------------------------


def _check_state_contradiction(hvac_mode, hvac_action, ca_fan_active, last_time, now):
    """Replicate the state contradiction check from _async_update_data."""
    _active_hvac_actions = {"heating", "cooling", "fan"}
    if hvac_mode == "off" and str(hvac_action).lower() in _active_hvac_actions:
        _is_expected_fan = str(hvac_action).lower() == "fan" and ca_fan_active
        if not _is_expected_fan:
            _dedup_window = datetime.timedelta(minutes=30)
            if last_time is None or (now - last_time) > _dedup_window:
                return [{"hvac_mode": hvac_mode, "hvac_action": hvac_action}]
    return []


class TestStateContradictionEvent:
    """Tests for the state_contradiction_warning event emission added to _async_update_data."""

    _NOW = datetime.datetime(2026, 4, 8, 21, 0, 0)

    def test_event_emitted_when_mode_off_action_fan(self):
        events = _check_state_contradiction("off", "fan", False, None, self._NOW)
        assert len(events) == 1
        assert events[0] == {"hvac_mode": "off", "hvac_action": "fan"}

    def test_event_emitted_when_mode_off_action_heating(self):
        events = _check_state_contradiction("off", "heating", False, None, self._NOW)
        assert len(events) == 1

    def test_event_emitted_when_mode_off_action_cooling(self):
        events = _check_state_contradiction("off", "cooling", False, None, self._NOW)
        assert len(events) == 1

    def test_no_event_when_ca_fan_is_active(self):
        """hvac_action=fan but CA itself activated the fan → expected, no event."""
        events = _check_state_contradiction("off", "fan", True, None, self._NOW)
        assert events == []

    def test_no_event_when_mode_is_not_off(self):
        events = _check_state_contradiction("heat", "heating", False, None, self._NOW)
        assert events == []

    def test_no_event_when_action_is_idle(self):
        events = _check_state_contradiction("off", "idle", False, None, self._NOW)
        assert events == []

    def test_dedup_suppresses_within_30_min(self):
        last = self._NOW - datetime.timedelta(minutes=10)
        events = _check_state_contradiction("off", "fan", False, last, self._NOW)
        assert events == []

    def test_dedup_allows_after_30_min(self):
        last = self._NOW - datetime.timedelta(minutes=31)
        events = _check_state_contradiction("off", "fan", False, last, self._NOW)
        assert len(events) == 1

    def test_dedup_allows_when_last_time_is_none(self):
        events = _check_state_contradiction("off", "fan", False, None, self._NOW)
        assert len(events) == 1

    def test_hvac_action_case_insensitive(self):
        events = _check_state_contradiction("off", "FAN", False, None, self._NOW)
        assert len(events) == 1


# ---------------------------------------------------------------------------
# Tests: fan→heating mapping in chart_log write (Change 6)
# ---------------------------------------------------------------------------


def _apply_fan_to_hvac_action_mapping(hvac_action, hvac_mode, fan_mode=""):
    """Replicate the fan→heating/cooling mapping logic from _async_update_data."""
    _hvac_action_str = str(hvac_action).lower() if hvac_action else ""
    _hvac_mode_str = str(hvac_mode).lower() if hvac_mode else ""
    _fan_mode_str = str(fan_mode).lower() if fan_mode else ""
    _fan_is_auto = not _fan_mode_str or _fan_mode_str.startswith("auto")
    if _hvac_action_str == "fan" and _fan_is_auto:
        if _hvac_mode_str == "heat":
            _hvac_action_str = "heating"
        elif _hvac_mode_str in ("cool", "heat_cool"):
            _hvac_action_str = "cooling"
    return _hvac_action_str


class TestChartLogFanMapping:
    """Tests for the fan→heating/cooling mapping added to chart_log write."""

    def test_fan_action_with_heat_mode_maps_to_heating(self):
        result = _apply_fan_to_hvac_action_mapping("fan", "heat")
        assert result == "heating"

    def test_fan_action_with_cool_mode_maps_to_cooling(self):
        result = _apply_fan_to_hvac_action_mapping("fan", "cool")
        assert result == "cooling"

    def test_fan_action_with_heat_cool_mode_maps_to_cooling(self):
        result = _apply_fan_to_hvac_action_mapping("fan", "heat_cool")
        assert result == "cooling"

    def test_fan_action_with_off_mode_stays_fan(self):
        """When hvac_mode=off and hvac_action=fan, no remapping — stays 'fan'."""
        result = _apply_fan_to_hvac_action_mapping("fan", "off")
        assert result == "fan"

    def test_heating_action_unchanged(self):
        result = _apply_fan_to_hvac_action_mapping("heating", "heat")
        assert result == "heating"

    def test_cooling_action_unchanged(self):
        result = _apply_fan_to_hvac_action_mapping("cooling", "cool")
        assert result == "cooling"

    def test_idle_action_unchanged(self):
        result = _apply_fan_to_hvac_action_mapping("idle", "heat")
        assert result == "idle"

    def test_empty_action_unchanged(self):
        result = _apply_fan_to_hvac_action_mapping("", "heat")
        assert result == ""

    def test_none_action_becomes_empty_string(self):
        result = _apply_fan_to_hvac_action_mapping(None, "heat")
        assert result == ""

    def test_fan_action_case_insensitive(self):
        """Input 'FAN' (uppercase) should also be mapped correctly."""
        result = _apply_fan_to_hvac_action_mapping("FAN", "heat")
        assert result == "heating"

    def test_fan_continuous_mode_stays_fan_in_heat(self):
        """fan_mode=on means continuous circulation — must NOT remap to heating.
        Regression test for #109: thermostat with fan_mode=on reports hvac_action=fan
        all day in heat mode, causing 12 hours of red on the HVAC bar.
        """
        result = _apply_fan_to_hvac_action_mapping("fan", "heat", fan_mode="on")
        assert result == "fan"

    def test_fan_continuous_mode_stays_fan_in_cool(self):
        """fan_mode=on in cool mode — circulation fan, not active cooling."""
        result = _apply_fan_to_hvac_action_mapping("fan", "cool", fan_mode="on")
        assert result == "fan"

    def test_fan_auto_mode_still_maps_to_heating(self):
        """fan_mode=auto means fan runs with HVAC cycle — #102 remap preserved."""
        result = _apply_fan_to_hvac_action_mapping("fan", "heat", fan_mode="auto")
        assert result == "heating"

    def test_fan_auto_low_mode_maps_to_heating(self):
        """auto_low is a speed variant of auto — still remap to heating."""
        result = _apply_fan_to_hvac_action_mapping("fan", "heat", fan_mode="auto_low")
        assert result == "heating"

    def test_fan_no_fan_mode_maps_to_heating(self):
        """fan_mode unset (empty string) — preserves original #102 behavior."""
        result = _apply_fan_to_hvac_action_mapping("fan", "heat", fan_mode="")
        assert result == "heating"


# ---------------------------------------------------------------------------
# Tests: event-driven chart_log appends include window fields (Issue #117)
# ---------------------------------------------------------------------------


def _simulate_hvac_action_change_append(
    old_action: str,
    new_action: str,
    sensor_open: bool,
    windows_recommended: bool,
) -> dict | None:
    """Replicate the hvac_action_change chart log write from _async_thermostat_changed.

    Returns the kwargs passed to append() if an edge was detected, else None.
    Without the fix, windows_open and windows_recommended would be absent here.
    """
    captured: dict = {}

    class _FakeChartLog:
        def append(self, **kwargs):
            captured.update(kwargs)

        def save(self):
            pass

    _chart_active_actions = {"heating", "cooling"}
    _was_active = old_action in _chart_active_actions
    _is_active = new_action in _chart_active_actions
    if _was_active != _is_active:
        _FakeChartLog().append(
            hvac=new_action,
            fan=False,
            indoor=70.0,
            outdoor=None,
            windows_open=sensor_open,
            windows_recommended=windows_recommended,
            event="hvac_action_change",
        )
        return captured
    return None


class TestChartLogWindowFields:
    """Event-driven chart log appends must include window state fields (Issue #117).

    Before the fix, the hvac_action_change / override / classification_change appends
    omitted windows_open and windows_recommended, defaulting both to False and causing
    the Win Rec and Windows chart bars to drop to zero on every HVAC event.
    """

    def test_heating_start_captures_sensor_open_true(self):
        result = _simulate_hvac_action_change_append(
            old_action="idle",
            new_action="heating",
            sensor_open=True,
            windows_recommended=True,
        )
        assert result is not None
        assert result["windows_open"] is True
        assert result["windows_recommended"] is True

    def test_heating_start_captures_sensor_open_false(self):
        result = _simulate_hvac_action_change_append(
            old_action="idle",
            new_action="heating",
            sensor_open=False,
            windows_recommended=False,
        )
        assert result is not None
        assert result["windows_open"] is False
        assert result["windows_recommended"] is False

    def test_heating_stop_captures_window_state(self):
        """heating → idle edge also records current window state."""
        result = _simulate_hvac_action_change_append(
            old_action="heating",
            new_action="idle",
            sensor_open=True,
            windows_recommended=True,
        )
        assert result is not None
        assert result["windows_open"] is True
        assert result["windows_recommended"] is True

    def test_cooling_start_captures_window_state(self):
        result = _simulate_hvac_action_change_append(
            old_action="idle",
            new_action="cooling",
            sensor_open=False,
            windows_recommended=False,
        )
        assert result is not None
        assert "windows_open" in result
        assert "windows_recommended" in result

    def test_no_edge_no_append(self):
        """heating → heating is not an edge — no chart log write."""
        result = _simulate_hvac_action_change_append(
            old_action="heating",
            new_action="heating",
            sensor_open=True,
            windows_recommended=True,
        )
        assert result is None

    def test_idle_to_idle_no_append(self):
        """idle → idle is not an edge — no chart log write."""
        result = _simulate_hvac_action_change_append(
            old_action="idle",
            new_action="idle",
            sensor_open=True,
            windows_recommended=True,
        )
        assert result is None

    def test_sensor_open_independent_of_hvac_action(self):
        """Physical sensor state reflects reality regardless of HVAC action."""
        heat_on = _simulate_hvac_action_change_append(
            old_action="idle",
            new_action="heating",
            sensor_open=True,
            windows_recommended=False,
        )
        heat_off = _simulate_hvac_action_change_append(
            old_action="heating",
            new_action="idle",
            sensor_open=True,
            windows_recommended=False,
        )
        assert heat_on["windows_open"] is True
        assert heat_off["windows_open"] is True


# ---------------------------------------------------------------------------
# Tests: ODE thermal model gate — empty {} is falsy, skips physics entirely
# (Issue #137 re-investigation: restart clears automation_engine._thermal_model)
# ---------------------------------------------------------------------------


def _build_future_forecast(now_dt, outdoor_temp: float = 56.0, count: int = 24) -> list[dict]:
    """Build a list of hourly forecast entries starting from now_dt+1h."""
    entries = []
    for i in range(1, count + 1):
        ts = now_dt.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=i)
        entries.append({"datetime": ts.isoformat(), "temperature": outdoor_temp})
    return entries


class TestOdeThermalModelGate:
    """After HA restart, automation_engine._thermal_model is {} (falsy).

    The old coordinator code passed automation_engine._thermal_model to
    _build_predicted_indoor_future.  An empty dict is falsy, so the physics gate
    at `if thermal_model and current_indoor_temp is not None:` is never entered.
    The fallback 'off-day' path then writes `_t_current` (= current_indoor_temp)
    for every future entry without ever updating it, so all pred_indoor values
    equal current_indoor_temp and delta = 0.0 in the chart_log.

    Fix: use self.learning.get_thermal_model() (persisted, survives restart) not
    automation_engine._thermal_model (in-memory, reset to {} on restart).
    """

    def test_empty_thermal_model_is_falsy(self):
        """Confirm {} thermal_model is falsy — physics gate skipped, causing constant fallback.

        This documents the root cause: automation_engine._thermal_model = {} after restart
        causes the gate `if thermal_model and ...` to skip physics entirely.
        """
        assert not {}, "Empty dict must be falsy — if thermal_model: is the physics gate"

    def test_empty_thermal_model_produces_constant_fallback(self):
        """_build_predicted_indoor_future with {} model returns all entries = current_indoor_temp.

        Demonstrates the post-restart regression: pred_indoor = indoor for all entries.
        Uses outdoor=72°F so day high >= 60°F → mode="off" (the actual regression scenario:
        warm/mild day, HVAC off, fallback anchors to current_indoor_temp without updating).
        """
        from custom_components.climate_advisor.coordinator import _build_predicted_indoor_future

        now = datetime.datetime(2026, 5, 13, 7, 37, 0)
        # 72°F outdoor → day high=72°F ≥ 60°F → mode="off" → off-day constant fallback
        forecast = _build_future_forecast(now, outdoor_temp=72.0)
        config = {
            "comfort_heat": 68,
            "comfort_cool": 75,
            "setback_heat": 60,
            "setback_cool": 80,
            "wake_time": "06:30",
            "sleep_time": "22:30",
        }
        result = _build_predicted_indoor_future(
            hourly_forecast=forecast,
            config=config,
            now=now,
            current_indoor_temp=69.0,
            thermal_model={},  # post-restart empty — falsy, skips physics gate
        )
        assert result, "Expected non-empty result"
        temps = [e["temp"] for e in result]
        # Off-day fallback anchors to current_indoor_temp (69.0) without updating _t_current
        assert all(t == 69.0 for t in temps), (
            f"Expected constant 69.0 from off-day fallback, got varied temps: {set(temps)}. "
            "This test documents the regression: empty thermal_model = pred_indoor always equals actual_indoor."
        )

    def test_physics_thermal_model_diverges_from_current(self):
        """_build_predicted_indoor_future with a real model produces varying predictions.

        With outdoor=72°F, indoor=69°F, k_passive=-0.05 (mild decay toward outdoor), the
        ODE tracks the home's actual trajectory rather than staying pinned at current_indoor_temp.
        """
        from custom_components.climate_advisor.coordinator import _build_predicted_indoor_future

        now = datetime.datetime(2026, 5, 13, 7, 37, 0)
        forecast = _build_future_forecast(now, outdoor_temp=72.0)
        config = {
            "comfort_heat": 68,
            "comfort_cool": 75,
            "setback_heat": 60,
            "setback_cool": 80,
            "wake_time": "06:30",
            "sleep_time": "22:30",
        }
        physics_model = {
            "confidence": "solid",
            "confidence_k_passive": "solid",
            "k_passive": -0.05,
            "k_active_heat": 6.8,
            "k_active_cool": -3.5,
        }
        result = _build_predicted_indoor_future(
            hourly_forecast=forecast,
            config=config,
            now=now,
            current_indoor_temp=69.0,
            thermal_model=physics_model,
        )
        assert result, "Expected non-empty result"
        temps = [e["temp"] for e in result]
        # With k_passive=-0.05 and outdoor=56°F, indoor decays toward outdoor+equilibrium.
        # Predictions should NOT all be 69.0.
        assert not all(t == 69.0 for t in temps), (
            "Expected ODE-varying predictions with real thermal model, got all=69.0. "
            "Fix: coordinator must use self.learning.get_thermal_model() not automation_engine._thermal_model."
        )


class TestGetHvacRuntimeToday:
    """Tests for get_hvac_runtime_today() (Issue #464) — the single source of truth
    consolidating a formula previously copy-pasted in coordinator.py, ai_skills_context.py,
    and ai_skills_activity.py."""

    def _make_coord(self, hvac_runtime_minutes: float | None, hvac_on_since):
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        if hvac_runtime_minutes is None:
            coord._today_record = None
        else:
            record = MagicMock()
            record.hvac_runtime_minutes = hvac_runtime_minutes
            coord._today_record = record
        coord._hvac_on_since = hvac_on_since
        return coord

    def test_no_today_record_and_no_session_returns_zero(self):
        coord = self._make_coord(None, None)
        assert coord.get_hvac_runtime_today() == 0.0

    def test_base_runtime_only_when_no_active_session(self):
        coord = self._make_coord(42.0, None)
        assert coord.get_hvac_runtime_today() == 42.0

    def test_active_session_adds_elapsed_minutes_to_base(self):
        """5.0 base + 20 min active session (elapsed at query time) = 25.0."""
        from unittest.mock import patch

        from custom_components.climate_advisor import coordinator as _coord_mod

        now = datetime.datetime(2026, 4, 8, 12, 0, 0)
        on_since = now - datetime.timedelta(minutes=20)
        coord = self._make_coord(5.0, on_since)
        with patch.object(_coord_mod.dt_util, "now", return_value=now):
            assert coord.get_hvac_runtime_today() == 25.0

    def test_result_is_rounded_to_one_decimal(self):
        from unittest.mock import patch

        from custom_components.climate_advisor import coordinator as _coord_mod

        now = datetime.datetime(2026, 4, 8, 12, 0, 0)
        on_since = now - datetime.timedelta(seconds=100)  # 1.6667 min
        coord = self._make_coord(0.0, on_since)
        with patch.object(_coord_mod.dt_util, "now", return_value=now):
            assert coord.get_hvac_runtime_today() == 1.7
