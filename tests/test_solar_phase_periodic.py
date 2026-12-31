"""Tests for periodic daily solar phase re-fit (Issue #310).

Verifies that fit_solar_phase(backfill=False) is called once per
calendar day after the one-shot startup backfill (_solar_phase_backfill=True),
and that _last_solar_phase_fit_date is correctly persisted and restored.

Gate tests call the real daily_solar_fit() production method
via types.MethodType — so a regression in the gate logic would cause real failures.
Persistence tests call the real _build_state_dict() production method.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

# ── HA module stubs ──────────────────────────────────────────────────────────
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import history_fits_live  # noqa: E402
from custom_components.climate_advisor.history_fits_live import HistoryFitsLive  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_coordinator_class():
    mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    return mod.ClimateAdvisorCoordinator


def _make_coord_stub():
    """The part with its fits replaced, on a coordinator stand-in."""
    stub = HistoryFitsLive(MagicMock())
    stub.fit_solar_phase = MagicMock()
    stub.fit_solar_phase_ac = MagicMock()
    stub._solar_phase_backfill = True
    stub._last_solar_phase_fit_date = None
    stub.host._c.learning_pause.fits_blocked.return_value = False  # Issue #1545: learning is not paused
    return stub


def _call_maybe_periodic(stub, fixed_now: datetime):
    with patch.object(history_fits_live, "dt_util") as mock_dt:
        mock_dt.now.return_value = fixed_now
        fixed_now.date.return_value = fixed_now.date() if not isinstance(fixed_now, MagicMock) else date(2026, 6, 13)
        stub.daily_solar_fit()


# ---------------------------------------------------------------------------
# Gate tests — call the REAL daily_solar_fit production method
# ---------------------------------------------------------------------------


class TestSolarPhasePeriodicRefit:
    """Periodic daily re-fit gate logic — exercises real production code."""

    def test_solar_phase_refit_called_on_new_day(self):
        """When _last_solar_phase_fit_date is yesterday, the periodic refit must fire."""
        stub = _make_coord_stub()
        stub._last_solar_phase_fit_date = date(2026, 6, 12)  # yesterday

        with patch.object(history_fits_live, "dt_util") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2026, 6, 13)
            stub.daily_solar_fit()

        stub.fit_solar_phase.assert_called_once_with(backfill=False)

    def test_solar_phase_refit_called_when_date_is_none(self):
        """When _last_solar_phase_fit_date is None (first periodic run), refit must fire."""
        stub = _make_coord_stub()
        stub._last_solar_phase_fit_date = None

        with patch.object(history_fits_live, "dt_util") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2026, 6, 13)
            stub.daily_solar_fit()

        stub.fit_solar_phase.assert_called_once_with(backfill=False)

    def test_solar_phase_refit_not_called_same_day(self):
        """When _last_solar_phase_fit_date is already today, the refit must NOT fire."""
        stub = _make_coord_stub()
        stub._last_solar_phase_fit_date = date(2026, 6, 13)  # today

        with patch.object(history_fits_live, "dt_util") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2026, 6, 13)
            stub.daily_solar_fit()

        stub.fit_solar_phase.assert_not_called()

    def test_solar_phase_refit_skipped_when_backfill_not_done(self):
        """When _solar_phase_backfill=False, periodic must not run."""
        stub = _make_coord_stub()
        stub._solar_phase_backfill = False
        stub._last_solar_phase_fit_date = None

        with patch.object(history_fits_live, "dt_util") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2026, 6, 13)
            stub.daily_solar_fit()

        stub.fit_solar_phase.assert_not_called()

    def test_solar_phase_fit_date_updated_after_refit(self):
        """After the periodic refit fires, _last_solar_phase_fit_date must be today."""
        stub = _make_coord_stub()
        stub._last_solar_phase_fit_date = date(2026, 6, 12)  # yesterday

        with patch.object(history_fits_live, "dt_util") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2026, 6, 13)
            stub.daily_solar_fit()

        assert stub._last_solar_phase_fit_date == date(2026, 6, 13), (
            f"Expected date updated to 2026-06-13, got {stub._last_solar_phase_fit_date!r}"
        )


# ---------------------------------------------------------------------------
# State persistence / restore — call real _build_state_dict production method
# ---------------------------------------------------------------------------


_PATCH_DT_NOW = "custom_components.climate_advisor.coordinator.dt_util.now"
_STABLE_NOW = datetime(2026, 6, 13, 10, 0, 0)
_STABLE_DATE_STR = "2026-06-13"


class _Zone(MagicMock):
    ZONE_PARTS = ("history_fits",)


def _make_build_state_stub(mod, fit_date):
    """Minimal stub sufficient for _build_state_dict to run."""
    coord = _Zone(spec=mod.ClimateAdvisorCoordinator)
    coord.history_fits = HistoryFitsLive(coord)
    coord.history_fits._solar_phase_backfill = True
    coord.history_fits._solar_phase_ac_backfill = False  # Issue #312
    coord.history_fits._last_solar_phase_fit_date = fit_date
    coord._current_classification = None
    coord.day_record.record = None
    coord.briefing._sent_today = False
    coord.briefing._full = ""
    coord.briefing._short = ""
    coord.briefing._day_type = None
    coord._automation_enabled = True
    coord._occupancy_mode = "home"
    coord.occupancy.away_since = None
    coord.ai_client = None
    coord.predictions.pred_archive = {}
    coord.history_fits._passive_k_backfilled = True
    coord.history_fits._vent_window_k_backfilled = True
    coord.history_fits._vent_fan_k_backfilled = True
    coord.history_fits._passive_k_backfill_v2 = True
    coord.history_fits._vent_window_k_backfill_v2 = True
    coord.history_fits._vent_fan_k_backfill_v2 = True
    coord._event_log = []
    coord._outdoor_temp_history = []
    coord._indoor_temp_history = []
    coord.automation_engine = MagicMock()
    coord.automation_engine.get_serializable_state.return_value = {}
    return coord


def _make_restore_coord_stub():
    """Minimal stub for async_restore_state tests (mirrors test_grace_restart_behavior pattern)."""
    mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    ClimateAdvisorCoordinator = mod.ClimateAdvisorCoordinator

    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()

    def _consume_coroutine(coro):
        coro.close()

    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.hass = hass
    coord.config = {"climate_entity": "climate.test", "comfort_heat": 70, "comfort_cool": 75}

    ae = MagicMock()
    ae._natural_vent_active = False
    ae.fan_owner.override_active = False
    coord.automation_engine = ae

    coord.observations._rejection_log = {}
    coord._current_classification = None
    coord._outdoor_temp_history = []
    coord._indoor_temp_history = []
    coord.day_record.record = None
    coord.briefing._sent_today = False
    coord.briefing._full = ""
    coord.briefing._short = ""
    coord.briefing._day_type = None
    coord._automation_enabled = True
    coord._occupancy_mode = "home"
    coord.occupancy.away_since = None
    coord.predictions.pred_archive = {}
    coord.ai_client = None
    coord._event_log = []
    coord.history_fits._passive_k_backfilled = False
    coord.history_fits._vent_window_k_backfilled = False
    coord.history_fits._vent_fan_k_backfilled = False
    coord.history_fits._passive_k_backfill_v2 = False
    coord.history_fits._vent_window_k_backfill_v2 = False
    coord.history_fits._vent_fan_k_backfill_v2 = False
    coord.history_fits._solar_phase_backfill = False
    coord.history_fits._last_solar_phase_fit_date = None

    coord._async_save_state = AsyncMock()
    coord._set_occupancy_mode = MagicMock()
    coord._emit_event = MagicMock()

    learning_mock = MagicMock()
    learning_mock._state = MagicMock()
    learning_mock._state.rejection_log = {}
    coord.learning = learning_mock
    coord._state_persistence = MagicMock()

    # Issue #543: async_restore_state() now also loads chart_log via the executor.
    coord.chart.log = MagicMock()

    coord.async_restore_state = types.MethodType(ClimateAdvisorCoordinator.async_restore_state, coord)
    return coord


def _run_restore_with_state_data(state_data: dict) -> object:
    """Run async_restore_state on a stub with given persisted state dict. Returns the coord.

    Patch dt_util.now directly (not the whole dt_util object) so strftime() and .date()
    work correctly — the same-day date comparison at line ~489 of coordinator.py requires
    a real datetime, not a MagicMock.  The state_data must also include "date" matching
    today_str so the coordinator does not early-return.
    """
    coord = _make_restore_coord_stub()
    # Ensure the persisted state looks like a same-day save so restore runs fully
    merged = {"date": _STABLE_DATE_STR, **state_data}

    async def _fake_executor(fn, *args):
        # Issue #812: async_restore_state() routes executor offload through
        # coordinator._executor_job(), which wraps the target with
        # log_capture.bind_zone_for_executor() — unwrap via __wrapped__
        # (set by functools.wraps) to keep this identity check working.
        if getattr(fn, "__wrapped__", fn) is coord._state_persistence.load:
            return merged
        return None

    with (
        patch(_PATCH_DT_NOW, return_value=_STABLE_NOW),
        patch.object(coord.hass, "async_add_executor_job", new=_fake_executor),
    ):
        asyncio.run(coord.async_restore_state())
    return coord


class TestSolarPhasePeriodicPersistence:
    """_last_solar_phase_fit_date must survive HA restarts via state save/restore."""

    def test_last_solar_phase_fit_date_persisted_integration(self):
        """_build_state_dict() must include 'last_solar_phase_fit_date' = ISO string."""
        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        coord = _make_build_state_stub(mod, date(2026, 6, 13))

        with patch.object(mod, "dt_util") as mock_dt:
            _fake_now = MagicMock()
            _fake_now.strftime.return_value = "2026-06-13"
            _fake_now.isoformat.return_value = "2026-06-13T10:00:00+00:00"
            mock_dt.now.return_value = _fake_now
            result = mod.ClimateAdvisorCoordinator._build_state_dict(coord)

        assert "last_solar_phase_fit_date" in result, (
            f"Key missing from _build_state_dict(). Keys: {sorted(result.keys())}"
        )
        assert result["last_solar_phase_fit_date"] == "2026-06-13", (
            f"Expected '2026-06-13', got {result['last_solar_phase_fit_date']!r}"
        )

    def test_last_solar_phase_fit_date_persisted_none(self):
        """When _last_solar_phase_fit_date is None, _build_state_dict must store None."""
        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        coord = _make_build_state_stub(mod, None)

        with patch.object(mod, "dt_util") as mock_dt:
            _fake_now = MagicMock()
            _fake_now.strftime.return_value = "2026-06-13"
            _fake_now.isoformat.return_value = "2026-06-13T10:00:00+00:00"
            mock_dt.now.return_value = _fake_now
            result = mod.ClimateAdvisorCoordinator._build_state_dict(coord)

        assert result.get("last_solar_phase_fit_date") is None, (
            f"Expected None, got {result.get('last_solar_phase_fit_date')!r}"
        )

    def test_last_solar_phase_fit_date_restored(self):
        """async_restore_state must parse 'last_solar_phase_fit_date' into a date object."""
        coord = _run_restore_with_state_data({"last_solar_phase_fit_date": "2026-06-13"})
        assert coord.history_fits._last_solar_phase_fit_date == date(2026, 6, 13), (
            f"Expected date(2026, 6, 13), got {coord.history_fits._last_solar_phase_fit_date!r}"
        )

    def test_last_solar_phase_fit_date_restored_none(self):
        """When key is absent from state, async_restore_state must set _last_solar_phase_fit_date=None."""
        coord = _run_restore_with_state_data({})  # key absent
        assert coord.history_fits._last_solar_phase_fit_date is None, (
            f"Expected None for absent key, got {coord.history_fits._last_solar_phase_fit_date!r}"
        )
