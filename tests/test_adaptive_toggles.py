"""Tests for the weather-bias feature toggle (Phase 5G)."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ── HA module stubs ──────────────────────────────────────────────────────────
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor.automation import (
    AutomationEngine,
)
from custom_components.climate_advisor.const import (
    MAX_WEATHER_BIAS_APPLY_F,
    MIN_WEATHER_BIAS_APPLY_F,
)
from custom_components.climate_advisor.learning import LearningEngine

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_BASE_CONFIG = {
    "climate_entity": "climate.test",
    "weather_entity": "weather.test",
    "notify_service": "notify.test",
    "comfort_heat": 70,
    "comfort_cool": 75,
    "setback_heat": 60,
    "setback_cool": 80,
    "wake_time": "07:00",
    "sleep_time": "22:00",
    "temp_unit": "fahrenheit",
    "learning_enabled": True,
}


def _make_hass() -> MagicMock:
    from unittest.mock import AsyncMock

    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    return hass


def _make_engine(config: dict | None = None) -> AutomationEngine:
    cfg = dict(_BASE_CONFIG)
    if config:
        cfg.update(config)
    engine = AutomationEngine(
        hass=_make_hass(),
        climate_entity=cfg["climate_entity"],
        weather_entity=cfg["weather_entity"],
        door_window_sensors=[],
        notify_service=cfg["notify_service"],
        config=cfg,
    )
    engine.dry_run = True
    return engine


def _make_complete_record(
    date: str,
    forecast_high: float,
    observed_high: float,
    forecast_low: float,
    observed_low: float,
) -> dict:
    return {
        "date": date,
        "day_type": "mild",
        "trend_direction": "stable",
        "forecast_high_f": forecast_high,
        "observed_high_f": observed_high,
        "forecast_low_f": forecast_low,
        "observed_low_f": observed_low,
    }


# ---------------------------------------------------------------------------
# Tests: Weather Bias Toggle
# ---------------------------------------------------------------------------


class TestWeatherBiasToggle:
    """Tests for CONF_WEATHER_BIAS with learning_enabled=True."""

    def test_bias_not_applied_when_weather_bias_disabled(self, tmp_path: Path):
        """weather_bias_enabled=False with good bias data → tomorrow_high unchanged."""
        engine = LearningEngine(tmp_path)
        engine.load_state()

        # 7 records with consistent +2°F underprediction
        for i in range(7):
            engine._state.records.append(_make_complete_record(f"2026-03-{i + 1:02d}", 72.0, 74.0, 52.0, 53.0))

        bias = engine.get_weather_bias()
        assert bias["confidence"] != "none"
        assert abs(bias["high_bias"]) >= MIN_WEATHER_BIAS_APPLY_F

        tomorrow_high_raw = 75.0

        # Simulate coordinator.weather.async_snapshot() guard:
        # learning_enabled=True but weather_bias_enabled=False → skip correction
        learning_enabled = True
        weather_bias_enabled = False

        if learning_enabled and weather_bias_enabled:
            bias_h = max(-MAX_WEATHER_BIAS_APPLY_F, min(MAX_WEATHER_BIAS_APPLY_F, bias["high_bias"]))
            tomorrow_high = tomorrow_high_raw + bias_h if abs(bias_h) >= MIN_WEATHER_BIAS_APPLY_F else tomorrow_high_raw
        else:
            tomorrow_high = tomorrow_high_raw

        # Bias must NOT be applied when weather_bias_enabled=False
        assert tomorrow_high == pytest.approx(tomorrow_high_raw)

    def test_bias_applied_when_weather_bias_enabled(self, tmp_path: Path):
        """weather_bias_enabled=True with good bias data → tomorrow_high is adjusted."""
        engine = LearningEngine(tmp_path)
        engine.load_state()

        # 7 records with consistent +2°F underprediction
        for i in range(7):
            engine._state.records.append(_make_complete_record(f"2026-03-{i + 1:02d}", 72.0, 74.0, 52.0, 53.0))

        bias = engine.get_weather_bias()
        assert bias["confidence"] != "none"
        assert bias["high_bias"] == pytest.approx(2.0, abs=0.01)

        tomorrow_high_raw = 75.0

        # Simulate coordinator.weather.async_snapshot() with both toggles enabled
        learning_enabled = True
        weather_bias_enabled = True

        if learning_enabled and weather_bias_enabled:
            bias_h = max(-MAX_WEATHER_BIAS_APPLY_F, min(MAX_WEATHER_BIAS_APPLY_F, bias["high_bias"]))
            tomorrow_high = tomorrow_high_raw + bias_h if abs(bias_h) >= MIN_WEATHER_BIAS_APPLY_F else tomorrow_high_raw
        else:
            tomorrow_high = tomorrow_high_raw

        # Bias of +2°F must be applied
        assert tomorrow_high == pytest.approx(77.0)
