"""Issue #1985: the edges of the "Off while nobody is home" engine code and its Status / briefing sentences.

Occupant view: whatever state the engine is in (a partly built engine, a one-thermostat zone, a read that fails), the
band, Status and the commands never break; the sentence names the edge held at the safe temperature.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.climate_advisor import automation as am
from custom_components.climate_advisor import source_router as sr
from custom_components.climate_advisor import zone_capability as zc
from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.comfort_band import BAND_CONTEXT_SAFETY_HOLD, ComfortBand
from custom_components.climate_advisor.current_hold import (
    CurrentHold,
    TouBankHold,
    hold_band_label_msg,
    safety_hold_sentence_msg,
)
from custom_components.climate_advisor.safety_hold import SafetyHold

MAIN = "climate.daikin"
SECOND = "climate.boiler"
_AWAY = (sr.HOLD_AWAY_OFF,)


def _band(floor=55.0, ceiling=85.0, context=BAND_CONTEXT_SAFETY_HOLD):
    return ComfortBand(floor=floor, ceiling=ceiling, active="floor", reason="r", context=context)


def _hold(held: SafetyHold | None, **extra) -> CurrentHold:
    return CurrentHold(band=_band(), schedule_band=_band(), occupancy_mode="vacation", safety_hold=held, **extra)


# ------------------------------------------------------------------------------------------------------- sentences


def test_the_band_label_names_the_safe_temperatures():
    assert hold_band_label_msg(_band(), "vacation").key == "status.hold.band_safety"


@pytest.mark.parametrize(
    ("held", "lowercase", "key"),
    [
        (SafetyHold(heat=True, cool=True, reasons=_AWAY), False, "status.hold.safety_both"),
        (SafetyHold(heat=True, cool=True, reasons=_AWAY), True, "status.hold.safety_both_lc"),
        (SafetyHold(heat=True, reasons=_AWAY), False, "status.hold.safety_heat"),
        (SafetyHold(heat=True, reasons=_AWAY), True, "status.hold.safety_heat_lc"),
        (SafetyHold(cool=True, reasons=_AWAY), False, "status.hold.safety_cool"),
        (SafetyHold(cool=True, reasons=_AWAY), True, "status.hold.safety_cool_lc"),
    ],
)
def test_the_sentence_names_the_held_edge(held, lowercase, key):
    msg = safety_hold_sentence_msg(_hold(held), "fahrenheit", lowercase=lowercase)
    assert msg is not None and msg.key == key


def test_no_sentence_without_an_away_hold():
    assert safety_hold_sentence_msg(None, "fahrenheit") is None
    assert safety_hold_sentence_msg(_hold(None), "fahrenheit") is None
    assert safety_hold_sentence_msg(_hold(SafetyHold()), "fahrenheit") is None
    assert safety_hold_sentence_msg(_hold(SafetyHold(heat=True, reasons=("other_reason",))), "fahrenheit") is None
    # Issue #1984 part C: a time-of-use Off hold has its own sentence
    peak = safety_hold_sentence_msg(_hold(SafetyHold(heat=True, reasons=("peak_off",))), "fahrenheit")
    assert peak is not None and peak.key == "status.hold.peak_off_heat"
    bank = TouBankHold(target=70.0, mode="heat", ends=datetime(2026, 12, 22, 17, tzinfo=UTC))
    assert safety_hold_sentence_msg(_hold(SafetyHold(heat=True, reasons=_AWAY), bank=bank), "fahrenheit") is None
    assert safety_hold_sentence_msg(_hold(SafetyHold(heat=True, reasons=_AWAY), fireplace=True), "fahrenheit") is None


# -------------------------------------------------------------------------------------- a partly built engine


def _engine(**attrs) -> AutomationEngine:
    engine = object.__new__(AutomationEngine)
    engine.__dict__.update(attrs)
    return engine


def test_no_config_no_thermostats_off():
    assert _engine(config=None)._away_off_set("vacation") == frozenset()


def test_no_main_thermostat_no_thermostats_off():
    assert _engine(config={"away_strategy_main": "off_vacation"})._away_off_set("vacation") == frozenset()


def test_a_one_thermostat_zone_holds_nobody_out():
    engine = _engine(config={"away_strategy_main": "off_vacation"}, climate_entity=MAIN, _occupancy_mode="vacation")
    assert engine._away_off_source_modes("vacation") == {}
    assert engine.sync_away_off_holds() is False
    # nothing else heats: both edges held, and the roles name the main thermostat
    assert engine._away_off_hold_for("vacation", planned=False) == SafetyHold(heat=True, cool=True, reasons=_AWAY)
    assert engine.away_off_roles() == ["main"]
    view = engine.away_off_view()
    assert view == {"sources_off": [MAIN], "roles": ["main"], "held": "both"}


def test_a_two_thermostat_engine_without_hass_holds_nothing():
    router = sr.SourceRouter(MAIN, SECOND)
    engine = _engine(
        config={"away_strategy_second": "off_vacation"},
        climate_entity=MAIN,
        _source_router=router,
        _occupancy_mode="vacation",
        hass=None,
    )
    assert engine._away_off_source_modes("vacation") == {}
    assert engine._away_off_hold_for("vacation", planned=False) is None


def test_a_failing_read_never_breaks_a_command_or_a_band(monkeypatch):
    router = sr.SourceRouter(MAIN, SECOND)
    engine = _engine(config={}, climate_entity=MAIN, _source_router=router, _occupancy_mode="vacation")

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(engine, "_away_off_source_modes", _boom)
    monkeypatch.setattr(engine, "_away_off_hold_for", _boom)
    assert engine.sync_away_off_holds() is False
    assert engine.safety_hold_now() is None
    assert engine.planned_safety_hold("vacation") is None


def test_no_main_thermostat_no_roles():
    engine = _engine(config={"away_strategy_main": "off_vacation"}, _occupancy_mode="vacation")
    assert engine.away_off_roles() == []
    assert engine.away_off_view() is None


@pytest.mark.parametrize(
    ("held", "family", "allowed"),
    [
        (SafetyHold(heat=True, reasons=_AWAY), zc.FAMILY_HEAT, False),
        (SafetyHold(cool=True, reasons=_AWAY), zc.FAMILY_COOL, False),
    ],
)
def test_no_bank_on_a_held_edge(monkeypatch, held, family, allowed):
    engine = _engine(config={}, _fireplace_lock=False)
    monkeypatch.setattr(engine, "safety_hold_now", lambda now=None: held)
    assert engine._zone_bank_allowed(family) is allowed


def test_the_guarded_reader_ignores_anything_but_a_hold():
    assert am._engine_safety_hold(None) is None
    assert am._engine_safety_hold(object()) is None
    stub = type("Stub", (), {"safety_hold_now": lambda self, now=None: "not a hold"})()
    assert am._engine_safety_hold(stub) is None
