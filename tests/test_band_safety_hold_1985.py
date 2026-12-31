"""Issue #1985: the comfort band held at the safe temperatures (``select_comfort_band(..., safety_hold=)``).

Occupant view: a single heat pump set to Off on vacation keeps the house between the lowest and highest safe
temperatures (55-85 °F here) instead of the Vacation temperatures; with no hold every band is exactly as before.
Every caller that threads the time-of-use widening must thread the hold too (an AST check), so the plan, the
chart, Status and the briefing all show the band the thermostat is held at.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.comfort_band import BAND_CONTEXT_SAFETY_HOLD, BAND_CONTEXTS, select_comfort_band
from custom_components.climate_advisor.const import OCCUPANCY_AWAY, OCCUPANCY_HOME, OCCUPANCY_VACATION
from custom_components.climate_advisor.safety_hold import SafetyHold
from tests.helpers.part_files import engine_files, zone_files

pytestmark = pytest.mark.unit_sensitive

_CFG = {
    "comfort_heat": 68.0,
    "comfort_cool": 74.0,
    "setback_heat": 62.0,
    "setback_cool": 80.0,
    "sleep_heat": 64.0,
    "sleep_cool": 76.0,
    "safety_heat": 55.0,
    "safety_cool": 85.0,
}
_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "climate_advisor"


def _cls(day_type: str = "cold", hvac_mode: str | None = None) -> DayClassification:
    c = DayClassification(
        day_type=day_type,
        trend_direction="stable",
        trend_magnitude=0.0,
        today_high=95.0 if day_type == "hot" else 35.0,
        today_low=70.0 if day_type == "hot" else 20.0,
        tomorrow_high=95.0 if day_type == "hot" else 35.0,
        tomorrow_low=70.0 if day_type == "hot" else 20.0,
    )
    if hvac_mode is not None:
        c.hvac_mode = hvac_mode
    return c


def _band(occ, hold=None, *, day="cold", hvac_mode=None, tou=0.0, cfg=None):
    return select_comfort_band(
        _cls(day, hvac_mode),
        dict(cfg or _CFG),
        occupancy_mode=occ,
        in_sleep_window=False,
        aggressive_savings=False,
        tou_expansion_f=tou,
        safety_hold=hold,
    )


@pytest.mark.parametrize("occ", [OCCUPANCY_HOME, OCCUPANCY_AWAY, OCCUPANCY_VACATION])
def test_no_hold_is_byte_identical(occ):
    without = select_comfort_band(
        _cls(), dict(_CFG), occupancy_mode=occ, in_sleep_window=False, aggressive_savings=False
    )
    assert _band(occ, None) == without
    assert _band(occ, SafetyHold()) == without


def test_both_edges_held_on_vacation():
    band = _band(OCCUPANCY_VACATION, SafetyHold(heat=True, cool=True))
    assert (band.floor, band.ceiling) == (55.0, 85.0)
    assert band.context == BAND_CONTEXT_SAFETY_HOLD
    assert band.active == "floor"  # a cold day: the heating edge is the one the thermostat defends


def test_heat_only_hold_keeps_the_away_ceiling():
    band = _band(OCCUPANCY_AWAY, SafetyHold(heat=True))
    assert (band.floor, band.ceiling) == (55.0, 80.0)


def test_cool_day_defends_the_ceiling():
    band = _band(OCCUPANCY_AWAY, SafetyHold(heat=True, cool=True), day="hot", hvac_mode="cool")
    assert (band.floor, band.ceiling, band.active) == (55.0, 85.0, "ceiling")


def test_the_hold_replaces_the_time_of_use_widening():
    band = _band(OCCUPANCY_AWAY, SafetyHold(heat=True, cool=True), tou=3.0)
    assert (band.floor, band.ceiling) == (55.0, 85.0)


def test_unset_limits_fall_back_to_the_vacation_temperatures():
    cfg = {k: v for k, v in _CFG.items() if not k.startswith("safety_")}
    vac = select_comfort_band(
        _cls(), dict(cfg), occupancy_mode=OCCUPANCY_VACATION, in_sleep_window=False, aggressive_savings=False
    )
    band = _band(OCCUPANCY_AWAY, SafetyHold(heat=True, cool=True), cfg=cfg)
    assert (band.floor, band.ceiling) == (vac.floor, vac.ceiling)


def test_the_context_is_registered():
    assert BAND_CONTEXT_SAFETY_HOLD in BAND_CONTEXTS


# Calls that pass ``tou_expansion_f`` but read a band no hold ever applies to (none today; add (file, function)).
_ALLOW: set[tuple[str, str]] = set()


seen: set[tuple[str, int]] = set()


def _calls_missing_the_hold(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name not in ("select_comfort_band", "resolve_active_band"):
                continue
            kws = {k.arg for k in node.keywords}
            seen.add((path.name, node.lineno))
            if "tou_expansion_f" in kws and "safety_hold" not in kws and (path.name, fn.name) not in _ALLOW:
                out.append(f"{path.name}:{node.lineno} in {fn.name}")
    return sorted(set(out))


def test_every_band_read_that_threads_the_tou_widening_threads_the_hold():
    missing = []
    for name in (*engine_files(), *zone_files(), "briefing.py"):
        missing += _calls_missing_the_hold(_ROOT / name)
    assert len(seen) >= 6  # the check really walks the band reads
    assert not missing, missing
