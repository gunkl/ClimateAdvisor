"""What the occupant reads while a high-cost or comfort period, or "When away: Off", moves the temperatures.

The daily briefing, the chart and the plan must quote the temperature the thermostat really holds (#1983, #1984, #1985,
#2004), in °F and °C, heating and cooling, Away and Vacation.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.chart_setback import SetbackHours, setback_band
from custom_components.climate_advisor.operation_timeline import build_timeline
from custom_components.climate_advisor.safety_hold import HOLD_AWAY_OFF, HOLD_PEAK_OFF, SafetyHold
from tests.timeline_fixtures import make_snapshot
from tools.sim_harness import surfaces
from tools.sim_harness.celsius_replay import celsius_variant
from tools.sim_harness.surfaces import run_scenario_surfaces

GOLDEN = Path(__file__).resolve().parents[1] / "tools" / "simulations" / "golden"
NOW = datetime(2026, 1, 13, 15, 30, tzinfo=UTC)
START, END = NOW.replace(hour=14, minute=0), NOW.replace(hour=17, minute=0)
CONFIG = {"comfort_heat": 68, "comfort_cool": 76, "setback_heat": 60, "setback_cool": 80}
SAFE = {**CONFIG, "safety_heat": 58.0, "safety_cool": 82.0}


def _hours(*hours: int, day: int = 13, lower: float = 60.0, upper: float = 80.0) -> list[dict]:
    return [{"ts": NOW.replace(day=day, hour=h, minute=0).isoformat(), "lower": lower, "upper": upper} for h in hours]


def _draw(band: list[dict], *, plain: list[dict] | None = None, **kw) -> list[tuple[float, float]]:
    base = {"now": NOW, "occupancy_mode": "away", "config": SAFE, "day_mode": "heat"}
    out = setback_band(band, SetbackHours(**{**base, **kw}), lambda: plain if plain is not None else band)
    return [(e["lower"], e["upper"]) for e in out]


WIDEN = {"expansion_f": 3.0, "widen_start": START, "widen_end": END}


@pytest.mark.parametrize(("mode", "held"), [("heat", (58.0, 80.0)), ("cool", (60.0, 82.0))])
def test_a_widened_setback_stops_at_the_safe_temperature(mode, held):
    assert _draw(_hours(13, 14, 15, 17), day_mode=mode, **WIDEN) == [(60.0, 80.0), held, held, (60.0, 80.0)]


def test_without_a_safe_temperature_the_setback_widens_in_full():
    assert _draw(_hours(15), config=CONFIG, **WIDEN) == [(57.0, 80.0)]


def test_an_off_period_is_not_widened_past_its_hold():
    """The band schedule already carries the Off hold (58); the widening starts from the setback, not from it."""
    peak = SafetyHold(heat=True, reasons=(HOLD_PEAK_OFF,))
    drawn = _draw(_hours(14, 15, lower=58.0), plain=_hours(14, 15), hold_now=peak, hold_at=lambda _at: peak, **WIDEN)
    assert drawn == [(58.0, 80.0), (58.0, 80.0)]


@pytest.mark.parametrize("mode", ["heat", "cool", "off"])
def test_off_while_away_draws_the_safe_temperatures_today_only(mode):
    off = SafetyHold(heat=True, cool=True, reasons=(HOLD_AWAY_OFF,))
    band = _hours(12, 15) + _hours(12, day=14, lower=68.0, upper=76.0)
    kw = {"day_mode": mode, "hold_now": off, "hold_at": lambda _at: off}
    assert _draw(band, **kw) == [(58.0, 82.0), (58.0, 82.0), (68.0, 76.0)]
    assert _draw(band, occupancy_mode="vacation", **kw)[0] == (58.0, 82.0)
    assert _draw(_hours(12, day=14), occupancy_mode="vacation", **kw) == [(58.0, 82.0)]
    assert _draw(band, occupancy_mode="home", **kw) == [(60.0, 80.0), (60.0, 80.0), (68.0, 76.0)]


def test_the_hour_in_force_follows_the_live_state():
    off = SafetyHold(heat=True, cool=True, reasons=(HOLD_AWAY_OFF,))
    home = _hours(15, lower=68.0, upper=76.0)
    assert _draw(home, away_pending=True, hold_now=off, **WIDEN) == [(68.0, 76.0)]  # the away timer still runs
    assert _draw(home, bank_owns_now=True, **WIDEN) == [(68.0, 76.0)]
    assert _draw(_hours(15), hold_now=None, hold_at=lambda _at: off) == [(60.0, 80.0)]


def test_a_planned_preheat_hour_keeps_its_target_unless_the_zone_is_off():
    bank = {"bank_start": NOW + timedelta(hours=1), "bank_end": NOW + timedelta(hours=3)}
    band, plain = _hours(17, lower=66.0), _hours(17)
    assert _draw(band, plain=plain, **bank) == [(66.0, 80.0)]
    off = SafetyHold(heat=True, cool=True, reasons=(HOLD_AWAY_OFF,))
    assert _draw(band, plain=plain, hold_at=lambda _at: off, **bank) == [(58.0, 82.0)]


def test_an_hour_without_a_band_is_left_alone():
    empty = [{"ts": NOW.isoformat(), "lower": None, "upper": None}]
    assert _draw(empty, **WIDEN) == [(None, None)]


# ── the plan ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("day", "band", "edge"), [("cold", (58.0, 80.0), 58.0), ("hot", (60.0, 82.0), 82.0)])
def test_the_plan_quotes_the_band_the_engine_holds_in_an_away_period(day, band, edge):
    snap = make_snapshot(day, occupancy="away")
    start, end = snap.now + timedelta(hours=3), snap.now + timedelta(hours=6)

    def steps(value):
        from dataclasses import replace

        tl = build_timeline(
            replace(snap, tou_av_start=start, tou_av_end=end, tou_av_expansion_f=3.0, tou_av_band=value)
        )
        return [s for s in tl.steps if s.reason.startswith("setpoint_change.tou_expansion")]

    first, last = steps(band)
    assert first.target_f == edge
    setback = last.target_f
    assert [s.target_f for s in steps(None)] == [setback + (3.0 if day == "hot" else -3.0), setback]
    # Already held at that temperature before, during and after: nothing changes, so no step
    assert steps((setback, setback)) == []


# ── the real coordinator, every surface ───────────────────────────────────────
def _scenario(name: str, **config) -> dict:
    sc = json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))
    sc["config"].update(config)
    return sc


def _vacation(sc: dict) -> dict:
    return json.loads(json.dumps(sc).replace("occupancy_away", "occupancy_vacation"))


def _hot(sc: dict) -> dict:
    sc = copy.deepcopy(sc)
    for e in sc["events"]:
        if e.get("type") == "classification":
            e.update(day_type="hot", hvac_mode="cool")
        if "outdoor_f" in e:
            e.update(outdoor_f=95.0, indoor_f=78.0)
    return sc


# The signed #1985 scenarios have no sleep times, so the chart is never compared there; a real home always has them.
_NIGHT = {"sleep_heat": 64, "sleep_cool": 72, "sleep_time": "22:30", "wake_time": "06:30"}
_AWAY_OFF = "away_off_tou_no_bank_1985"
_PEAK_OFF = "tou_away_heat_period_off_never_warmer_1984"
_VARIANTS = {
    "away_off": lambda: _scenario(_AWAY_OFF, **_NIGHT),
    "away_off_window_open": lambda: _scenario("away_off_window_open_1985", **_NIGHT),
    "vacation_off": lambda: _scenario("vacation_off_only_vacation_1985", **_NIGHT),
    "away_off_cooling": lambda: _hot(_scenario(_AWAY_OFF, **_NIGHT)),
    "away_off_celsius": lambda: _scenario(_AWAY_OFF, temp_unit="celsius", **_NIGHT),
    "vacation_period_off": lambda: _vacation(_scenario(_PEAK_OFF)),
    "away_cooling_period_off": lambda: _hot(_scenario(_PEAK_OFF, safety_cool=82)),
    "away_period_off_no_safe_temperature": lambda: _scenario(_PEAK_OFF, safety_heat=None, safety_cool=None),
    "home_cooling_period_lower": lambda: _hot(_scenario("tou_home_heat_period_lower_restores_on_time_1984")),
}


@pytest.mark.parametrize("name", sorted(_VARIANTS))
def test_every_surface_agrees_with_the_thermostat(name):
    run = run_scenario_surfaces(_VARIANTS[name](), name)
    assert not run.error
    assert run.compared.get("chart_band") and run.compared.get("briefing")
    assert [(d.surface, d.detail) for d in run.divergences] == []


def _early(*, cooling: bool = False, **config) -> dict:
    sc = _scenario("comfort_period_starts_early_2004", **config)
    if not cooling:
        return sc
    sc["config"]["comfort_periods"][0].update(heat=68.0, cool=73.0)
    for e in sc["events"]:
        if e.get("type") == "classification":
            e.update(day_type="hot", hvac_mode="cool")
        if "outdoor_f" in e:
            e.update(outdoor_f=95.0, indoor_f=76.0)
    return sc


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize(("cooling", "row"), [(False, ("Heat", 71.0)), (True, ("Cool", 73.0))])
def test_the_briefing_quotes_the_early_start_while_it_runs(cooling, row, unit, monkeypatch):
    """Issues #2004 / #2008: heating or cooling runs ahead of a period, so the briefing gives that temperature."""
    read, quoted = surfaces.read_briefing, set()

    def spy(session):
        shown = read(session)
        start = session.coordinator.early.running
        if shown is not None and start is not None and dt_util.now() < start.target.ready_at:
            edge = shown.lower if shown.lower is not None else shown.upper
            quoted.add(("Heat" if shown.lower is not None else "Cool", round(edge, 1)))
        return shown

    monkeypatch.setattr(surfaces, "read_briefing", spy)
    scenario = _early(cooling=cooling)
    run = run_scenario_surfaces(celsius_variant(scenario) if unit == "celsius" else scenario, "early")
    assert not run.error and run.divergences == []  # Status, cards, chart and thermostat give it too
    ((family, edge),) = quoted  # one temperature all the way, in whole degrees of the unit
    assert family == row[0] and abs(edge - row[1]) < 1.0
