"""A comfort period on a cooling day (#2004): every display quotes the period's cooling temperature, in °F and °C.

Also covers the display check itself (``tools/sim_harness/surfaces.py``): it compares with the temperature in force, and
still reports a display that is wrong.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import chart_data, window_advice_live, zone_part
from custom_components.climate_advisor import coordinator as coord_mod
from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.briefing import generate_briefing
from custom_components.climate_advisor.comfort_periods import comfort_setting
from custom_components.climate_advisor.current_hold import active_thresholds_for
from custom_components.climate_advisor.nat_vent_cycling import nat_vent_band
from custom_components.climate_advisor.ode_ceiling_guard import (
    OdeCeilingGuardInputs,
    OdeCeilingGuardOutcome,
    decide_ode_ceiling_guard,
)
from custom_components.climate_advisor.operation_timeline import _segment_band, build_segments
from tests.test_comfort_periods_2004 import CONFIG, LIVE_KEY, TZ, _live, _week, band_resolver_for
from tests.timeline_fixtures import classification, make_snapshot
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
    from custom_components.climate_advisor import current_hold

    def stale(coordinator, now=None):
        return {"heat": 68.0, "cool": SAVED_COOL, "context": "comfort", "provisional": False}

    for module in (current_hold, coord_mod):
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
    regime = chart_data.walk_forward_regime(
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
    from tests.test_comfort_periods_2004 import NOON

    period = {"id": "o", "name": "Office", "entity": "schedule.o", "heat": 68.0, "cool": 73.0}
    live = _live(period, on={"schedule.o": False}, weeks={"schedule.o": _week("15:00:00", "18:00:00")})
    day = classification("hot")
    config = {**CONFIG, "comfort_heat": 68.0, "comfort_cool": SAVED_COOL, LIVE_KEY: live}
    span = (NOON + timedelta(hours=3), NOON + timedelta(hours=6), "Office")
    snap = make_snapshot("hot", now=NOON, band_at=band_resolver_for(day, config), comfort_periods=(span,))
    start, end = (s for s in build_timeline(snap).steps if "comfort_period" in s.reason)
    assert "73" in start.text and "76" in end.text


# ------------------------------------------------------------ the plan's window cooling and whole-house fan (#2004)
OUTDOOR = [60, 64, 68, 72, 75, 78, 80, 81, 81, 80, 79, 78, 76.5, 75, 73.5, 71, 69]
INDOOR = [72, 72, 72.5, 73, 73.6, 74.2, 75, 75.6, 76.4, 77, 77.3, 77.5, 77.3, 77, 76.5, 75, 73]
SIX = datetime(2026, 11, 4, 6, tzinfo=TZ)


def _config_with_period(cool: float, start: str = "09:00:00", end: str = "22:00:00", **config) -> dict:
    period = {"id": "o", "name": "Office", "entity": "schedule.o", "heat": 68.0, "cool": cool}
    live = _live(period, now=SIX, on={"schedule.o": False}, weeks={"schedule.o": _week(start, end)})
    return {**CONFIG, "comfort_heat": 68.0, "comfort_cool": SAVED_COOL, LIVE_KEY: live, **config}


def _window_plan(monkeypatch, config: dict, day_type: str = "warm") -> dict:
    """The cached window plan, through the coordinator's own code."""
    monkeypatch.setattr(coord_mod.dt_util, "as_local", lambda t: t)
    times = [(SIX + timedelta(hours=i)).isoformat() for i in range(len(OUTDOOR))]
    curve = [{"ts": t, "temp": v} for t, v in zip(times, INDOOR, strict=True)]
    outdoor = [{"ts": t, "temp": v} for t, v in zip(times, OUTDOOR, strict=True)]
    monkeypatch.setattr(zone_part, "_build_future_forecast_outdoor", lambda *_a: outdoor)
    coord = MagicMock()
    coord.config = config
    coord.predictions.thermal_model = {}
    coord._current_classification = classification(day_type)
    coord.predictions.control_predicted_indoor.return_value = curve
    coord.predictions.control_house_stepper.return_value = None
    coord.predictions.control_thermal_model.return_value = {}
    part = window_advice_live.WindowAdviceLive(coord)
    part.compute_plan()
    return part.plan


def _hour(at: datetime | None) -> int | None:
    return None if at is None else at.hour


@pytest.mark.parametrize("day_type", ["warm", "hot"])
@pytest.mark.parametrize(("period_cool", "ac_at", "reopen_at"), [(76.0, 14, 19), (73.0, 10, 21), (79.0, None, 17)])
def test_the_window_plan_uses_the_periods_temperature(monkeypatch, day_type, period_cool, ac_at, reopen_at):
    plan = _window_plan(monkeypatch, _config_with_period(period_cool), day_type)
    assert (_hour(plan["ceiling_breach_time"]), _hour(plan["evening_open_time"])) == (ac_at, reopen_at)
    assert _hour(plan["nat_vent_cutoff"]) == 9  # outdoor passes indoor: no comfort temperature in it


def test_a_period_that_has_ended_does_not_move_the_plan(monkeypatch):
    config = _config_with_period(73.0, "06:00:00", "09:00:00")
    plan = _window_plan(monkeypatch, config)
    assert (_hour(plan["ceiling_breach_time"]), _hour(plan["evening_open_time"])) == (14, 19)


@pytest.mark.parametrize("period_cool", [73.0, 79.0])
def test_the_planned_fan_starts_and_stops_where_the_live_fan_does(period_cool):
    """The live band comes from the engine's own resolver, asked about an hour inside the period and one after it."""
    config = _config_with_period(period_cool, "09:00:00", "18:00:00")
    snap = make_snapshot(
        "mild",
        now=SIX + timedelta(hours=1),
        config=config,
        band_at=band_resolver_for(classification("mild"), config),
        comfort_periods=((SIX + timedelta(hours=3), SIX + timedelta(hours=12), "Office"),),
        comfort_cool=SAVED_COOL,
        comfort_cool_at=lambda at: float(comfort_setting(config, "comfort_cool", at=at)),
    )
    for hour, cool in ((12, period_cool), (19, SAVED_COOL)):
        at = SIX.replace(hour=hour)
        segment = next(s for s in build_segments(snap, SIX + timedelta(hours=16)) if s.start <= at < s.end)
        planned, limit = _segment_band(snap, segment)
        live = nat_vent_band(
            comfort_heat_raw=68.0,
            comfort_cool=float(comfort_setting(config, "comfort_cool", at=at)),
            sleep_heat=float(config["sleep_heat"]),
            in_sleep_window=False,
            hysteresis=snap.nat_vent_hysteresis_f,
        )
        assert (planned.on, planned.off, limit) == (live.on, live.off, cool)


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize("period_cool", [73.0, 79.0])
def test_the_running_house_plans_the_fan_by_the_live_temperatures(monkeypatch, unit, period_cool):
    """A house with a whole-house fan, run through the period: at every step the plan's fan band is the engine's."""
    seen: set[float] = set()
    real = SurfaceProbe._sample_surfaces

    def spy(self, label, now, armed):
        coord = self._session.coordinator
        snap = coord.timeline._snapshot(coord._current_classification)
        segment = build_segments(snap, now + timedelta(hours=2))[0]
        if not segment.asleep:
            planned, limit = _segment_band(snap, segment)
            live = self._session.engine.natural_vent.nat_vent_band_now(now)
            assert (planned.on, planned.off) == pytest.approx((live.on, live.off))
            seen.add(limit)
        return real(self, label, now, armed)

    monkeypatch.setattr(SurfaceProbe, "_sample_surfaces", spy)
    scenario = _cooling_day(period_cool, temp_unit=unit, fan_mode="whole_house_fan", fan_entity="fan.whf")
    run = run_scenario_surfaces(scenario, "fan")
    assert run.error is None
    assert not [d for d in run.divergences if "Assertion" in d.detail]
    assert {period_cool, SAVED_COOL} <= seen


@pytest.mark.parametrize(("units", "shown"), [("fahrenheit", ("76°F", "79°F")), ("celsius", ("24°C", "26°C"))])
def test_the_briefing_closes_the_windows_at_the_periods_temperature(units, shown):
    """The hot-day "above" figure is comfort plus 3 °F: 76 in a 73 °F period, 79 normally."""
    in_period, normal = shown
    closes = SIX.replace(hour=9, minute=0)

    def text(start: str, end: str) -> str:
        live = _config_with_period(73.0, start, end)[LIVE_KEY]
        plan = {
            "nat_vent_cutoff": closes,
            "nat_vent_cutoff_reason": "outdoor_rise",
            "nat_vent_cutoff_already_reached": False,
            "comfort_floor_crossing_time": None,
            "ceiling_breach_time": None,
            "precool_start_time": None,
            "any_nat_vent_window": True,
            "evening_open_time": None,
        }
        return generate_briefing(
            classification=classification("hot"),
            comfort_heat=68.0,
            comfort_cool=SAVED_COOL,
            setback_heat=60.0,
            setback_cool=80.0,
            wake_time=time(6, 30),
            sleep_time=time(22, 30),
            occupancy_mode="home",
            verbosity="normal",
            temp_unit=units,
            runtime_config={**CONFIG, "comfort_heat": 68.0, "comfort_cool": SAVED_COOL},
            now=SIX,
            comfort_periods=live,
            nat_vent_plan=plan,
        )

    during, after = text("08:00:00", "12:00:00"), text("14:00:00", "16:00:00")
    assert f"above {in_period}" in during
    assert f"above {normal}" in after
