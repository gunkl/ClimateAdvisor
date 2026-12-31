"""Issue #1914 (part A): mechanical ventilation (ERV / HRV) as an input.

Occupant view: with a ventilator named in the zone's settings, its hours stay out of the closed-house rate, Climate
Advisor learns a heat-recovery rate (``k_vent_mech``) and an outdoor-air rate (``k_vent_bypass``) of its own, records
the ventilator on every chart row (``vent_on`` / ``vent_bypass``) and forecasts with those rates. It never commands
the ventilator.

Issue #1982: every clock time here is on the household's clock (Home Assistant's zone, ``_TZ``): the usual pattern
and the planned periods are the home's local hours, so the tests hold in every zone of the matrix (Kolkata's
half-hour offset included).
"""

from __future__ import annotations

import asyncio
import importlib
import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.climate_advisor import chart_data

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.climate_advisor import ventilation as vent  # noqa: E402
from custom_components.climate_advisor.chart_log import ChartStateLog  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    CONFIG_METADATA,
    OBS_TYPE_PASSIVE_DECAY,
    OBS_TYPE_VENT_BYPASS_DECAY,
    OBS_TYPE_VENT_MECH_DECAY,
    REJECT_STRETCH_ENDED,
    THERMAL_OBS_CAP,
    THERMAL_OBS_KIND_CAPS,
)
from custom_components.climate_advisor.entity_health import ENTITY_HEALTH_REGISTRY  # noqa: E402
from custom_components.climate_advisor.indoor_prediction import _build_predicted_indoor_future  # noqa: E402
from custom_components.climate_advisor.indoor_temp import IndoorTempReading  # noqa: E402
from custom_components.climate_advisor.learning import LearningEngine  # noqa: E402
from tests.helpers.multi_patch import patch_zone_clock  # noqa: E402
from tests.test_config_flow import FULL_CONFIG, _make_options_flow  # noqa: E402

VENT = "switch.erv"
BYPASS = "binary_sensor.erv_bypass"
LEVEL = "input_number.erv_speed"
VENT_KEYS = ("ventilation_entity", "ventilation_outdoor_air_entity", "ventilation_level_entity")
pytestmark = pytest.mark.tz_sensitive

_TZ = dt_util.DEFAULT_TIME_ZONE  # the household's zone for this run (Issue #1982)
_NOW = datetime(2026, 12, 10, 12, 0, tzinfo=_TZ)


def _coord_cls():
    return importlib.import_module("custom_components.climate_advisor.coordinator").ClimateAdvisorCoordinator


def _getter(states: dict[str, str]):
    return lambda entity_id: SimpleNamespace(state=states[entity_id]) if entity_id in states else None


def _cfg(**kw):
    cfg = {}
    if kw.get("vent", True):
        cfg["ventilation_entity"] = VENT
    if kw.get("bypass"):
        cfg["ventilation_outdoor_air_entity"] = BYPASS
    if kw.get("level"):
        cfg["ventilation_level_entity"] = LEVEL
    return cfg


# ---------------------------------------------------------------------------
# The reading: (heat recovery, outdoor air)
# ---------------------------------------------------------------------------


class TestFractions:
    @pytest.mark.parametrize(
        ("cfg", "states", "expected"),
        [
            (_cfg(), {VENT: "on"}, (1.0, 0.0)),
            (_cfg(), {VENT: "off"}, (0.0, 0.0)),
            (_cfg(), {VENT: "unavailable"}, (0.0, 0.0)),
            (_cfg(), {}, (0.0, 0.0)),  # missing entity
            (_cfg(bypass=True), {VENT: "on", BYPASS: "on"}, (0.0, 1.0)),  # bypass on: outdoor air, no recovery
            (_cfg(bypass=True), {VENT: "on", BYPASS: "unknown"}, (1.0, 0.0)),
            (_cfg(vent=False, bypass=True), {BYPASS: "on"}, (0.0, 1.0)),  # counts with no ventilator entity
            (_cfg(level=True), {VENT: "on", LEVEL: "40"}, (0.4, 0.0)),
            (_cfg(bypass=True, level=True), {VENT: "on", BYPASS: "on", LEVEL: "55"}, (0.0, 0.55)),
            (_cfg(level=True), {VENT: "on", LEVEL: "unavailable"}, (1.0, 0.0)),  # unreadable level = full
            (_cfg(level=True), {VENT: "on", LEVEL: "250"}, (1.0, 0.0)),  # clamped
            (_cfg(level=True), {VENT: "off", LEVEL: "60"}, (0.0, 0.0)),
            ({}, {VENT: "on"}, (0.0, 0.0)),  # not configured
        ],
    )
    def test_fractions(self, cfg, states, expected):
        assert vent.ventilation_fractions(_getter(states), cfg) == pytest.approx(expected)

    def test_coordinator_helper_reads_the_zone_entities(self):
        coord = object.__new__(_coord_cls())
        coord.config = _cfg(bypass=True, level=True)
        coord.hass = SimpleNamespace(states=SimpleNamespace(get=_getter({VENT: "on", LEVEL: "50"})))
        assert coord.outdoor_air.ventilation_fractions(_NOW) == pytest.approx((0.5, 0.0))
        coord.hass = SimpleNamespace(states=SimpleNamespace(get=_getter({VENT: "on", BYPASS: "on"})))
        assert coord.outdoor_air.ventilation_fractions(_NOW) == pytest.approx((0.0, 1.0))

    def test_configured_needs_a_switch_entity(self):
        assert vent.ventilation_configured(_cfg())
        assert vent.ventilation_configured(_cfg(vent=False, bypass=True))
        assert not vent.ventilation_configured({"ventilation_level_entity": LEVEL})
        assert not vent.ventilation_configured({})
        assert not vent.ventilation_configured(MagicMock())


# ---------------------------------------------------------------------------
# Chart log columns: only when configured
# ---------------------------------------------------------------------------


class TestChartColumns:
    def _coord(self, cfg, states):
        coord = object.__new__(_coord_cls())
        coord.config = cfg
        coord.hass = SimpleNamespace(states=SimpleNamespace(get=_getter(states)))
        coord._occupancy_mode = None
        coord.automation_engine = None
        coord.chart._row_hold = lambda: {}
        coord.chart._windows_planned = lambda: {}
        coord.chart.humidity = lambda **_kw: {}
        coord.readings.indoor_reading = lambda: IndoorTempReading(70.0, None, 70.0)
        return coord

    def test_row_context_carries_the_columns_only_when_configured(self):
        ctx = self._coord(_cfg(bypass=True), {VENT: "on"}).chart.row_context()
        assert ctx["vent_on"] == 1.0 and ctx["vent_bypass"] == 0.0
        ctx = self._coord({}, {VENT: "on"}).chart.row_context()
        assert "vent_on" not in ctx and "vent_bypass" not in ctx

    def test_chart_log_writes_them_only_when_given(self, tmp_path: Path):
        log = ChartStateLog(tmp_path)
        log.append(hvac="idle", fan=False, indoor=70.0, outdoor=50.0, vent_on=0.5, vent_bypass=0.0)
        log.append(hvac="idle", fan=False, indoor=70.0, outdoor=50.0)
        assert log._entries[0]["vent_on"] == 0.5 and log._entries[0]["vent_bypass"] == 0.0
        assert "vent_on" not in log._entries[1] and "vent_bypass" not in log._entries[1]

    def test_stripped_from_the_chart_payload(self):
        importlib.import_module("custom_components.climate_advisor.coordinator")
        assert {"vent_on", "vent_bypass"} <= set(chart_data.CHART_LOG_STATE_LOG_STRIPPED_KEYS)


# ---------------------------------------------------------------------------
# Chart-log learning: passive windows exclude ventilation (+ tail); the ventilator's own fits
# ---------------------------------------------------------------------------


def _night(k: float, *, vent_rows: tuple[int, int] = (0, 0), bypass=False, start_h=0, hours=7.0, step=15):
    """A closed-house night, windows shut, HVAC idle: rows every ``step`` minutes, ventilator on in rows [a, b)."""
    t0 = datetime(2026, 12, 9, start_h, 0, tzinfo=_TZ)
    rows = []
    t_in, t_out = 70.0, 40.0
    n = int(hours * 60 / step) + 1
    for i in range(n):
        ts = t0 + timedelta(minutes=i * step)
        indoor = t_out + (t_in - t_out) * math.exp(k * i * step / 60.0)
        row = {
            "ts": ts.isoformat(),
            "indoor": round(indoor, 3),
            "outdoor": t_out,
            "hvac": "idle",
            "windows_open": False,
            "fan": False,
            "fan_running": False,
        }
        on = vent_rows[0] <= i < vent_rows[1]
        row["vent_on"] = 0.0 if bypass else (1.0 if on else 0.0)
        row["vent_bypass"] = (1.0 if on else 0.0) if bypass else 0.0
        rows.append(row)
    return rows


def _fit_coord(entries):
    coord = object.__new__(_coord_cls())
    coord.chart.log = SimpleNamespace(_entries=entries)
    coord.learning = MagicMock()
    coord.learning.record_thermal_observation = MagicMock(return_value=True)
    return coord


def _dt(now):
    m = MagicMock()
    m.now.return_value = now
    m.as_local.side_effect = lambda x: x
    m.parse_datetime.side_effect = lambda s: datetime.fromisoformat(s) if s else None
    return m


class TestPassiveWindowsExcludeVentilation:
    def test_ventilation_rows_and_their_tail_are_not_passive(self):
        # 00:00-07:00, ventilator on 02:00-02:45 (rows 8..11); its 60-minute tail runs to 03:45
        rows = _night(-0.03, vent_rows=(8, 12))
        coord = _fit_coord(rows)
        with patch_zone_clock(_dt(datetime(2026, 12, 9, 12, tzinfo=_TZ))):
            windows = coord.history_fits._extract_passive_windows(rows, 30)
        used = {r["ts"] for w in windows for r in w}
        lo, hi = datetime(2026, 12, 9, 2, tzinfo=_TZ), datetime(2026, 12, 9, 3, 45, tzinfo=_TZ)
        assert used, "the quiet hours after the tail still make a passive window"
        assert not any(lo <= datetime.fromisoformat(t) < hi for t in used)
        assert hi.isoformat() in used  # the house is settled again 60 minutes after the last ventilator row

    def test_no_ventilation_is_one_window_as_before(self):
        rows = _night(-0.03)
        for r in rows:
            del r["vent_on"], r["vent_bypass"]  # an older row: unknown, read as not running
        coord = _fit_coord(rows)
        with patch_zone_clock(_dt(datetime(2026, 12, 9, 12, tzinfo=_TZ))):
            windows = coord.history_fits._extract_passive_windows(rows, 30)
        assert len(windows) == 1 and len(windows[0]) == len(rows)


class TestVentilatorFits:
    @pytest.mark.parametrize(
        ("kind", "bypass", "mode"),
        [(vent.KIND_RECOVERY, False, "vent_mech"), (vent.KIND_OUTDOOR_AIR, True, "vent_bypass")],
    )
    def test_fit_commits_its_own_kind(self, kind, bypass, mode):
        rows = _night(-0.12, vent_rows=(0, 10**6), bypass=bypass)
        coord = _fit_coord(rows)
        with patch_zone_clock(_dt(datetime(2026, 12, 9, 12, tzinfo=_TZ))):
            assert coord.history_fits._extract_passive_windows(rows, 30) == []  # never a passive window
            coord.history_fits.fit_ventilator(kind, backfill=True)
        obs = coord.learning.record_thermal_observation.call_args[0][0]
        assert obs["hvac_mode"] == mode
        assert obs["k_passive"] == pytest.approx(-0.12, abs=0.02)

    def test_recovery_fit_ignores_bypass_rows(self):
        rows = _night(-0.12, vent_rows=(0, 10**6), bypass=True)
        coord = _fit_coord(rows)
        with patch_zone_clock(_dt(datetime(2026, 12, 9, 12, tzinfo=_TZ))):
            coord.history_fits.fit_ventilator(vent.KIND_RECOVERY, backfill=True)
        coord.learning.record_thermal_observation.assert_not_called()


class TestLearningCommit:
    _DT_L = "custom_components.climate_advisor.learning.dt_util"

    def _engine(self, tmp_path):
        e = LearningEngine(tmp_path)
        e.load_state()
        return e

    def test_ventilator_fits_write_their_own_rates_never_k_passive(self, tmp_path):
        e = self._engine(tmp_path)
        base = {"date": "2026-12-09", "confidence_grade": "low", "source": "endpoint"}
        assert e.record_thermal_observation({**base, "hvac_mode": "vent_mech", "k_passive": -0.09, "window_start": "a"})
        assert e.record_thermal_observation(
            {**base, "hvac_mode": "vent_bypass", "k_passive": -0.25, "window_start": "b"}
        )
        model = e.get_thermal_model()
        assert model["k_vent_mech"] == pytest.approx(-0.09)
        assert model["k_vent_bypass"] == pytest.approx(-0.25)
        assert model["k_passive"] is None
        assert model["observation_count_vent_mech"] == 1 and model["observation_count_vent_bypass"] == 1
        status = e.get_engine_status()
        assert status["k_vent_mech"]["active"] and status["k_vent_bypass"]["value"] == pytest.approx(-0.25)

    def test_live_ols_commit_routes_bypass(self, tmp_path):
        e = self._engine(tmp_path)
        samples = [
            {
                "timestamp": (_NOW + timedelta(minutes=10 * i)).isoformat(),
                "elapsed_minutes": 10.0 * i,
                "indoor_temp_f": 40.0 + 30.0 * math.exp(-0.2 * i / 6.0),
                "outdoor_temp_f": 40.0,
                "solar_factor": 0.0,
            }
            for i in range(30)
        ]
        with patch(self._DT_L, _dt(_NOW)):
            obs, reject, _ = e._commit_event_from_dict(
                {"obs_id": "x", "samples": samples}, "low", OBS_TYPE_VENT_BYPASS_DECAY
            )
        assert reject is None and obs["hvac_mode"] == "vent_bypass"
        cache = e._state.thermal_model_cache
        assert cache.get("k_vent_mech") is None
        # the same sign as k_vent_window (and v4's export): the total rate toward outdoor, negative
        assert cache["k_vent_bypass"] == pytest.approx(-0.2, abs=0.05)

    def test_retention_shares(self):
        assert THERMAL_OBS_KIND_CAPS["vent_mech"] and THERMAL_OBS_KIND_CAPS["vent_bypass"]
        assert sum(THERMAL_OBS_KIND_CAPS.values()) == THERMAL_OBS_CAP


# ---------------------------------------------------------------------------
# Live triggers
# ---------------------------------------------------------------------------


def _live_coord(states: dict[str, str], cfg: dict | None = None, *, indoor=72.0, outdoor=60.0):
    cls = _coord_cls()
    coord = object.__new__(cls)
    hass = MagicMock()
    hass.async_create_task = MagicMock(side_effect=lambda c: c.close())
    climate = MagicMock()
    climate.state = "heat"
    climate.attributes = {"hvac_action": "idle"}

    def _get(entity_id):
        if entity_id == "climate.test":
            return climate
        return SimpleNamespace(state=states[entity_id]) if entity_id in states else None

    hass.states.get = MagicMock(side_effect=_get)
    coord.hass = hass
    coord.config = {"climate_entity": "climate.test", "learning_enabled": True, **(cfg if cfg is not None else _cfg())}
    ae = MagicMock()
    ae.fan_owner.active = False
    ae._natural_vent_active = False
    coord.automation_engine = ae
    coord.learning = MagicMock()
    coord.observations._pending = {}
    coord._last_outdoor_temp = outdoor
    coord.chart.log = None
    coord.readings.indoor_reading = MagicMock(return_value=IndoorTempReading(indoor, "climate.test", indoor))
    coord.readings.indoor_temp = MagicMock(return_value=indoor)
    coord.openings.any_open = MagicMock(return_value=False)
    coord.fan.physically_running = MagicMock(return_value=False)
    coord._async_save_state = AsyncMock()
    coord.observations._current_sample = lambda elapsed: {
        "timestamp": _NOW.isoformat(),
        "indoor_temp_f": indoor,
        "outdoor_temp_f": outdoor,
        "elapsed_minutes": elapsed,
    }
    return coord


def _sample(coord, now=_NOW):
    m = MagicMock()
    m.now.return_value = now
    m.parse_datetime.side_effect = lambda s: datetime.fromisoformat(s) if s else None
    with patch_zone_clock(m):
        coord.observations.sample()


class TestLiveTriggers:
    def test_running_ventilator_starts_its_own_kind_not_passive(self):
        coord = _live_coord({VENT: "on"})
        _sample(coord)
        assert OBS_TYPE_VENT_MECH_DECAY in coord.observations._pending
        assert OBS_TYPE_PASSIVE_DECAY not in coord.observations._pending
        assert OBS_TYPE_VENT_BYPASS_DECAY not in coord.observations._pending

    def test_bypass_starts_the_outdoor_air_kind(self):
        coord = _live_coord({VENT: "on", BYPASS: "on"}, _cfg(bypass=True))
        _sample(coord)
        assert OBS_TYPE_VENT_BYPASS_DECAY in coord.observations._pending
        assert OBS_TYPE_VENT_MECH_DECAY not in coord.observations._pending
        assert OBS_TYPE_PASSIVE_DECAY not in coord.observations._pending

    def test_passive_waits_out_the_tail(self):
        coord = _live_coord({VENT: "off"})
        coord.observations._mech_vent_last_on = {vent.KIND_RECOVERY: _NOW - timedelta(minutes=30)}
        _sample(coord)
        assert OBS_TYPE_PASSIVE_DECAY not in coord.observations._pending
        _sample(coord, _NOW + timedelta(minutes=31))
        assert OBS_TYPE_PASSIVE_DECAY in coord.observations._pending

    def test_without_a_ventilator_passive_starts_as_before(self):
        coord = _live_coord({VENT: "on"}, {})
        _sample(coord)
        assert OBS_TYPE_PASSIVE_DECAY in coord.observations._pending
        assert OBS_TYPE_VENT_MECH_DECAY not in coord.observations._pending

    def test_passive_stretch_ends_when_the_ventilator_starts(self):
        coord = _live_coord({VENT: "on"})
        coord.observations._pending[OBS_TYPE_PASSIVE_DECAY] = {"status": "monitoring", "samples": []}
        coord.history_fits.fit_passive = MagicMock()
        coord.observations.abandon = MagicMock()
        _sample(coord)
        coord.history_fits.fit_passive.assert_called_once()
        assert coord.observations.abandon.call_args.args[:2] == (OBS_TYPE_PASSIVE_DECAY, "ventilation_started")

    def test_ventilator_stretch_ends_with_a_fit(self):
        coord = _live_coord({VENT: "off"})
        coord.observations._pending[OBS_TYPE_VENT_MECH_DECAY] = {
            "status": "monitoring",
            "samples": [],
            "start_time": (_NOW - timedelta(hours=2)).isoformat(),
        }
        coord.history_fits.fit_ventilator = MagicMock()
        coord.observations.abandon = MagicMock()
        _sample(coord)
        coord.history_fits.fit_ventilator.assert_called_once_with(vent.KIND_RECOVERY, backfill=False)
        call = coord.observations.abandon.call_args
        assert call.args[:2] == (OBS_TYPE_VENT_MECH_DECAY, "ventilation_stopped")
        assert call.kwargs["reason_code"] == REJECT_STRETCH_ENDED


# ---------------------------------------------------------------------------
# Forecast
# ---------------------------------------------------------------------------

_MODEL = {"confidence": "low", "k_passive": -0.03, "k_active_heat": None, "k_active_cool": None}
_PRED_CONFIG = {"comfort_heat": 70, "comfort_cool": 75, "setback_heat": 60, "setback_cool": 80}


def _forecast(model, ventilation):
    entries = [{"datetime": (_NOW + timedelta(hours=i)).isoformat(), "temperature": 65.0} for i in range(1, 6)]
    with patch_zone_clock(_dt(_NOW)):
        out = _build_predicted_indoor_future(
            entries, _PRED_CONFIG, _NOW, current_indoor_temp=72.0, thermal_model=model, ventilation=ventilation
        )
    return {e["ts"]: e["temp"] for e in out}


def _at(h):
    return (_NOW + timedelta(hours=h)).isoformat()


class TestForecast:
    def test_usual_recovery_hours_use_k_vent_mech(self):
        plan = vent.VentilationForecast(recovery_hours=frozenset({13}), current_hour=_NOW)
        base = _forecast(_MODEL, None)
        fast = _forecast({**_MODEL, "k_vent_mech": -0.5}, plan)
        assert fast[_at(1)] == base[_at(1)]  # 12:00-13:00: the hour now, ventilator off now
        assert fast[_at(2)] < base[_at(2)] - 0.5  # 13:00-14:00: usual recovery hour
        drift = base[_at(3)] - base[_at(2)]
        assert fast[_at(3)] - fast[_at(2)] == pytest.approx(drift, abs=0.15)  # 14:00 on: closed house again

    def test_hour_now_follows_the_live_state(self):
        plan = vent.VentilationForecast(current_hour=_NOW, live_recovery=1.0)
        assert _forecast({**_MODEL, "k_vent_mech": -0.5}, plan)[_at(1)] < _forecast(_MODEL, None)[_at(1)] - 0.5

    def test_outdoor_air_hours_use_k_vent_bypass(self):
        plan = vent.VentilationForecast(outdoor_air_hours=frozenset({_NOW + timedelta(hours=1)}), current_hour=_NOW)
        base = _forecast(_MODEL, None)
        fast = _forecast({**_MODEL, "k_vent_bypass": -0.6, "k_vent_mech": -0.1}, plan)
        assert fast[_at(1)] == base[_at(1)] and fast[_at(2)] < base[_at(2)] - 0.5

    def test_not_learned_falls_back_to_k_passive(self):
        plan = vent.VentilationForecast(
            recovery_hours=frozenset(range(24)), outdoor_air_hours=frozenset({_NOW}), current_hour=_NOW
        )
        assert _forecast(_MODEL, plan) == _forecast(_MODEL, None)


class TestUsualPattern:
    def _rows(self, days, on_hours, *, extra=None):
        rows = []
        for d in range(days):
            for h in range(24):
                for m in (0, 30):
                    ts = _NOW - timedelta(days=d + 1) + timedelta(hours=h - 12, minutes=m)
                    on = ts.hour in on_hours or (extra and (d, ts.hour) in extra)
                    rows.append({"ts": ts.isoformat(), "vent_on": 1.0 if on else 0.0})
        return rows

    def test_hours_that_ran_on_most_days(self, frozen_now):
        frozen_now(_NOW)
        rows = self._rows(5, {23, 0}, extra={(0, 5), (1, 5)})  # 05:00 ran on 2 of 5 days
        assert vent.usual_recovery_hours(rows, _NOW) == frozenset({23, 0})

    def test_too_few_days_is_no_pattern(self):
        assert vent.usual_recovery_hours(self._rows(2, {23}), _NOW) == frozenset()

    def test_rows_without_the_column_are_unknown(self):
        rows = [{k: v for k, v in r.items() if k != "vent_on"} for r in self._rows(5, {23})]
        assert vent.usual_recovery_hours(rows, _NOW) == frozenset()

    def test_planned_periods_default_is_the_live_hour(self):
        coord = object.__new__(_coord_cls())
        coord.config = _cfg(bypass=True)
        coord.hass = SimpleNamespace(states=SimpleNamespace(get=_getter({BYPASS: "on"})))
        now = _NOW + timedelta(minutes=20)
        hour = timedelta(hours=1)
        with patch_zone_clock(_dt(now)):
            assert coord.outdoor_air.planned_ventilation_hours(now) == [(_NOW, _NOW + hour)]
            later = (_NOW + 3 * hour + timedelta(minutes=5), _NOW + 4 * hour + timedelta(minutes=30))
            coord.outdoor_air.recommended_ventilation_hours = lambda: [later]
            assert coord.outdoor_air.planned_ventilation_hours(now) == [(_NOW, _NOW + hour), later]
            coord.hass = SimpleNamespace(states=SimpleNamespace(get=_getter({BYPASS: "off"})))
            assert coord.outdoor_air.planned_ventilation_hours(now) == [later]
            plan = coord.outdoor_air.ventilation_forecast(now)
        assert plan is not None and plan.current_hour == _NOW and not plan.live_recovery
        # a period counts every hour it overlaps: 15:05-16:30 is the 15:00 and 16:00 hours
        assert plan.outdoor_air_hours == frozenset({_NOW + 3 * hour, _NOW + 4 * hour})
        coord.config = {}
        assert coord.outdoor_air.ventilation_forecast(now) is None

    def test_shares_per_hour(self):
        hour = timedelta(hours=1)
        plan = vent.VentilationForecast(
            recovery_hours=frozenset({14, 15}),
            outdoor_air_hours=frozenset({_NOW, _NOW + 3 * hour}),
            current_hour=_NOW,
            live_recovery=0.0,
            live_outdoor_air=0.4,
        )
        assert plan.shares_at(_NOW + timedelta(minutes=30)) == (0.0, 0.4)  # the hour now: its live share
        assert plan.shares_at(_NOW + hour) == (0.0, 0.0)
        assert plan.shares_at(_NOW + 2 * hour) == (1.0, 0.0)  # 14:00: usual recovery
        assert plan.shares_at(_NOW + 3 * hour) == (0.0, 1.0)  # 15:00: planned outdoor air wins, never both
        assert plan.kind_at(_NOW + 3 * hour) == vent.KIND_OUTDOOR_AIR
        assert plan.kind_at(_NOW + 2 * hour) == vent.KIND_RECOVERY and plan.kind_at(_NOW + hour) is None

    def test_coordinator_shares_for_forecast_hours(self):
        coord = object.__new__(_coord_cls())
        coord.config = _cfg(vent=True, level=True)
        coord.hass = SimpleNamespace(states=SimpleNamespace(get=_getter({VENT: "on", LEVEL: "50"})))
        coord.outdoor_air._usual_recovery_hours = lambda now: frozenset({14})
        hour = timedelta(hours=1)
        hours = [_NOW + i * hour for i in range(3)]
        with patch_zone_clock(_dt(_NOW)):
            assert coord.outdoor_air.ventilation_shares(hours, _NOW) == [
                (_NOW, 0.5, 0.0),
                (_NOW + hour, 0.0, 0.0),
                (_NOW + 2 * hour, 1.0, 0.0),
            ]
            coord.config = {}
            assert coord.outdoor_air.ventilation_shares(hours[:1], _NOW) == [(_NOW, 0.0, 0.0)]

    def test_span_hours_edges(self):
        hour = timedelta(hours=1)
        assert vent.span_hours([(_NOW, _NOW + hour)]) == frozenset({_NOW})
        assert vent.span_hours([(_NOW + timedelta(minutes=59), _NOW + hour + timedelta(minutes=1))]) == frozenset(
            {_NOW, _NOW + hour}
        )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestSettings:
    def test_metadata_entity_health_and_settings_tab(self):
        root = Path(__file__).resolve().parents[1] / "custom_components" / "climate_advisor"
        js = (root / "frontend" / "nd_settings.js").read_text(encoding="utf-8")
        for key in VENT_KEYS:
            meta = CONFIG_METADATA[key]
            assert meta["category"] == "fan" and meta.get("no_default") is True
            assert "never" in meta["description"] or key == "ventilation_level_entity"
            assert key in ENTITY_HEALTH_REGISTRY
            assert f"'{key}'" in js

    @pytest.mark.parametrize("key", VENT_KEYS)
    def test_options_flow_stores_and_clears(self, key):
        flow, captured = _make_options_flow({**FULL_CONFIG})
        asyncio.run(flow.async_step_sensors({key: "domain.some_entity"}))
        assert captured["data"][key] == "domain.some_entity"
        flow, captured = _make_options_flow({**FULL_CONFIG, key: "domain.some_entity"})
        asyncio.run(flow.async_step_sensors({}))
        assert key not in captured["data"]

    def test_form_offers_the_three_pickers(self):
        flow, _captured = _make_options_flow({**FULL_CONFIG})
        result = asyncio.run(flow.async_step_sensors(None))
        shown = {str(k) for k in result["data_schema"].schema}
        assert set(VENT_KEYS) <= shown

    def test_assistant_can_explain_them(self):
        from custom_components.climate_advisor import assistant_helper as ah

        keys = ah.all_setting_keys({})
        assert set(VENT_KEYS) <= set(keys)


class TestEdgeReadings:
    """Odd readings never raise and never count as ventilation."""

    def test_level_not_a_number_or_infinite_is_unreadable(self):
        for raw in ("nan", "inf", "-inf"):
            assert vent.level_scale(SimpleNamespace(state=raw)) is None

    def test_a_state_read_that_raises_reads_as_off(self):
        def boom(_entity_id):
            raise RuntimeError("state machine gone")

        cfg = {vent.CONF_VENTILATION_ENTITY: "switch.erv", vent.CONF_VENTILATION_OUTDOOR_AIR_ENTITY: "switch.bypass"}
        assert vent.ventilation_fractions(boom, cfg) == (0.0, 0.0)

    def test_rows_with_bad_or_naive_times_and_non_rows(self):
        good = TestUsualPattern()._rows(5, {23})
        naive = [
            {**r, "ts": datetime.fromisoformat(r["ts"]).astimezone(UTC).replace(tzinfo=None).isoformat()} for r in good
        ]
        junk = ["not a row", {"ts": "yesterday", "vent_on": 1.0}, {"vent_on": 1.0}]
        assert vent.usual_recovery_hours(junk, _NOW) == frozenset()
        assert vent.usual_recovery_hours(naive + junk, _NOW) == vent.usual_recovery_hours(good, _NOW)
