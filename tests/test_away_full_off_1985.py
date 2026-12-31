"""Issue #1985: "Completely off" while nobody is home: the thermostat never starts, whatever the room does.

Occupant story: the house is drained for the winter and the boiler must not run at all until somebody is back.
Completely off is an extra choice per thermostat, never the default. The thermostat is turned off and Climate Advisor
never starts it while nobody is home: not past a safe temperature, not as a backup, not for a high-cost pre-heat, not
for its blower. The form asks twice and Status names what is left without protection.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from custom_components.climate_advisor import i18n
from custom_components.climate_advisor import safety_hold as sh
from custom_components.climate_advisor import source_router as sr
from custom_components.climate_advisor import zone_capability as zc
from custom_components.climate_advisor.chart_data import extract_historical_target_band
from custom_components.climate_advisor.chart_log import _bucket_hold
from custom_components.climate_advisor.coordinator import dt_util
from custom_components.climate_advisor.setpoint_combinations import WARN_AWAY_FULL_OFF, away_full_off_warnings
from tests.test_away_off_1985 import (
    BOILER,
    BOILER_MODES,
    DAIKIN,
    SPLIT_MODES,
    _cold_day,
    _notices,
    _occupancy,
    _one,
    _to,
    _two,
)
from tests.test_away_off_blank_limits_1985 import _ENTRY, _flow

FULL = "full_off_away_vacation"
FULL_VAC = "full_off_vacation"


def _starts(hass, entity, start=0):
    """Everything sent to ``entity`` that would start it."""
    return [
        a
        for a in hass.action_log[start:]
        if a["domain"] == "climate"
        and a["data"].get("entity_id") == entity
        and a["service"] in ("set_hvac_mode", "set_temperature", "turn_on", "toggle")
        and a["data"].get("hvac_mode") != "off"
    ]


def _room(hass, scheduler, entity, temp, modes, state="off", wait=1):
    with scheduler.installed():
        hass.states.async_set(entity, state, {"current_temperature": temp, "hvac_modes": modes, "temperature": 68.0})
        scheduler.advance_by(wait)


def _status(coord) -> str:
    coded = coord.away_off.status_line()
    assert coded is not None
    return i18n.render_en(coded.msg)


# ------------------------------------------------------------------------------------------------- the choice itself


@pytest.mark.parametrize(
    ("strategy", "away", "vacation"),
    [("setback", False, False), ("off_away_vacation", False, False), (FULL_VAC, False, True), (FULL, True, True)],
)
def test_when_a_choice_means_completely_off(strategy, away, vacation):
    assert sh.full_off_while(strategy, "away") is away
    assert sh.full_off_while(strategy, "vacation") is vacation
    assert sh.full_off_while(strategy, "home") is False
    assert sh.full_off_while(strategy, "guest") is False


def test_an_unknown_stored_choice_is_the_away_temperatures():
    assert sh.away_strategy({"away_strategy_main": "from_a_newer_version"}, "away_strategy_main") == "setback"


# ------------------------------------------------------------------------------------------------- one thermostat


@pytest.mark.parametrize(("strategy", "mode"), [(FULL, "away"), (FULL, "vacation"), (FULL_VAC, "vacation")])
def test_a_single_thermostat_is_turned_off_and_never_started(strategy, mode):
    coord, hass, scheduler = _one(away_strategy_main=strategy)
    _occupancy(coord, scheduler, mode)
    ae = coord.automation_engine
    assert ("set_hvac_mode", "off") in _to(hass, DAIKIN)
    assert ae.full_off_now() == frozenset({DAIKIN})
    assert ae.safety_hold_now() is None  # nothing is held at a safe temperature
    start = len(hass.action_log)
    for temp in (59.0, 45.0, 34.0, 95.0):  # far past both safe temperatures (60 / 85)
        _room(hass, scheduler, DAIKIN, temp, SPLIT_MODES, wait=1800)
        with scheduler.installed():
            asyncio.run(coord.occupancy.run_handler(mode))
            asyncio.run(ae.apply_classification(coord._current_classification))
            scheduler.advance_by(1)
    assert _starts(hass, DAIKIN, start) == []


def test_vacation_only_leaves_away_alone():
    coord, hass, scheduler = _one(away_strategy_main=FULL_VAC)
    _occupancy(coord, scheduler, "away")
    assert coord.automation_engine.full_off_now() == frozenset()
    assert coord.automation_engine.away_off_view() is None


def test_the_away_timer_comes_first():
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "away", timer_fired=False)
    assert coord.automation_engine.full_off_now() == frozenset()


def test_coming_home_brings_comfort_back():
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    _room(hass, scheduler, DAIKIN, 50.0, SPLIT_MODES)
    start = len(hass.action_log)
    _occupancy(coord, scheduler, "home")
    ae = coord.automation_engine
    assert ae.full_off_now() == frozenset()
    sent = _starts(hass, DAIKIN, start)
    assert sent and sent[-1]["data"].get("temperature") == pytest.approx(70.0, abs=3.0)


def test_the_choice_applies_at_once_while_away():
    coord, hass, scheduler = _one()
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    with scheduler.installed():
        coord.away_off.apply_choice({**coord.config, "away_strategy_main": FULL})
        scheduler.advance_by(1)
    assert ("set_hvac_mode", "off") in _to(hass, DAIKIN, start)


def _published(coord) -> None:
    """What Status, "For you" and the assistant read, as a cycle left it before the change."""
    coord.data = {
        "automation_status": coord.status.automation_status(),
        "next_human_action": "old",
        "occupancy_mode": coord._occupancy_mode,
    }


def _no_refresh(coord, monkeypatch) -> list[int]:
    asked: list[int] = []

    async def _refresh() -> None:
        asked.append(1)

    monkeypatch.setattr(coord, "async_request_refresh", _refresh)
    monkeypatch.setattr(coord, "async_update_listeners", lambda: None)
    return asked


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
def test_status_follows_the_new_choice_at_once(monkeypatch, unit):
    coord, hass, scheduler = _one(temp_unit=unit)
    _occupancy(coord, scheduler, "vacation")
    _published(coord)
    asked = _no_refresh(coord, monkeypatch)
    with scheduler.installed():
        coord.away_off.apply_choice({**coord.config, "away_strategy_main": FULL})
        scheduler.advance_by(1)
    assert coord.data["automation_status"].code == "away_full_off"
    assert asked == []  # only what is shown is refreshed: the day is not planned again


async def _toggle(coord, mode: str) -> None:
    coord.occupancy.mode_from_toggles = lambda: mode
    await coord.occupancy.apply_confirmed_change("input_boolean.anyone_home")


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize("strategy", [FULL, "setback"])
def test_status_follows_who_is_home_at_once(monkeypatch, unit, strategy):
    """Coming home kept "completely off while nobody is home" on Status until the next 30-minute cycle."""
    coord, hass, scheduler = _one(away_strategy_main=strategy, temp_unit=unit)
    _cold_day(coord)
    _published(coord)
    asked = _no_refresh(coord, monkeypatch)
    for mode in ("vacation", "home", "away", "guest", "away", "vacation", "home"):
        start = len(hass.action_log)
        asked.clear()
        with scheduler.installed():
            asyncio.run(_toggle(coord, mode))
        assert asked == []  # the day is not planned again
        assert coord.data["occupancy_mode"] == mode
        assert str(coord.data["automation_status"]) == str(coord.status.automation_status())
        assert coord.data["next_human_action"] != "old"
        assert len(_to(hass, DAIKIN, start)) <= 2, mode  # the change's own commands only
        if mode == "away":  # the setback comes with the away timer
            assert coord.data["automation_status"].code != "away_full_off"
            with scheduler.installed():
                scheduler.advance_by(16 * 60)
            assert str(coord.data["automation_status"]) == str(coord.status.automation_status())
        if strategy == FULL and mode in ("away", "vacation"):
            assert coord.data["automation_status"].code == "away_full_off"


@pytest.mark.parametrize("mode", ["away", "vacation"])
def test_for_you_does_not_claim_the_house_is_steady(mode):
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, mode)
    said = coord.status.next_action(coord._current_classification, ae=coord.automation_engine)
    assert said.code == "away_full_off"
    assert "completely off while nobody is home" in said and "no protection" in said


def test_for_you_names_the_thermostat_that_stopped_responding():
    coord, hass, scheduler = _two(away_strategy_second=FULL)
    _occupancy(coord, scheduler, "away")
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(1)
    said = coord.status.next_action(coord._current_classification, ae=coord.automation_engine)
    assert said.code == "away_full_off_outage"
    assert not said.startswith("Nothing needs you")


def _hours(coord) -> list[dict]:
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    return [{"datetime": (now + timedelta(hours=h)).isoformat(), "temperature": 30.0} for h in range(24)]


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
def test_the_chart_has_no_band_while_everything_is_off(unit):
    coord, hass, scheduler = _one(away_strategy_main=FULL, temp_unit=unit)
    with scheduler.installed():
        assert coord.chart.display_band(dt_util.now(), None, _hours(coord))
        assert "band_off" not in coord.chart.row_context()
    _occupancy(coord, scheduler, "vacation")
    with scheduler.installed():
        now = dt_util.now()
        assert coord.chart.display_band(now, None, _hours(coord)) == []
        assert coord.chart.row_context()["band_off"] is True
        assert coord.target_band.build(now, None, _hours(coord))  # what the forecast and the score read stays


def test_the_chart_keeps_the_band_of_the_thermostat_that_still_works():
    coord, hass, scheduler = _two(away_strategy_second=FULL)
    _occupancy(coord, scheduler, "vacation")
    with scheduler.installed():
        assert coord.chart.display_band(dt_util.now(), None, _hours(coord))
        assert "band_off" not in coord.chart.row_context()


def test_past_hours_without_a_band_stay_without_one():
    on = {"ts": "2026-01-10T10:00:00+00:00", "lower": 60.0, "upper": 80.0}
    off = {**on, "ts": "2026-01-10T11:00:00+00:00", "band_off": True}
    assert extract_historical_target_band([on, off])[1] == {"ts": off["ts"], "lower": None, "upper": None}
    assert _bucket_hold([off, off]) == {"band_off": True}
    assert _bucket_hold([on, off]) == {}


@pytest.mark.parametrize("live", ["heat", "cool", "fan_only", "dry"])
def test_whatever_mode_it_is_in_it_is_turned_off(live):
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _room(hass, scheduler, DAIKIN, 68.0, SPLIT_MODES, state=live)
    start = len(hass.action_log)
    _occupancy(coord, scheduler, "vacation")
    assert ("set_hvac_mode", "off") in _to(hass, DAIKIN, start)


# ----------------------------------------------------------------------------------- nothing gets past the last line


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("set_hvac_mode", {"hvac_mode": "heat"}),
        ("set_hvac_mode", {"hvac_mode": "fan_only"}),
        ("set_temperature", {"temperature": 68.0, "hvac_mode": "heat"}),
        ("set_temperature", {"temperature": 68.0}),
        ("turn_on", {}),
        ("toggle", {}),
    ],
)
def test_no_command_that_starts_it_is_sent(service, data):
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae._refuse_full_off_start("climate", service, {"entity_id": DAIKIN, **data}) is True
    assert ae._refuse_full_off_start("climate", "set_hvac_mode", {"entity_id": DAIKIN, "hvac_mode": "off"}) is False
    assert ae._refuse_full_off_start("climate", "set_fan_mode", {"entity_id": DAIKIN, "fan_mode": "auto"}) is False
    assert ae._refuse_full_off_start("fan", "turn_on", {"entity_id": "fan.whole_house"}) is False
    start = len(hass.action_log)
    with scheduler.installed():
        asyncio.run(ae._set_temperature(68.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
    assert _starts(hass, DAIKIN, start) == []


def test_its_blower_is_not_started():
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert "completely off" in str(ae.fan_owner._hvac_fan_restriction_verdict())
    start = len(hass.action_log)
    with scheduler.installed():
        assert not asyncio.run(ae.fan_owner.command_blower_trial(DAIKIN, True))
        assert not asyncio.run(ae.command_fireplace_circulation(True))
    assert [a for a in hass.action_log[start:] if a["domain"] == "climate"] == []


# ------------------------------------------------------------------------------------------------- two thermostats


def test_the_other_thermostat_carries_on_as_today():
    coord, hass, scheduler = _two(away_strategy_second=FULL, heat_source="second")
    start = len(hass.action_log)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.source_router.hold(BOILER, sr.HOLD_FULL_OFF) is not None
    assert ae.source_router.hold(BOILER, sr.HOLD_AWAY_OFF) is None
    assert ("set_hvac_mode", "off") in _to(hass, BOILER, start)
    assert ae.climate_entity == DAIKIN
    assert _starts(hass, DAIKIN, start)
    view = ae.away_off_view()
    assert view["full_off"] == [BOILER] and view["unprotected"] == [] and view["held"] is None
    assert "completely off while nobody is home" in _status(coord)
    assert "no protection" not in _status(coord)


def test_a_heat_only_other_thermostat_leaves_cooling_unprotected():
    coord, hass, scheduler = _two(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.away_off_view()["unprotected"] == ["cool"]
    assert ae.zone_service().reason("cool") == zc.REASON_AWAY_OFF
    assert "no protection from overheating" in _status(coord)
    start = len(hass.action_log)
    _room(hass, scheduler, BOILER, 95.0, BOILER_MODES, wait=1800)
    _room(hass, scheduler, DAIKIN, 95.0, SPLIT_MODES, wait=1800)
    assert _starts(hass, DAIKIN, start) == []


def test_off_and_completely_off_hold_only_the_first_at_the_safe_temperatures():
    coord, hass, scheduler = _two(away_strategy_main="off_away_vacation", away_strategy_second=FULL)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.full_off_now() == frozenset({BOILER})
    held = ae.safety_hold_now()
    assert held is not None and held.heat and held.cool


def test_both_completely_off_start_nothing():
    coord, hass, scheduler = _two(away_strategy_main=FULL, away_strategy_second=FULL)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.away_off_view()["unprotected"] == ["heat", "cool"]
    assert _status(coord) == "completely off while nobody is home — no protection from freezing or overheating"
    start = len(hass.action_log)
    for temp in (45.0, 95.0):
        _room(hass, scheduler, DAIKIN, temp, SPLIT_MODES, wait=1800)
        _room(hass, scheduler, BOILER, temp, BOILER_MODES, wait=1800)
    assert _starts(hass, DAIKIN, start) == [] and _starts(hass, BOILER, start) == []


@pytest.mark.parametrize("policy", ["immediate", "if_needed", "never"])
def test_an_outage_never_starts_it_and_says_so_once(policy):
    coord, hass, scheduler = _two(away_strategy_second=FULL, backup_takeover=policy)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(1)
        scheduler.advance_by(900)
    for temp in (59.0, 45.0, 34.0):
        _room(hass, scheduler, BOILER, temp, BOILER_MODES, wait=1800)
    ae = coord.automation_engine
    assert BOILER not in ae.source_router.lifted()
    assert _starts(hass, BOILER, start) == []
    # one notice (sent to each channel)
    told = [n for n in _notices(hass, start) if "completely off" in n]
    assert len(set(told)) == 1 and len(told) <= 2 and "freeze" in told[0]
    assert "will not start" in _status(coord)


# ------------------------------------------------------------------------------------------------------- the forms


def test_the_form_asks_twice():
    flow, captured = _flow({**_ENTRY, "safety_heat": 55.0, "safety_cool": 85.0})
    first = asyncio.run(flow.async_step_occupancy({"away_strategy_main": FULL}))
    assert first["errors"] == {"away_strategy_main": WARN_AWAY_FULL_OFF}
    assert "data" not in captured
    second = asyncio.run(flow.async_step_occupancy({"away_strategy_main": FULL}))
    assert second["step_id"] == "init"
    assert captured["data"]["away_strategy_main"] == FULL


def test_only_completely_off_choices_warn():
    assert away_full_off_warnings({"away_strategy_main": "off_vacation"}) == {}
    assert away_full_off_warnings({}) == {}
    assert away_full_off_warnings({"away_strategy_second": FULL_VAC}) == {"away_strategy_second": WARN_AWAY_FULL_OFF}


# ------------------------------------------------------------------------------------- the rest of the day's machinery


def test_the_activity_line_says_completely_off_and_shows_no_temperatures():
    from custom_components.climate_advisor import ai_skills_context as ctx

    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "away")
    (event,) = [e for e in coord._event_log if e.get("type") == "occupancy_setback"]
    assert event["sources_full_off"] == ["main"]
    label, settings = ctx._render_occupancy_setback(event, "fahrenheit")
    assert i18n.render_en(label) == "Occupancy setback (away); main thermostat completely off"
    assert settings == ""


def test_no_high_cost_pre_heat_and_nothing_is_judged_as_missed():
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    service = coord.automation_engine.zone_service()
    # neither planned for (serves) nor judged by the watchdog (defends)
    assert not any(service.serves(f) or service.defends(f) for f in ("heat", "cool"))
    assert coord.tou.bank_allowed("heat") is False
    assert coord.tou.bank_allowed("cool") is False


def test_turned_on_by_hand_it_is_respected_then_turned_off_again():
    coord, hass, scheduler = _one(away_strategy_main=FULL, manual_grace_seconds=1800)
    _occupancy(coord, scheduler, "vacation")
    with scheduler.installed():
        scheduler.advance_by(600)
        start = len(hass.action_log)
        hass.states.async_set(
            DAIKIN, "heat", {"current_temperature": 58.0, "hvac_modes": SPLIT_MODES, "temperature": 66.0}
        )
        scheduler.advance_by(1500)
        assert ("set_hvac_mode", "off") not in _to(hass, DAIKIN, start)
        scheduler.advance_by(3600)
        asyncio.run(coord.occupancy.run_handler("vacation"))
        scheduler.advance_by(1)
    assert _starts(hass, DAIKIN, start) == []
    assert ("set_hvac_mode", "off") in _to(hass, DAIKIN, start)


def test_a_single_thermostat_dropping_out_is_still_reported():
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(1)
        scheduler.advance_by(3600)
    assert any(DAIKIN in n and "responding" in n for n in _notices(hass, start)), _notices(hass, start)


def test_leaving_during_the_switch_back_wait_hands_the_job_back_at_once():
    """The backup has the job, the main one answers again and waits; everyone leaves and the backup is completely
    off: the main one takes over now instead of leaving the house without heating for the rest of the wait."""
    coord, hass, scheduler = _two(away_strategy_second=FULL, backup_takeover="immediate")
    _occupancy(coord, scheduler, "home")
    ae = coord.automation_engine
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(1)
        scheduler.advance_by(200)
        assert ae.source_router.lead == BOILER
        hass.states.async_set(
            DAIKIN, "off", {"current_temperature": 58.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0}
        )
        scheduler.advance_by(1)
    assert coord.sources.switch_back.waiting
    start = len(hass.action_log)
    _occupancy(coord, scheduler, "vacation")
    assert ae.climate_entity == DAIKIN
    assert _starts(hass, DAIKIN, start) and _starts(hass, BOILER, start) == []


def test_a_completely_off_thermostat_that_comes_back_is_not_started():
    coord, hass, scheduler = _two(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(1)
        scheduler.advance_by(900)
        hass.states.async_set(
            DAIKIN, "heat", {"current_temperature": 50.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0}
        )
        scheduler.advance_by(1)
        scheduler.advance_by(1800)
    assert not coord.sources.switch_back.waiting
    assert _starts(hass, DAIKIN, start) == []


# ----------------------------------------------------------------------------------- with Start early and linked zones


@pytest.mark.parametrize("mode", ["away", "vacation"])
def test_start_early_never_starts_it_while_nobody_is_home(mode):
    from datetime import timedelta

    from tests.test_start_early_live import TEN, Zone

    zone = Zone({"away_strategy_main": FULL}, start=TEN - timedelta(minutes=55), indoor=55.0)
    zone.c.automation_engine._current_classification = zone.c._current_classification
    _occupancy(zone.c, zone.clock, mode)
    entity = zone.c.config["climate_entity"]
    ae = zone.c.automation_engine
    assert ae.full_off_now() == frozenset({entity})
    start = len(zone.hass.action_log)
    zone.to(TEN + timedelta(minutes=30))  # through the early start and into the comfort period itself
    assert zone.early.running is None
    assert _starts(zone.hass, entity, start) == []
    # back home during the period: its comfort temperature, at once
    _occupancy(zone.c, zone.clock, "home")
    assert ae.full_off_now() == frozenset()
    assert _starts(zone.hass, entity, start)


def test_a_linked_room_zone_sees_no_heating_from_a_completely_off_main_zone():
    from custom_components.climate_advisor import linked_zones as lz

    main, main_hass, main_clock = _one(away_strategy_main=FULL)
    _occupancy(main, main_clock, "vacation")
    room, room_hass, room_clock = _one()
    room._linked_main = lambda: main
    before = (len(main_hass.action_log), len(room_hass.action_log))
    columns = room.chart.neighbour_columns()
    assert columns[lz.ROW_DUTY] == 0.0 and columns[lz.ROW_TEMP] is not None
    with room_clock.installed():
        room._neighbour_forecast(room_clock.now())
    # reading its main zone commands nothing, on either side
    assert (len(main_hass.action_log), len(room_hass.action_log)) == before
    assert main.automation_engine.full_off_now() == frozenset({DAIKIN})


def test_a_linked_room_zone_keeps_its_own_when_away_choice():
    from custom_components.climate_advisor import linked_zones as lz

    assert not {"away_strategy_main", "away_strategy_second"} & set(lz.FOLLOWED_KEYS)
