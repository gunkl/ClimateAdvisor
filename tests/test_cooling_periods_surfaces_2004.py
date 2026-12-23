"""A comfort period on a cooling day (#2004): every display quotes the period's cooling temperature, in °F and °C.

Also covers the display check itself (``tools/sim_harness/surfaces.py``): it compares with the temperature in force, and
still reports a display that is wrong.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from custom_components.climate_advisor import coordinator as coord_mod
from custom_components.climate_advisor.automation import AutomationEngine, active_thresholds_for
from custom_components.climate_advisor.comfort_periods import comfort_setting
from custom_components.climate_advisor.ode_ceiling_guard import (
    OdeCeilingGuardInputs,
    OdeCeilingGuardOutcome,
    decide_ode_ceiling_guard,
)
from tests.test_comfort_periods_2004 import CONFIG, LIVE_KEY, TZ, _live, _week
from tools.sim_harness.surfaces import SurfaceProbe, run_scenario_surfaces

GOLDEN = Path(__file__).resolve().parents[1] / "tools" / "simulations" / "golden"
SAVED_COOL = 76.0
HOURS = [datetime(2026, 11, 4, h, tzinfo=TZ) for h in range(8, 20)]


def _cooling_day(period_cool: float, **config) -> dict:
    """The signed home-office day, made a hot day: the period is on 09:10 to 12:20."""
    sc = copy.deepcopy(json.loads((GOLDEN / "comfort_period_starts_and_ends_on_time_2004.json").read_text()))
    sc["config"].update(config)
    sc["config"]["comfort_periods"][0].update(heat=68.0, cool=period_cool)
    for event in sc["events"]:
        if event.get("type") == "classification":
            event.update(day_type="hot", hvac_mode="cool")
        if "outdoor_f" in event:
            event.update(outdoor_f=95.0, indoor_f=77.0)
    return sc


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize("period_cool", [73.0, 79.0])
def test_every_display_quotes_the_periods_cooling_temperature(monkeypatch, unit, period_cool):
    armed_seen: set[float] = set()
    thresholds: set[tuple[float, float]] = set()
    real = SurfaceProbe._sample_surfaces

    def spy(self, label, now, armed):
        armed_seen.add(armed.ceiling)
        thresholds.add((armed.ceiling, active_thresholds_for(self._session.coordinator)["cool"]))
        return real(self, label, now, armed)

    monkeypatch.setattr(SurfaceProbe, "_sample_surfaces", spy)
    run = run_scenario_surfaces(_cooling_day(period_cool, temp_unit=unit), "cooling period")
    assert run.error is None
    assert run.divergences == []
    assert {period_cool, SAVED_COOL} <= armed_seen
    assert all(armed == shown for armed, shown in thresholds)
    for surface in ("status_api", "briefing", "chart_band", "thermostat_hold", "ode_ceiling"):
        assert run.compared[surface] > 0


def test_prefer_savings_widens_the_period_for_every_display():
    assert run_scenario_surfaces(_cooling_day(73.0, aggressive_savings=True), "savings").divergences == []


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
def test_the_check_still_reports_a_wrong_cooling_limit(monkeypatch, unit):
    """Break the engine's own limit by 3 °F: the reader must see it, not echo the armed temperature."""
    real = AutomationEngine._ceiling_threshold

    def wrong(self, comfort_cool, **kw):
        value = real(self, comfort_cool, **kw)
        return None if value is None else value + 3.0

    monkeypatch.setattr(AutomationEngine, "_ceiling_threshold", wrong)
    found = run_scenario_surfaces(_cooling_day(73.0, temp_unit=unit), "wrong limit").divergences
    assert "ode_ceiling" in {d.surface for d in found}


def test_the_check_still_reports_a_display_that_ignores_the_period(monkeypatch):
    """Status showing the normal 76 °F while the period's 73 °F is held is reported."""
    from custom_components.climate_advisor import automation

    def stale(coordinator, now=None):
        return {"heat": 68.0, "cool": SAVED_COOL, "context": "comfort", "provisional": False}

    for module in (automation, coord_mod):
        if hasattr(module, "active_thresholds_for"):
            monkeypatch.setattr(module, "active_thresholds_for", stale)
    import custom_components.climate_advisor.api as api

    monkeypatch.setattr(api, "active_thresholds_for", stale, raising=False)
    found = run_scenario_surfaces(_cooling_day(73.0), "stale status").divergences
    assert "status_api" in {d.surface for d in found}


# ------------------------------------------------------------------------- the chart's target line for the hours ahead
def _walk(monkeypatch, period_cool: float, indoor: float) -> tuple[list[str], list[str]]:
    """``(what the live guard decides, what the chart draws)`` per hour of a mild day, period on 10:00 to 14:00."""
    monkeypatch.setattr(coord_mod.dt_util, "as_local", lambda t: t)
    period = {"id": "o", "name": "Office", "entity": "schedule.o", "heat": 68.0, "cool": period_cool}
    live = _live(period, now=HOURS[0], on={"schedule.o": False}, weeks={"schedule.o": _week("10:00:00", "14:00:00")})
    config = {**CONFIG, "comfort_heat": 68.0, "comfort_cool": SAVED_COOL, "fan_mode": "disabled", LIVE_KEY: live}
    model = {"k_passive": -0.05, "confidence_k_passive": "high", "k_active_cool": -5.0}
    band = [{"ts": h.isoformat(), "lower": 68.0, "upper": SAVED_COOL} for h in HOURS]
    curve = [{"ts": e["ts"], "temp": indoor} for e in band]
    outdoor = [{"ts": e["ts"], "temp": 80.0} for e in band]
    regime = coord_mod._walk_forward_regime(
        {HOURS[0].date(): "off"}, curve, outdoor, band, config, "home", model, False, None, SAVED_COOL, False
    )
    decided = []
    for i, hour in enumerate(HOURS):
        limit = comfort_setting(config, "comfort_cool", at=hour)
        guard = decide_ode_ceiling_guard(
            OdeCeilingGuardInputs(
                predicted_indoor=curve[i:],
                hvac_mode="off",
                **model,
                comfort_cool=limit,
                outdoor=80.0,
                indoor=indoor,
                natural_vent_active=False,
                ceiling_threshold=limit,
                now=hour,
                house_stepper=None,
            )
        )
        decided.append("cool" if guard.outcome == OdeCeilingGuardOutcome.ESCALATE else "off")
    return decided, [regime[e["ts"]]["hvac_mode"] for e in band]


@pytest.mark.parametrize(
    ("period_cool", "indoor", "in_period", "outside"), [(73.0, 75.0, "cool", "off"), (79.0, 77.5, "off", "cool")]
)
def test_the_chart_plans_cooling_by_the_periods_temperature(monkeypatch, period_cool, indoor, in_period, outside):
    decided, drawn = _walk(monkeypatch, period_cool, indoor)
    assert drawn == decided == [outside] * 2 + [in_period] * 4 + [outside] * 6


def test_the_plan_steps_give_the_periods_cooling_temperatures():
    from custom_components.climate_advisor.operation_timeline import build_timeline
    from tests.test_comfort_periods_2004 import NOON, band_resolver_for
    from tests.timeline_fixtures import classification, make_snapshot

    period = {"id": "o", "name": "Office", "entity": "schedule.o", "heat": 68.0, "cool": 73.0}
    live = _live(period, on={"schedule.o": False}, weeks={"schedule.o": _week("15:00:00", "18:00:00")})
    day = classification("hot")
    config = {**CONFIG, "comfort_heat": 68.0, "comfort_cool": SAVED_COOL, LIVE_KEY: live}
    span = (NOON + timedelta(hours=3), NOON + timedelta(hours=6), "Office")
    snap = make_snapshot("hot", now=NOON, band_at=band_resolver_for(day, config), comfort_periods=(span,))
    start, end = (s for s in build_timeline(snap).steps if "comfort_period" in s.reason)
    assert "73" in start.text and "76" in end.text
