"""Issue #2113: "off while nobody is home" stays safe when something around it is missing or fails.

Occupant story: everyone is away and the heating is off. A failed check, a zone that is still starting or a plan that
does not exist yet must never start a thermostat by accident, nor stop the next check from working.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from tests.test_away_off_1985 import BOILER, DAIKIN, _one, _two

PART = "custom_components.climate_advisor.away_off_live"
RESTART = "off_restart_away_vacation"


def _check(coord) -> bool:
    return asyncio.run(coord.away_off.async_restart_check("test"))


def _view(coord, monkeypatch, view) -> None:
    monkeypatch.setattr(coord.automation_engine, "away_off_view", lambda: view)


def test_a_failing_check_is_logged_and_the_next_one_still_runs(monkeypatch, caplog):
    coord, *_ = _one(away_strategy_main=RESTART)
    monkeypatch.setattr(coord, "_current_classification", object())
    steps = []

    def step():
        steps.append(1)
        if len(steps) == 1:
            raise RuntimeError("no reading")
        return None, False

    monkeypatch.setattr(coord.automation_engine, "step_away_restart", step)
    with caplog.at_level(logging.WARNING, logger=PART):
        assert _check(coord) is False
    assert "Off with a restart: check failed (test)" in caplog.text
    assert _check(coord) is False and len(steps) == 2


@pytest.mark.parametrize("missing", ["plan", "startup", "answer"])
def test_nothing_restarts_before_the_zone_knows_what_to_do(monkeypatch, missing):
    coord, *_ = _one(away_strategy_main=RESTART)
    steps = []
    monkeypatch.setattr(coord.automation_engine, "step_away_restart", lambda: steps.append(1))
    monkeypatch.setattr(coord, "_current_classification", object())
    if missing == "plan":
        monkeypatch.setattr(coord, "_current_classification", None)
    elif missing == "startup":
        monkeypatch.setattr(coord, "_startup_coalesce_active", True)
    assert _check(coord) is False
    assert len(steps) == (1 if missing == "answer" else 0)


def test_one_thermostat_is_never_held_for_another():
    coord, *_ = _one(away_strategy_main=RESTART)
    assert coord.away_off.held(DAIKIN) is False


def test_status_says_nothing_about_sources_without_a_hold_or_a_thermostat_that_works(monkeypatch):
    coord, *_ = _two(away_strategy_main="off_vacation")
    _view(coord, monkeypatch, {"sources_off": [BOILER], "full_off": [], "restart": None})
    monkeypatch.setattr(coord.target_band, "current_hold", lambda _now=None: None)
    assert coord.away_off.status_line() is None  # nothing is held: no line
    band = SimpleNamespace(floor=68.0, ceiling=75.0)
    hold = SimpleNamespace(band=band, bank=None, fireplace=False, linked=None, safety_hold=None)
    monkeypatch.setattr(coord.target_band, "current_hold", lambda _now=None: hold)
    _view(coord, monkeypatch, {"sources_off": [BOILER, DAIKIN], "full_off": [], "restart": None})
    assert coord.away_off.status_line() is None  # no thermostat left that keeps the band


def test_a_view_that_is_not_there_warns_about_nothing(monkeypatch):
    coord, *_ = _one(away_strategy_main=RESTART)
    _view(coord, monkeypatch, None)
    assert coord.away_off.status_line() is None and coord.away_off.warnings() == []
