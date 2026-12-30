"""Tests for v3 HVAC thermal observation lifecycle (Issue #121).

Covers 6 gap scenarios not present in test_thermal_observations.py or
test_hvac_session_detection.py:
  1. Cool mode end-to-end commit
  2. Fan-only session lifecycle
  3. Pre-heat buffer snapshot in v3 obs
  4. Session count tracking on commit
  5. Mid-session heat→cool mode switch
  6. Learning-disabled short-circuit

Tests bind the real coordinator v3 thermal methods to a minimal stub object
so the observation pipeline runs without a full HA environment.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

# ── HA module stubs ──────────────────────────────────────────────────────────
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

# ---------------------------------------------------------------------------
# Imports after stubs
# ---------------------------------------------------------------------------

from custom_components.climate_advisor.const import (  # noqa: E402
    OBS_TYPE_HVAC_COOL,
    OBS_TYPE_HVAC_HEAT,
)
from tests.helpers.multi_patch import patch_zone_clock  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_FAKE_NOW = datetime(2026, 4, 19, 12, 0, 0, tzinfo=UTC)


def _parse_datetime_real(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _make_dt_mock(now: datetime = _FAKE_NOW):
    mock_dt = MagicMock()
    mock_dt.now.return_value = now
    mock_dt.parse_datetime.side_effect = _parse_datetime_real
    return mock_dt


def _get_coordinator_class():
    mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    return mod.ClimateAdvisorCoordinator


def _make_v3_coord(
    *,
    indoor_temp: float = 68.0,
    outdoor_temp: float = 45.0,
    learning_enabled: bool = True,
):
    """Build a minimal coordinator stub with v3 HVAC observation methods bound."""
    ClimateAdvisorCoordinator = _get_coordinator_class()
    coord = object.__new__(ClimateAdvisorCoordinator)

    hass = MagicMock()

    def _consume_coroutine(coro):
        coro.close()

    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

    def _exec_job(fn, *args):
        # Issue #491: mirrors real HA semantics for both calling conventions used in
        # coordinator.py — some call sites `await hass.async_add_executor_job(...)`
        # (needs an awaitable Future), others (observations.abandon, sync, fire-and-
        # forget) call it with no running loop at all. asyncio.get_running_loop()
        # tells us which context we are in; Python 3.14 removed the implicit event
        # loop, so this cannot unconditionally use get_event_loop().
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return fn(*args)
        fut = loop.create_future()
        fut.set_result(fn(*args))
        return fut

    hass.async_add_executor_job = _exec_job

    climate_state = MagicMock()
    climate_state.state = "idle"
    # Issue #1035: the real _current_sample reads the indoor temp via the
    # shared resolver, which needs a valid current_temperature on the climate entity.
    climate_state.attributes = {"hvac_action": "idle", "current_temperature": indoor_temp}
    weather_state = MagicMock()
    weather_state.attributes = {"temperature": outdoor_temp}

    def _states_get(entity_id: str):
        if "climate" in entity_id:
            return climate_state
        if "weather" in entity_id:
            return weather_state
        return None

    hass.states.get = MagicMock(side_effect=_states_get)
    coord.hass = hass

    coord.config = {
        "climate_entity": "climate.test",
        "weather_entity": "weather.test",
        "comfort_heat": 70,
        "comfort_cool": 75,
        "learning_enabled": learning_enabled,
    }

    # v3 thermal state
    coord.observations._pending = {}
    coord._last_outdoor_temp = outdoor_temp

    # learning stub — return a successful commit by default
    learning = MagicMock()
    learning.set_pending_thermal_event = MagicMock()
    learning.save_state = MagicMock()
    learning._commit_event_from_dict = MagicMock(return_value=({"hvac_mode": "heat"}, None, 0.9))
    # Issue #1512: HVAC rates come from the pooled cycle model (apply_cycle_fit), not from a per-run commit
    learning.apply_cycle_fit = MagicMock(return_value=True)
    # observations.abandon writes to learning._state.rejection_log — must not be None
    learning._state = MagicMock()
    learning._state.rejection_log = {}
    coord.learning = learning

    today_record = MagicMock()
    today_record.thermal_session_count = 0
    coord.day_record.record = today_record

    coord._get_indoor_temp = MagicMock(return_value=indoor_temp)
    coord._async_save_state = AsyncMock()

    for method_name in ("_get_outdoor_temp",):
        if hasattr(ClimateAdvisorCoordinator, method_name):
            method = getattr(ClimateAdvisorCoordinator, method_name)
            setattr(coord, method_name, types.MethodType(method, coord))

    return coord


# ---------------------------------------------------------------------------
# Gap scenario 1 — Cool mode end-to-end commit
# ---------------------------------------------------------------------------


class TestCoolModeEndToEndCommit:
    """Full HVAC cool session produces a committed observation with hvac_mode='cool'."""

    def test_cool_observation_created_on_start(self):
        """observations.start_hvac('cool') creates hvac_cool entry in _pending."""
        coord = _make_v3_coord()
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("cool"))
        assert OBS_TYPE_HVAC_COOL in coord.observations._pending
        obs = coord.observations._pending[OBS_TYPE_HVAC_COOL]
        assert obs["hvac_mode"] == "cool"
        assert obs["session_mode"] == "cool"

    def test_cool_off_edge_removes_the_pending_observation_only(self):
        """A cool run's off edge no longer commits a per-run rate (old: record_hvac_run got the off-edge reading).

        The pooled cycle model learns cooling from the recorded cycle (tests/test_cycle_wiring_1512.py); the off
        edge only tidies the pending observation, mirror of heating."""
        coord = _make_v3_coord(indoor_temp=70.0)
        dt_mock_start = _make_dt_mock(datetime(2026, 4, 19, 12, 0, 0, tzinfo=UTC))
        dt_mock_end = _make_dt_mock(datetime(2026, 4, 19, 12, 20, 0, tzinfo=UTC))
        with patch_zone_clock(dt_mock_start):
            asyncio.run(coord.observations.start_hvac("cool"))
        with patch_zone_clock(dt_mock_end):
            coord.observations.end_hvac(OBS_TYPE_HVAC_COOL)
        coord.learning.apply_cycle_fit.assert_not_called()
        assert OBS_TYPE_HVAC_COOL not in coord.observations._pending

    def test_obs_has_no_pre_or_post_heat_samples(self):
        coord = _make_v3_coord()
        with patch_zone_clock(_make_dt_mock()):
            asyncio.run(coord.observations.start_hvac("heat"))
        obs = coord.observations._pending[OBS_TYPE_HVAC_HEAT]
        assert "pre_heat_samples" not in obs
        assert "post_heat_samples" not in obs
        assert obs["_phase"] == "active"
        assert len(obs["active_samples"]) == 1


# ---------------------------------------------------------------------------
# Gap scenario 4 — Session count tracking
# ---------------------------------------------------------------------------


class TestSessionCountTracking:
    """The off edge no longer counts a session: the cycle path counts eligible cycles (Issue #1512)."""

    def test_off_edge_does_not_count_or_record_a_rejection(self):
        """Old: a committed run incremented thermal_session_count and a rejected one logged a code at the off edge."""
        for mode, obs_type in (("heat", OBS_TYPE_HVAC_HEAT), ("cool", OBS_TYPE_HVAC_COOL)):
            coord = _make_v3_coord()
            coord.observations._rejection_log = {}
            with patch_zone_clock(_make_dt_mock()):
                asyncio.run(coord.observations.start_hvac(mode))
                coord.observations.end_hvac(obs_type)
            assert coord.day_record.record.thermal_session_count == 0
            assert coord.observations._rejection_log == {}
            assert obs_type not in coord.observations._pending


# ---------------------------------------------------------------------------
# Gap scenario 5 — Mid-session mode switch
# ---------------------------------------------------------------------------


class TestMidSessionModeSwitch:
    """Heat→cool switch: hvac_heat is abandoned, hvac_cool is created."""

    def test_heat_key_absent_after_explicit_abandon(self):
        """After observations.abandon('hvac_heat', ...), the key is gone."""
        coord = _make_v3_coord()
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("heat"))
        assert OBS_TYPE_HVAC_HEAT in coord.observations._pending

        with patch_zone_clock(dt_mock):
            coord.observations.abandon(OBS_TYPE_HVAC_HEAT, "heat_cool mode switch mid-session")

        assert OBS_TYPE_HVAC_HEAT not in coord.observations._pending

    def test_cool_key_present_after_start(self):
        """After abandoning heat and starting cool, hvac_cool is the only HVAC key."""
        coord = _make_v3_coord()
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("heat"))
            coord.observations.abandon(OBS_TYPE_HVAC_HEAT, "heat_cool mode switch mid-session")
            asyncio.run(coord.observations.start_hvac("cool"))

        assert OBS_TYPE_HVAC_HEAT not in coord.observations._pending
        assert OBS_TYPE_HVAC_COOL in coord.observations._pending

    def test_cool_obs_has_correct_mode_after_switch(self):
        """The new hvac_cool observation carries hvac_mode='cool'."""
        coord = _make_v3_coord()
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("heat"))
            coord.observations.abandon(OBS_TYPE_HVAC_HEAT, "heat_cool mode switch mid-session")
            asyncio.run(coord.observations.start_hvac("cool"))

        obs = coord.observations._pending[OBS_TYPE_HVAC_COOL]
        assert obs["hvac_mode"] == "cool"
        assert obs["session_mode"] == "cool"

    def test_start_cool_does_not_discard_active_heat(self):
        """Starting cool with heat already active: both HVAC types can co-exist.

        The implementation only abandons the *same* obs_type when a new session
        starts (e.g., starting cool abandons an existing cool, not an existing heat).
        Heat and cool observations are independent and run concurrently.
        """
        coord = _make_v3_coord()
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("heat"))
            assert OBS_TYPE_HVAC_HEAT in coord.observations._pending
            asyncio.run(coord.observations.start_hvac("cool"))

        # Both HVAC obs-types should be present — they do not contaminate each other
        assert OBS_TYPE_HVAC_HEAT in coord.observations._pending
        assert OBS_TYPE_HVAC_COOL in coord.observations._pending


# ---------------------------------------------------------------------------
# Gap scenario 6 — Learning-disabled short-circuit
# ---------------------------------------------------------------------------


class TestLearningDisabledShortCircuit:
    """When learning_enabled=False, observations.start_hvac is a no-op."""

    def test_no_observation_created_when_disabled(self):
        """learning_enabled=False → _pending stays empty after start."""
        coord = _make_v3_coord(learning_enabled=False)
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("heat"))
        assert OBS_TYPE_HVAC_HEAT not in coord.observations._pending
        assert coord.observations._pending == {}

    def test_no_observation_created_for_cool_when_disabled(self):
        """Same short-circuit applies to cool mode."""
        coord = _make_v3_coord(learning_enabled=False)
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("cool"))
        assert OBS_TYPE_HVAC_COOL not in coord.observations._pending
        assert coord.observations._pending == {}

    def test_learning_save_not_called_when_disabled(self):
        """No save_state call when learning is disabled (skip path is clean)."""
        coord = _make_v3_coord(learning_enabled=False)
        dt_mock = _make_dt_mock()
        with patch_zone_clock(dt_mock):
            asyncio.run(coord.observations.start_hvac("heat"))
        coord.learning.save_state.assert_not_called()
