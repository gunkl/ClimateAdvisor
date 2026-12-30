"""Tests for build_state_cross_validation_context() and build_override_details_context()
(moved from ai_skills_activity.py's async_build_activity_context, Issue #563).

These are two of the few genuinely unique, non-redundant pieces of the old activity
context builder — most of the rest (classification, automation state, config, etc.)
duplicated what the investigator's existing context providers already compute.
"""

from __future__ import annotations

import asyncio
import datetime
from unittest.mock import MagicMock, patch

from custom_components.climate_advisor.ai_skills_context import (
    build_override_details_context,
    build_state_cross_validation_context,
    get_provider_registry,
)

_NOW = datetime.datetime(2026, 7, 10, 14, 0, 0, tzinfo=datetime.UTC)


def _make_coordinator(data=None, config=None, learning=None, automation_engine=None, today_record=None):
    coord = MagicMock()
    coord.data = data or {}
    coord.config = config or {"climate_entity": "climate.thermostat", "comfort_heat": 68.0, "comfort_cool": 74.0}
    coord.learning = learning
    coord.automation_engine = automation_engine
    coord.day_record.record = today_record
    coord._event_log = []
    coord.observations.learning_health = MagicMock(return_value={})
    return coord


def _make_hass(current_temperature=71.0):
    hass = MagicMock()
    climate_state = MagicMock()
    climate_state.attributes = {"current_temperature": current_temperature}
    hass.states.get.return_value = climate_state
    return hass


class TestBuildStateCrossValidationContext:
    def test_within_comfort_band_reports_ok(self):
        coord = _make_coordinator(data={"hvac_mode": "heat", "hvac_action": "idle"})
        hass = _make_hass(current_temperature=71.0)
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        assert "[OK]" in ctx
        assert "within comfort band" in ctx

    def test_below_comfort_band_flags(self):
        coord = _make_coordinator(data={"hvac_mode": "heat", "hvac_action": "idle"})
        hass = _make_hass(current_temperature=60.0)
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        assert "[FLAG]" in ctx

    def test_shortfall_within_learned_swing_is_not_flagged(self):
        """A 0.5°F shortfall must not flag when the learned thermal swing is
        wider than the gap — regression guard for the deadband/swing logic
        (moved here from the old ai_skills_activity.py mirror-test, which
        re-implemented this arithmetic instead of calling the real function)."""
        learning = MagicMock()
        learning.get_thermal_model.return_value = {
            "swing_heat_f_display": 1.5,
            "swing_cool_f_display": 1.5,
        }
        coord = _make_coordinator(
            data={"hvac_mode": "heat", "hvac_action": "idle"},
            config={"climate_entity": "climate.thermostat", "comfort_heat": 68.0, "comfort_cool": 74.0},
            learning=learning,
        )
        hass = _make_hass(current_temperature=67.5)  # gap = 0.5°F < swing = 1.5°F
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        assert "[FLAG]" not in ctx
        assert "[OK]" in ctx

    def test_shortfall_beyond_learned_swing_still_flags(self):
        """A gap larger than the learned swing must still flag — the deadband
        suppresses noise, it doesn't hide real violations."""
        learning = MagicMock()
        learning.get_thermal_model.return_value = {
            "swing_heat_f_display": 1.5,
            "swing_cool_f_display": 1.5,
        }
        coord = _make_coordinator(
            data={"hvac_mode": "heat", "hvac_action": "idle"},
            config={"climate_entity": "climate.thermostat", "comfort_heat": 68.0, "comfort_cool": 74.0},
            learning=learning,
        )
        hass = _make_hass(current_temperature=65.0)  # gap = 3.0°F > swing = 1.5°F
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        assert "[FLAG]" in ctx
        assert "below" in ctx

    # ---- Issue #1258: the SAME swing rule as the comfort incident scan (mode gate + 0.5 F floor) ----------------
    @staticmethod
    def _ctx_1258(mode: str, indoor: float, swing_heat=1.4, swing_cool=1.4) -> str:
        learning = MagicMock()
        learning.get_thermal_model.return_value = {"swing_heat_f": swing_heat, "swing_cool_f": swing_cool}
        coord = _make_coordinator(data={"hvac_mode": mode, "hvac_action": "idle"}, learning=learning)
        return asyncio.run(build_state_cross_validation_context(_make_hass(current_temperature=indoor), coord))

    def test_1258_cold_room_with_thermostat_off_is_flagged_not_ok(self):
        """Owner rule (b): with the thermostat Off nothing holds the room by hysteresis -- 67 vs 68 is a shortfall.
        Before the fix this said "[OK] ... within comfort band" because the swing had no mode gate."""
        ctx = self._ctx_1258("off", 67.0)
        assert "[FLAG]" in ctx
        assert "[OK]" not in ctx
        assert "below by 1.0" in ctx

    def test_1258_hot_room_with_thermostat_in_heat_is_flagged(self):
        ctx = self._ctx_1258("heat", 75.0)
        assert "[FLAG]" in ctx and "above by 1.0" in ctx

    def test_1258_heat_mode_inside_the_swing_is_ok_not_flagged(self):
        ctx = self._ctx_1258("heat", 67.0)  # 1.0 under, learned heat swing 1.4, thermostat in heat
        assert "[FLAG]" not in ctx
        assert "[OK]" in ctx and "within tolerance" in ctx

    def test_1258_heat_mode_beyond_the_swing_is_a_shortfall(self):
        ctx = self._ctx_1258("heat", 66.3)  # 1.7 under > 1.4 swing
        assert "[FLAG]" in ctx and "below by 1.7" in ctx and "beyond tolerance" in ctx

    def test_1258_cool_side_mirror(self):
        assert "[FLAG]" not in self._ctx_1258("cool", 75.0)
        assert "[FLAG]" in self._ctx_1258("cool", 75.6)
        assert "[FLAG]" not in self._ctx_1258("heat_cool", 75.0)

    def test_1258_tiny_swing_is_floored_and_off_keeps_the_half_degree_floor(self):
        # Learned swing 0.2 -> tolerance 0.5 (as for the incident); with Off a 0.4 shortfall is also not flagged
        # (the incident scan's fixed 0.5 F rule), but 0.6 is.
        assert "[FLAG]" not in self._ctx_1258("heat", 67.6, swing_heat=0.2)
        assert "[FLAG]" not in self._ctx_1258("off", 67.6)
        assert "[FLAG]" in self._ctx_1258("off", 67.4)

    def test_1258_ai_line_shows_the_capped_tolerance(self):
        ctx = self._ctx_1258("heat", 64.5, swing_heat=4.0)  # 3.5 under; tolerance capped at 2.5
        assert "[FLAG]" in ctx and "beyond tolerance" in ctx
        assert "2.5" in ctx and "learned (capped)" in ctx
        ok = self._ctx_1258("heat", 66.0, swing_heat=4.0)  # 2.0 under, inside the capped 2.5
        assert "[FLAG]" not in ok and "learned (capped)" in ok

    def test_1258_unknown_mode_keeps_the_strict_rule(self):
        assert "[FLAG]" in self._ctx_1258("unavailable", 67.0)

    def test_hvac_off_but_action_heating_flags_warning(self):
        coord = _make_coordinator(data={"hvac_mode": "off", "hvac_action": "heating", "fan_status": "inactive"})
        hass = _make_hass(current_temperature=71.0)
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        assert "[WARNING]" in ctx
        assert "hvac_mode=off" in ctx

    def test_hvac_off_with_ca_fan_running_is_expected_not_flagged(self):
        coord = _make_coordinator(data={"hvac_mode": "off", "hvac_action": "fan", "fan_status": "active"})
        hass = _make_hass(current_temperature=71.0)
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        assert "[WARNING]" not in ctx

    def test_no_climate_entity_current_temp_unavailable_does_not_crash(self):
        coord = _make_coordinator(data={"hvac_mode": "heat", "hvac_action": "idle"}, config={})
        hass = _make_hass()
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        assert "=== STATE CROSS-VALIDATION ===" in ctx


class TestBuildOverrideDetailsContext:
    def test_no_overrides_shows_count_zero(self):
        coord = _make_coordinator()
        ctx = asyncio.run(build_override_details_context(None, coord))
        assert "Setpoint override count: 0" in ctx
        assert "no setpoint overrides recorded today" in ctx

    def test_no_active_override_reported(self):
        ae = MagicMock()
        ae._manual_override_active = False
        coord = _make_coordinator(automation_engine=ae)
        ctx = asyncio.run(build_override_details_context(None, coord))
        assert "Current override:  none active" in ctx

    def test_stuck_grace_detected_when_expired_and_not_active(self):
        ae = MagicMock()
        ae._manual_override_active = True
        ae._grace_active = False
        ae._grace_end_time = (_NOW - datetime.timedelta(minutes=5)).isoformat()
        ae._manual_override_time = None
        coord = _make_coordinator(automation_engine=ae)
        with patch("custom_components.climate_advisor.ai_skills_context.dt_util.now", return_value=_NOW):
            ctx = asyncio.run(build_override_details_context(None, coord))
        assert "STUCK GRACE DETECTED" in ctx

    def test_no_stuck_grace_when_grace_still_active(self):
        ae = MagicMock()
        ae._manual_override_active = True
        ae._grace_active = True
        ae._grace_end_time = (_NOW + datetime.timedelta(minutes=5)).isoformat()
        ae._manual_override_time = None
        coord = _make_coordinator(automation_engine=ae)
        with patch("custom_components.climate_advisor.ai_skills_context.dt_util.now", return_value=_NOW):
            ctx = asyncio.run(build_override_details_context(None, coord))
        assert "STUCK GRACE DETECTED" not in ctx

    def test_fan_ownership_section_present(self):
        coord = _make_coordinator()
        ctx = asyncio.run(build_override_details_context(None, coord))
        assert "=== FAN OWNERSHIP HISTORY ===" in ctx
        assert "no fan ownership transitions" in ctx

    def test_fan_ownership_transition_recorded(self):
        # The fan-ownership cutoff (unlike the rest of this function) uses real
        # datetime.datetime.now() directly, matching the original source it was
        # moved from — so the fixture event needs a real-ish recent timestamp,
        # not the fixed _NOW used elsewhere in this test file.
        recent = datetime.datetime.now(datetime.UTC)
        event_log = [{"type": "fan_activated", "time": recent}]
        coord = _make_coordinator()
        coord._event_log = event_log
        with patch("custom_components.climate_advisor.ai_skills_context.dt_util.as_local", side_effect=lambda x: x):
            ctx = asyncio.run(build_override_details_context(None, coord, hours=24))
        assert "CA owns fan" in ctx

    def test_blind_fan_stop_releases_ca_fan_ownership(self):
        """Issue #1037 (#957 mirror-check): ``fan_blind_stopped`` ends a CA-owned fan, so the
        ownership history must show CA releasing it — otherwise the tracker stays stale-True."""
        recent = datetime.datetime.now(datetime.UTC)
        coord = _make_coordinator()
        coord._event_log = [
            {"type": "fan_activated", "time": recent - datetime.timedelta(minutes=40)},
            {"type": "fan_blind_stopped", "time": recent - datetime.timedelta(minutes=1)},
        ]
        with patch("custom_components.climate_advisor.ai_skills_context.dt_util.as_local", side_effect=lambda x: x):
            ctx = asyncio.run(build_override_details_context(None, coord, hours=24))
        assert "CA owns fan" in ctx
        assert "CA released fan (fan_blind_stopped)" in ctx

    def test_fan_ownership_filters_by_window_before_200_limit(self):
        """Issue #432 regression: a fan-ownership transition well inside the requested
        window must survive even though the raw event log has far more than 200
        total entries, most of them outside the window.

        Old behavior: `raw_event_log[-200:]` sliced to the last 200 RAW ARRAY
        POSITIONS first, then filtered by time. A real ownership transition
        (sentinel) sits at position 0, 11 hours ago (inside the 12h window); a
        large block of 250 out-of-window "noise" entries (30h ago) is appended
        after it, followed by 50 in-window "filler" entries (1h ago). The old
        code's positional slice takes only the last 200 raw positions — entirely
        within the noise+filler block — so the sentinel, despite being inside the
        window, never even reaches the time filter. The total in-window count
        (51) is well under the 200-entry budget, so the corrected filter-first
        order keeps it.
        """
        now = datetime.datetime.now(datetime.UTC)
        sentinel = {
            "type": "nat_vent_fan_on",
            "time": (now - datetime.timedelta(hours=11)).isoformat(),
        }
        noise_events = [
            {
                "type": "comfort_band_applied",
                "time": (now - datetime.timedelta(hours=30, minutes=i)).isoformat(),
                "mode": "home",
                "floor": 64,
                "ceiling": 76,
                "active": "ceiling",
            }
            for i in range(250)
        ]
        filler_events = [
            {
                "type": "comfort_band_applied",
                "time": (now - datetime.timedelta(hours=1, minutes=i)).isoformat(),
                "mode": "home",
                "floor": 64,
                "ceiling": 76,
                "active": "ceiling",
            }
            for i in range(50)
        ]
        event_log = [sentinel] + noise_events + filler_events
        coord = _make_coordinator()
        coord._event_log = event_log
        with patch("custom_components.climate_advisor.ai_skills_context.dt_util.as_local", side_effect=lambda x: x):
            ctx = asyncio.run(build_override_details_context(None, coord, hours=12))
        assert "CA owns fan" in ctx, f"11h-old ownership transition missing from fan ownership history:\n{ctx}"

    def test_fan_ownership_limited_note_when_window_exceeds_200(self):
        now = datetime.datetime.now(datetime.UTC)
        event_log = [
            {
                "type": "fan_manual_override",
                "fan_after": "on",
                "time": (now - datetime.timedelta(minutes=i)).isoformat(),
            }
            for i in range(220)
        ]
        coord = _make_coordinator()
        coord._event_log = event_log
        with patch("custom_components.climate_advisor.ai_skills_context.dt_util.as_local", side_effect=lambda x: x):
            ctx = asyncio.run(build_override_details_context(None, coord, hours=12))
        assert "more than 200 events" in ctx


class TestProviderRegistration:
    def test_both_registered_in_provider_registry(self):
        registry = get_provider_registry()
        names = [p.name for p in registry.select()]
        assert "state_cross_validation" in names
        assert "override_details" in names


class TestFanOwnershipHistoryOccupantFanOff:
    """Issue #1226 mirror: the occupant's own fan-off ends their ownership in the AI history section too."""

    def _ctx(self, events):
        coord = _make_coordinator()
        coord._event_log = events
        with patch("custom_components.climate_advisor.ai_skills_context.dt_util.as_local", side_effect=lambda x: x):
            return asyncio.run(build_override_details_context(None, coord, hours=24))

    def test_occupant_fan_off_clears_user_ownership(self):
        now = datetime.datetime.now(datetime.UTC)
        ctx = self._ctx(
            [
                {"type": "fan_manual_override", "fan_after": "on", "time": now - datetime.timedelta(minutes=20)},
                {"type": "fan_manual_override", "fan_after": "off", "time": now - datetime.timedelta(minutes=10)},
            ]
        )
        assert "User owns fan" in ctx
        assert "Fan ownership cleared (fan_manual_override, fan->off)" in ctx

    def test_occupant_fan_on_alone_keeps_user_ownership(self):
        now = datetime.datetime.now(datetime.UTC)
        ctx = self._ctx(
            [{"type": "fan_manual_override", "fan_after": "on", "time": now - datetime.timedelta(minutes=5)}]
        )
        assert "User owns fan" in ctx
        assert "Fan ownership cleared" not in ctx
