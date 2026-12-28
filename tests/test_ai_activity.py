"""Tests for the STATE CROSS-VALIDATION context section (Issue #91).

Ported from async_build_activity_context() (retired, Issue #563) to
build_state_cross_validation_context() (ai_skills_context.py), which the
merged investigator skill now uses instead — same logic, moved verbatim.

Covers:
- STATE CROSS-VALIDATION section presence in context output
- [WARNING] emitted when hvac_mode=off but hvac_action is an active action
- [FLAG] emitted when indoor temp is outside comfort band
- [OK] emitted when indoor temp is within comfort band
- No flags when state is consistent
- cross-validation absent when temps are non-numeric (graceful skip)
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from unittest.mock import MagicMock

# ── HA module stubs must be in place before importing climate_advisor modules ──
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

# Patch dt_util.now before import
import pytest  # noqa: E402


def _frozen_now_value():
    return datetime(2026, 4, 7, 14, 0, 0)


from custom_components.climate_advisor.ai_skills_context import (  # noqa: E402
    build_state_cross_validation_context,
)
from custom_components.climate_advisor.const import (  # noqa: E402
    ATTR_FAN_STATUS,
    ATTR_HVAC_ACTION,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_hass(hvac_mode: str = "heat", current_temp: float | str = 72.0) -> MagicMock:
    """Build a minimal hass mock with a climate entity state."""
    hass = MagicMock()
    climate_state = MagicMock()
    climate_state.state = hvac_mode
    climate_state.attributes = {"current_temperature": current_temp}
    hass.states.get = MagicMock(return_value=climate_state)
    return hass


def _make_coordinator(
    hvac_action: str = "heating",
    comfort_heat: float = 68.0,
    comfort_cool: float = 76.0,
    fan_status: str = "inactive",
    hvac_mode: str = "heat",
) -> MagicMock:
    """Build a minimal coordinator mock."""
    coord = MagicMock()
    # Issue #466: hvac_mode is read from coordinator.data now, not hass.states.get() —
    # must be set here to match the hvac_mode passed to _make_hass() for the same scenario.
    coord.data = {ATTR_HVAC_ACTION: hvac_action, ATTR_FAN_STATUS: fan_status, "hvac_mode": hvac_mode}
    coord.config = {
        "climate_entity": "climate.thermostat",
        "comfort_heat": comfort_heat,
        "comfort_cool": comfort_cool,
    }
    # Return None from get_thermal_model so the swing acquisition try-block falls
    # back to THERMAL_SWING_DEFAULT_F instead of a MagicMock that breaks :.1f formatting.
    coord.learning.get_thermal_model.return_value = None
    return coord


def _build_context(
    hvac_mode: str = "heat",
    hvac_action: str = "heating",
    current_temp: float | str = 72.0,
    comfort_heat: float = 68.0,
    comfort_cool: float = 76.0,
    fan_status: str = "inactive",
) -> str:
    """Run build_state_cross_validation_context and return the string."""
    hass = _make_hass(hvac_mode=hvac_mode, current_temp=current_temp)
    coord = _make_coordinator(
        hvac_action=hvac_action,
        comfort_heat=comfort_heat,
        comfort_cool=comfort_cool,
        fan_status=fan_status,
        hvac_mode=hvac_mode,
    )
    return asyncio.run(build_state_cross_validation_context(hass, coord))


# ---------------------------------------------------------------------------
# Tests: STATE CROSS-VALIDATION section
# ---------------------------------------------------------------------------


class TestActivityCrossValidationSection:
    """build_state_cross_validation_context produces the STATE CROSS-VALIDATION section."""

    def test_section_always_present(self):
        """STATE CROSS-VALIDATION section header is always in the context."""
        ctx = _build_context()
        assert "STATE CROSS-VALIDATION" in ctx

    def test_no_flags_when_consistent(self):
        """No [WARNING]/[FLAG] when hvac_mode matches action and temp is in-band."""
        ctx = _build_context(
            hvac_mode="heat",
            hvac_action="heating",
            current_temp=72.0,
            comfort_heat=68.0,
            comfort_cool=76.0,
        )
        assert "[WARNING]" not in ctx
        assert "[FLAG]" not in ctx
        # [OK] is emitted because temp is in-band; "No contradictions detected" only
        # appears when temps are non-numeric and no other flags were raised.
        assert "[OK]" in ctx

    def test_ok_emitted_when_in_band(self):
        """[OK] line is emitted when temp is within comfort band."""
        ctx = _build_context(
            hvac_mode="heat",
            hvac_action="heating",
            current_temp=72.0,
            comfort_heat=68.0,
            comfort_cool=76.0,
        )
        assert "[OK]" in ctx

    def test_warning_when_hvac_mode_off_action_fan(self):
        """[WARNING] emitted when hvac_mode=off but hvac_action=fan and fan is inactive (stale state)."""
        ctx = _build_context(
            hvac_mode="off",
            hvac_action="fan",
            current_temp=72.0,
            fan_status="inactive",
        )
        assert "[WARNING]" in ctx
        assert "hvac_mode=off" in ctx
        assert "hvac_action='fan'" in ctx

    def test_no_warning_when_hvac_mode_off_action_fan_natural_ventilation(self):
        """No [WARNING] when hvac_mode=off + hvac_action=fan + fan_status=active (natural ventilation)."""
        ctx = _build_context(
            hvac_mode="off",
            hvac_action="fan",
            current_temp=72.0,
            fan_status="active",
        )
        assert "[WARNING]" not in ctx

    def test_no_warning_when_hvac_mode_off_action_fan_manual_override(self):
        """No [WARNING] when hvac_mode=off + hvac_action=fan + fan_status=running (manual override)."""
        ctx = _build_context(
            hvac_mode="off",
            hvac_action="fan",
            current_temp=72.0,
            fan_status="running (manual override)",
        )
        assert "[WARNING]" not in ctx

    def test_no_warning_when_hvac_mode_off_action_fan_active_unconfirmed(self):
        """Issue #458 regression: fan_status='active (unconfirmed)' (the WHF ground-truth-
        disagreement state added by #423) must suppress the contradiction warning, same as
        'active'/'running (manual override)'/'running (untracked)' — this allow-list
        previously omitted this value, misreporting a fan CA itself was running."""
        ctx = _build_context(
            hvac_mode="off",
            hvac_action="fan",
            current_temp=72.0,
            fan_status="active (unconfirmed)",
        )
        assert "[WARNING]" not in ctx

    def test_no_warning_when_hvac_mode_off_action_fan_untracked(self):
        """No [WARNING] when hvac_mode=off + hvac_action=fan + fan_status=running (untracked)."""
        ctx = _build_context(
            hvac_mode="off",
            hvac_action="fan",
            current_temp=72.0,
            fan_status="running (untracked)",
        )
        assert "[WARNING]" not in ctx

    def test_warning_when_hvac_mode_off_action_heating(self):
        """[WARNING] emitted when hvac_mode=off but hvac_action=heating."""
        ctx = _build_context(hvac_mode="off", hvac_action="heating")
        assert "[WARNING]" in ctx
        assert "hvac_action='heating'" in ctx

    def test_warning_when_hvac_mode_off_action_cooling(self):
        """[WARNING] emitted when hvac_mode=off but hvac_action=cooling."""
        ctx = _build_context(hvac_mode="off", hvac_action="cooling")
        assert "[WARNING]" in ctx

    def test_no_warning_when_hvac_mode_off_action_idle(self):
        """No [WARNING] when hvac_mode=off and hvac_action=idle (consistent)."""
        ctx = _build_context(hvac_mode="off", hvac_action="idle")
        assert "[WARNING]" not in ctx

    def test_no_warning_when_hvac_mode_off_action_off(self):
        """No [WARNING] when hvac_mode=off and hvac_action=off (consistent)."""
        ctx = _build_context(hvac_mode="off", hvac_action="off")
        assert "[WARNING]" not in ctx

    def test_flag_when_temp_below_comfort_heat(self):
        """[FLAG] emitted when indoor temp < comfort_heat by more than swing."""
        ctx = _build_context(
            hvac_mode="heat",
            hvac_action="heating",
            current_temp=65.0,
            comfort_heat=68.0,
            comfort_cool=76.0,
        )
        assert "[FLAG]" in ctx
        assert "below by" in ctx

    def test_flag_when_temp_above_comfort_cool(self):
        """[FLAG] emitted when indoor temp > comfort_cool by more than swing."""
        ctx = _build_context(
            hvac_mode="cool",
            hvac_action="cooling",
            current_temp=80.0,
            comfort_heat=68.0,
            comfort_cool=76.0,
        )
        assert "[FLAG]" in ctx
        assert "above by" in ctx

    def test_no_flag_when_temp_at_comfort_heat_boundary(self):
        """Temp == comfort_heat is in-band (L <= T is true)."""
        ctx = _build_context(
            hvac_mode="heat",
            hvac_action="heating",
            current_temp=68.0,
            comfort_heat=68.0,
            comfort_cool=76.0,
        )
        assert "[FLAG]" not in ctx
        assert "[OK]" in ctx

    def test_no_flag_when_temp_at_comfort_cool_boundary(self):
        """Temp == comfort_cool is in-band (T <= H is true)."""
        ctx = _build_context(
            hvac_mode="cool",
            hvac_action="cooling",
            current_temp=76.0,
            comfort_heat=68.0,
            comfort_cool=76.0,
        )
        assert "[FLAG]" not in ctx
        assert "[OK]" in ctx

    def test_no_comfort_flag_when_temp_unknown(self):
        """Comfort band check skipped gracefully when current_temp is 'unknown'."""
        ctx = _build_context(
            hvac_mode="heat",
            hvac_action="heating",
            current_temp="unknown",
        )
        # No exception; no FLAG or OK (can't compute)
        assert "[FLAG]" not in ctx
        assert "[OK]" not in ctx


class TestHvacModeFromCoordinatorData:
    """Issue #466: hvac_mode is read from coordinator.data now, not hass.states.get()."""

    def test_hvac_mode_read_from_coordinator_data_not_hass(self):
        """hass.states.get()'s climate_state.state must be ignored for hvac_mode —
        only coordinator.data['hvac_mode'] is authoritative."""
        hass = _make_hass(hvac_mode="cool", current_temp=72.0)
        coord = _make_coordinator(hvac_action="heating", hvac_mode="heat")
        ctx = asyncio.run(build_state_cross_validation_context(hass, coord))
        # hvac_mode=heat + hvac_action=heating is CONSISTENT -> no contradiction warning,
        # proving "heat" (from coordinator.data) was used, not "cool" (from hass mock).
        assert "[WARNING]" not in ctx

    def test_only_one_hass_states_get_call_for_current_temp(self):
        """Regression guard: current_temp must not trigger more than one
        independent hass.states.get() call."""
        coord = _make_coordinator()
        hass = _make_hass()
        asyncio.run(build_state_cross_validation_context(hass, coord))
        assert hass.states.get.call_count == 1


class TestSwingAcquisitionThreadsLearningHealth:
    """Issue #468: the swing-acquisition get_thermal_model() call must pass
    learning_health, matching the canonical shape used by coordinator.py/sensor.py."""

    def test_get_thermal_model_called_with_learning_health(self):
        _health = {"hvac_heat": {"attempts": 1, "committed": 1}}
        coord = _make_coordinator()
        coord.sensor_health.learning_health.return_value = _health
        coord.learning.get_thermal_model.return_value = {
            "swing_heat_f_display": 1.0,
            "swing_cool_f_display": 1.0,
        }
        hass = _make_hass()

        asyncio.run(build_state_cross_validation_context(hass, coord))

        coord.learning.get_thermal_model.assert_called_once_with(learning_health=_health)


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())
