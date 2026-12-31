"""Issue #1985: turn a thermostat Off while Away or on Vacation, held at the safety limit.

Occupant story (Sergio, #1985): a Daikin split and a pellet boiler heat the same living room. On vacation he wants
the boiler Off and the Daikin keeping the Vacation temperatures. If the Daikin drops off Wi-Fi, the boiler starts
only when the room falls below the lowest safe temperature (60 °F here), whatever the Backup takeover choice, and
goes back to Off once the Daikin is back. A single thermostat set to Off cannot be truly off (nothing else heats),
so it is held at the safe temperatures instead.

Real coordinator and engine on FakeHass, FakeScheduler time.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import source_router as sr  # noqa: E402
from custom_components.climate_advisor.current_hold import active_thresholds_for  # noqa: E402
from custom_components.climate_advisor.safety_hold import SafetyHold  # noqa: E402
from tools.sim_harness.build_coordinator import build_headless_coordinator  # noqa: E402

NOW = datetime(2026, 12, 22, 7, 0, tzinfo=UTC)
DAIKIN = "climate.daikin"
BOILER = "climate.boiler"
SPLIT_MODES = ["off", "heat", "cool", "heat_cool", "dry", "fan_only"]
BOILER_MODES = ["off", "heat", "auto"]
_SAFE = {"safety_heat": 60.0, "safety_cool": 85.0}
_TWO = {"fan_mode": "disabled", "second_climate_entity": BOILER, "manual_grace_seconds": 1800, **_SAFE}


def _two(**extra):
    cfg = dict(_TWO, **extra)
    coord, hass, scheduler, events = build_headless_coordinator(
        config=cfg,
        climate_entity=DAIKIN,
        climate_state="off",
        climate_attributes={"current_temperature": 68.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    with scheduler.installed():
        hass.states.async_set(BOILER, "off", {"current_temperature": 68.0, "hvac_modes": BOILER_MODES})
        scheduler.advance_by(1)
        asyncio.run(coord.automation_engine._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
    return coord, hass, scheduler


def _one(**extra):
    cfg = {"fan_mode": "disabled", **_SAFE, **extra}
    coord, hass, scheduler, _events = build_headless_coordinator(
        config=cfg,
        climate_entity=DAIKIN,
        climate_state="heat",
        climate_attributes={"current_temperature": 68.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    return coord, hass, scheduler


def _cold_day(coord) -> None:
    from custom_components.climate_advisor.classifier import DayClassification

    c = DayClassification(
        day_type="cold",
        trend_direction="stable",
        trend_magnitude=0.0,
        today_high=35.0,
        today_low=20.0,
        tomorrow_high=35.0,
        tomorrow_low=20.0,
    )
    coord._current_classification = c
    coord.automation_engine._current_classification = c


def _occupancy(coord, scheduler, mode: str, *, timer_fired: bool = True) -> None:
    ae = coord.automation_engine
    if coord._current_classification is None:
        _cold_day(coord)
    with scheduler.installed():
        ae.set_occupancy_mode(mode)
        if mode == "away":
            ae.set_away_setback_pending(not timer_fired)
        coord._occupancy_mode = mode
        asyncio.run(coord.occupancy.run_handler(mode))
        scheduler.advance_by(1)


def _to(hass, entity, start=0):
    return [
        (a["service"], a["data"].get("hvac_mode"))
        for a in hass.action_log[start:]
        if a["domain"] == "climate" and a["data"].get("entity_id") == entity
    ]


def _notices(hass, start=0):
    return [a["data"]["message"] for a in hass.action_log[start:] if a["domain"] == "notify"]


# ------------------------------------------------------------------------------------------------ two thermostats


def test_default_choice_changes_nothing():
    coord, hass, scheduler = _two()
    _occupancy(coord, scheduler, "vacation")
    router = coord.automation_engine.source_router
    assert (
        router.hold(BOILER, sr.HOLD_AWAY_OFF) is None
        or router.hold(BOILER, sr.HOLD_AWAY_OFF).reason != sr.HOLD_AWAY_OFF
    )
    assert coord.automation_engine.safety_hold_now() is None


def test_boiler_off_on_vacation_is_turned_off_and_the_daikin_keeps_the_job():
    # the boiler is the selected source (Heat source: extra thermostat), so the Off really moves the job
    coord, hass, scheduler = _two(away_strategy_second="off_away_vacation", heat_source="second")
    assert coord.automation_engine.climate_entity == BOILER
    start = len(hass.action_log)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    hold = ae.source_router.hold(BOILER, sr.HOLD_AWAY_OFF)
    assert hold is not None and hold.reason == sr.HOLD_AWAY_OFF and hold.modes is None
    assert ("set_hvac_mode", "off") in _to(hass, BOILER, start)
    assert ae.climate_entity == DAIKIN
    # the Daikin carries both families: no edge is held, the Vacation band stands
    assert ae.safety_hold_now() is None
    assert ae.away_off_view() == {"sources_off": [BOILER], "roles": ["second"], "held": None}


def test_off_on_vacation_only_does_nothing_while_away():
    coord, hass, scheduler = _two(away_strategy_second="off_vacation")
    _occupancy(coord, scheduler, "away")
    hold = coord.automation_engine.source_router.hold(BOILER, sr.HOLD_AWAY_OFF)
    assert hold is None or hold.reason != sr.HOLD_AWAY_OFF


def test_away_waits_for_the_away_timer():
    coord, hass, scheduler = _two(away_strategy_second="off_away_vacation")
    _occupancy(coord, scheduler, "away", timer_fired=False)
    ae = coord.automation_engine
    assert not ae.sync_away_off_holds()
    assert ae.source_router.hold(BOILER, sr.HOLD_AWAY_OFF) is None
    with scheduler.installed():
        ae.set_away_setback_pending(False)
    assert ae.sync_away_off_holds() is True
    assert ae.source_router.hold(BOILER, sr.HOLD_AWAY_OFF).reason == sr.HOLD_AWAY_OFF


def test_coming_home_releases_the_hold():
    coord, hass, scheduler = _two(away_strategy_second="off_away_vacation")
    _occupancy(coord, scheduler, "vacation")
    _occupancy(coord, scheduler, "home")
    hold = coord.automation_engine.source_router.hold(BOILER, sr.HOLD_AWAY_OFF)
    assert hold is None or hold.reason != sr.HOLD_AWAY_OFF
    assert coord.automation_engine.away_off_view() is None


def test_daikin_off_with_a_heat_only_boiler_is_held_out_of_heating_only():
    coord, hass, scheduler = _two(away_strategy_main="off_away_vacation")
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    hold = ae.source_router.hold(DAIKIN, sr.HOLD_AWAY_OFF)
    assert hold is not None and hold.modes == frozenset({"heat"})
    # nobody else can cool: the cooling edge is held at the safety maximum, heating keeps the Vacation floor
    assert ae.safety_hold_now() == SafetyHold(heat=False, cool=True, reasons=(sr.HOLD_AWAY_OFF,))


def test_both_off_hold_both_edges_at_the_safe_temperatures():
    coord, hass, scheduler = _two(away_strategy_main="off_away_vacation", away_strategy_second="off_away_vacation")
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.safety_hold_now() == SafetyHold(heat=True, cool=True, reasons=(sr.HOLD_AWAY_OFF,))
    th = active_thresholds_for(coord)
    assert float(th["heat"]) == 60.0


def test_live_change_applies_at_once():
    coord, hass, scheduler = _two(heat_source="second")
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    with scheduler.installed():
        coord.away_off.apply_choice({**coord.config, "away_strategy_second": "off_away_vacation"})
        scheduler.advance_by(1)
    assert coord.automation_engine.source_router.hold(BOILER, sr.HOLD_AWAY_OFF).reason == sr.HOLD_AWAY_OFF
    assert ("set_hvac_mode", "off") in _to(hass, BOILER, start)


@pytest.mark.parametrize("policy", ["immediate", "if_needed", "never"])
def test_daikin_outage_starts_the_boiler_only_below_the_safety_minimum(policy):
    coord, hass, scheduler = _two(away_strategy_second="off_away_vacation", backup_takeover=policy)
    _occupancy(coord, scheduler, "vacation")
    with scheduler.installed():
        hass.states.async_set(BOILER, "off", {"current_temperature": 64.0, "hvac_modes": BOILER_MODES})
        scheduler.advance_by(1)
        start = len(hass.action_log)
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(1)
        scheduler.advance_by(200)  # well past the strict wait
        # 64 °F: above the safe 60, the boiler stays off whatever the Backup takeover choice
        hass.states.async_set(BOILER, "off", {"current_temperature": 63.0, "hvac_modes": BOILER_MODES})
        scheduler.advance_by(1)
    assert ("set_hvac_mode", "heat") not in _to(hass, BOILER, start)
    assert ("set_temperature", "heat") not in _to(hass, BOILER, start)
    with scheduler.installed():
        hass.states.async_set(BOILER, "off", {"current_temperature": 59.0, "hvac_modes": BOILER_MODES})
        scheduler.advance_by(1)
        scheduler.advance_by(60)
    ae = coord.automation_engine
    assert BOILER in ae.source_router.lifted()
    sent = _to(hass, BOILER, start)
    assert any(m == "heat" for _s, m in sent), sent
    assert any("lowest safe" in n or "60" in n for n in _notices(hass, start))
    # the Daikin is back: the boiler goes back to Off
    mark = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(
            DAIKIN, "off", {"current_temperature": 59.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0}
        )
        scheduler.advance_by(1)
        scheduler.advance_by(5)
    assert BOILER not in ae.source_router.lifted()
    assert ("set_hvac_mode", "off") in _to(hass, BOILER, mark)


# ------------------------------------------------------------------------------------------------- one thermostat


def test_single_thermostat_off_on_vacation_is_held_at_the_safe_temperatures():
    coord, hass, scheduler = _one(away_strategy_main="off_vacation")
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.safety_hold_now() == SafetyHold(heat=True, cool=True, reasons=(sr.HOLD_AWAY_OFF,))
    th = active_thresholds_for(coord)
    assert (float(th["heat"]), float(th["cool"])) == (60.0, 85.0)
    sent = [a for a in hass.action_log if a["domain"] == "climate" and a["service"] == "set_temperature"]
    assert sent and float(sent[-1]["data"]["temperature"]) == 60.0


def test_single_thermostat_off_on_vacation_only_is_the_away_band_while_away():
    coord, hass, scheduler = _one(away_strategy_main="off_vacation")
    _occupancy(coord, scheduler, "away")
    assert coord.automation_engine.safety_hold_now() is None


def test_guests_never_hold():
    coord, hass, scheduler = _one(away_strategy_main="off_away_vacation")
    _occupancy(coord, scheduler, "guest")
    assert coord.automation_engine.safety_hold_now() is None


def test_single_thermostat_off_with_no_safety_limits_is_held_at_the_vacation_temperatures():
    from custom_components.climate_advisor.setpoint_combinations import vacation_edges

    coord, hass, scheduler, _events = build_headless_coordinator(
        config={"fan_mode": "disabled", "away_strategy_main": "off_vacation"},
        climate_entity=DAIKIN,
        climate_state="heat",
        climate_attributes={"current_temperature": 68.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    _occupancy(coord, scheduler, "vacation")
    assert coord.automation_engine.safety_hold_now() == SafetyHold(heat=True, cool=True, reasons=(sr.HOLD_AWAY_OFF,))
    heat_f, cool_f = vacation_edges(coord.config)
    th = active_thresholds_for(coord)
    assert (float(th["heat"]), float(th["cool"])) == (heat_f, cool_f)
