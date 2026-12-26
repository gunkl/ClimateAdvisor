"""Issue #1985: "Off, restarts past a safe temperature" while nobody is home.

Occupant story (Sergio): on vacation his Daikins must really be off, because in heat at the lowest safe temperature
their compressors keep starting and stopping. The house must still not freeze: once the room is below the lowest safe
temperature (60 °F here) the thermostat is started and holds it, and it is really off again when the room is back
inside. Past the highest (85 °F) it cools. Nothing restarts it while Home Assistant or Wi-Fi is down, so the form asks
twice and the Status tab shows the warning triangle.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor import ai_skills_context as ctx
from custom_components.climate_advisor import i18n
from custom_components.climate_advisor import safety_hold as sh
from custom_components.climate_advisor import setpoint_combinations as sc
from custom_components.climate_advisor import source_router as sr
from custom_components.climate_advisor.api import _away_off_warnings_payload
from tests.test_away_full_off_1985 import _starts, _status
from tests.test_away_off_1985 import BOILER, BOILER_MODES, DAIKIN, SPLIT_MODES, _notices, _occupancy, _one, _to, _two
from tests.test_away_off_blank_limits_1985 import _ENTRY, _flow

RESTART = "off_restart_away_vacation"
RESTART_VAC = "off_restart_vacation"
FULL = "full_off_away_vacation"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
BOTH = frozenset({"heat", "cool"})


def _read(coord, hass, scheduler, temp, *, entity=DAIKIN, modes=None, wait=1, state=None):
    """The thermostat reports ``temp`` in the mode it is in (its last commanded one), and time passes."""
    live = state or hass.states.get(entity).state
    with scheduler.installed():
        attrs = {"hvac_modes": modes or (BOILER_MODES if entity == BOILER else SPLIT_MODES), "temperature": 68.0}
        if temp is not None:
            attrs["current_temperature"] = temp
        hass.states.async_set(entity, live, attrs)
        scheduler.advance_by(1)
        asyncio.run(coord._async_source_hold_check("test"))
        scheduler.advance_by(wait)


def _sent(hass, entity, start=0):
    """``(mode, temperature)`` of each climate command to ``entity``."""
    return [
        (a["data"].get("hvac_mode"), a["data"].get("temperature"))
        for a in hass.action_log[start:]
        if a["domain"] == "climate" and a["data"].get("entity_id") == entity
    ]


def _rows(coord):
    return [e for e in coord._event_log if e.get("type") == "occupancy_setback"]


# ------------------------------------------------------------------------------------------------- the pure rule


@pytest.mark.parametrize(
    ("strategy", "away", "vacation"),
    [("setback", False, False), ("off_vacation", False, False), (FULL, False, False)]
    + [(RESTART_VAC, False, True), (RESTART, True, True)],
)
def test_when_a_choice_restarts(strategy, away, vacation):
    assert sh.restart_while(strategy, "away") is away
    assert sh.restart_while(strategy, "vacation") is vacation
    assert not sh.restart_while(strategy, "home") and not sh.restart_while(strategy, "guest")
    if vacation:
        assert sh.off_while(strategy, "vacation") and not sh.full_off_while(strategy, "vacation")


def _next(prev, room, *, after=0.0, can=BOTH, guarded=frozenset()):
    return sh.next_restart(
        prev,
        room_f=room,
        limits_f=(60.0, 85.0),
        can_start=can,
        guarded=guarded,
        now=NOW + timedelta(seconds=after),
        min_on_s=600.0,
    )


@pytest.mark.parametrize(
    ("room", "families", "why"),
    [
        (59.9, {"heat"}, "low"),
        (60.0, set(), None),
        (72.0, set(), None),
        (85.0, set(), None),
        (85.1, {"cool"}, "high"),
        (None, {"heat", "cool"}, "unread"),
    ],
)
def test_the_room_alone_decides_at_first(room, families, why):
    state = _next(None, room)
    assert state.families == families and state.why == why


@pytest.mark.parametrize(("start", "inside", "back"), [(59.0, 61.7, 61.8), (86.0, 83.3, 83.2)])
def test_it_stops_only_well_inside_and_not_before_the_least_time(start, inside, back):
    on = _next(None, start)
    assert _next(on, back, after=599) == on
    assert _next(on, inside, after=3600) == on
    assert _next(on, back, after=600).families == frozenset()


def test_past_the_other_side_it_changes_over_after_the_least_time():
    on = _next(None, 59.0)
    assert _next(on, 86.0, after=599) == on
    assert _next(on, 86.0, after=600).families == {"cool"}


def test_a_missing_reading_waits_for_the_confirmation_then_starts():
    off = _next(None, 70.0)
    gap = _next(off, None, after=10)
    assert not gap.families
    assert not _next(gap, None, after=10 + sr.SOURCE_FAILOVER_CONFIRM_S - 1).families
    assert _next(gap, None, after=10 + sr.SOURCE_FAILOVER_CONFIRM_S).why == "unread"
    # a blip starts nothing, and the next gap is confirmed anew
    assert _next(gap, 70.0, after=60) == sh.RestartState()


def test_a_missing_reading_never_stops_a_run():
    on = _next(None, 59.0)
    assert _next(on, None, after=9999) == on


def test_a_reading_that_is_back_decides_again():
    blind = _next(None, None)
    assert _next(blind, 59.0, after=5).why == "low"
    assert _next(blind, 70.0, after=5) == blind
    assert not _next(blind, 70.0, after=600).families


def test_another_thermostat_that_can_do_the_job_ends_it():
    on = _next(None, 59.0)
    assert _next(on, 50.0, after=600, can=frozenset({"cool"}), guarded=frozenset({"heat"})).families == frozenset()
    assert not _next(None, 50.0, can=frozenset({"cool"}), guarded=frozenset({"heat"})).families


# ------------------------------------------------------------------------------------------------- one thermostat


@pytest.mark.parametrize(("strategy", "mode"), [(RESTART, "away"), (RESTART, "vacation"), (RESTART_VAC, "vacation")])
def test_really_off_inside_the_safe_temperatures(strategy, mode):
    coord, hass, scheduler = _one(away_strategy_main=strategy)
    _occupancy(coord, scheduler, mode)
    ae = coord.automation_engine
    assert hass.states.get(DAIKIN).state == "off" or ("set_hvac_mode", "off") in _to(hass, DAIKIN)
    assert ae.full_off_now() == {DAIKIN} and ae.safety_hold_now() is None and ae.nothing_runs_away(mode)
    start = len(hass.action_log)
    for temp in (66.0, 61.0, 60.0):
        _read(coord, hass, scheduler, temp, state="off", wait=1800)
    assert _starts(hass, DAIKIN, start) == []
    assert _status(coord) == "off while nobody is home — restarts if the room goes below 60°F or above 85°F"


def test_below_the_lowest_safe_temperature_it_heats_to_it_and_stops_again():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 59.0, state="off")
    sent = [s for s in _sent(hass, DAIKIN, start) if s[1] is not None]
    assert sent and sent[-1][1] == pytest.approx(60.0, abs=0.6)
    assert ("set_hvac_mode", "heat") in _to(hass, DAIKIN, start) or sent[-1][0] == "heat"
    assert not any(m == "cool" for m, _t in _sent(hass, DAIKIN, start))
    ae = coord.automation_engine
    assert ae.full_off_now() == frozenset() and ae.full_off_families() == {"cool"}
    assert _status(coord).startswith("restarted while nobody is home — the room went below 60°F")
    # inside the margin, and before the least time: it keeps running
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 62.5, state="heat", wait=60)
    _read(coord, hass, scheduler, 61.0, state="heat", wait=1200)
    assert ("set_hvac_mode", "off") not in _to(hass, DAIKIN, start)
    _read(coord, hass, scheduler, 62.0, state="heat")
    assert ("set_hvac_mode", "off") in _to(hass, DAIKIN, start)
    assert ae.full_off_now() == {DAIKIN}


def test_above_the_highest_safe_temperature_it_cools():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    # a cold day (heating family) with an overheated house: still only cooling may start
    _read(coord, hass, scheduler, 86.0, state="off")
    sent = _sent(hass, DAIKIN, start)
    assert any(m == "cool" for m, _t in sent) and not any(m == "heat" for m, _t in sent)
    assert [t for _m, t in sent if t is not None][-1] == pytest.approx(85.0, abs=0.6)
    assert coord.automation_engine.full_off_families() == {"heat"}
    assert "above 85°F" in _status(coord)
    _read(coord, hass, scheduler, 83.0, state="cool", wait=700)
    _read(coord, hass, scheduler, 83.0, state="cool")
    assert coord.automation_engine.full_off_now() == {DAIKIN}


def _hot_day(coord):
    from custom_components.climate_advisor.classifier import DayClassification

    c = DayClassification(
        day_type="hot",
        trend_direction="stable",
        trend_magnitude=0.0,
        today_high=98.0,
        today_low=70.0,
        tomorrow_high=98.0,
        tomorrow_low=70.0,
    )
    coord._current_classification = c
    coord.automation_engine._current_classification = c


def test_a_cold_house_on_a_cooling_day_is_heated_never_cooled():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _hot_day(coord)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 58.0, state="off")
    sent = _sent(hass, DAIKIN, start)
    assert any(m == "heat" for m, _t in sent) and not any(m == "cool" for m, _t in sent)


def test_no_rapid_cycling_around_the_limit():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    _read(coord, hass, scheduler, 59.5, state="off")
    start = len(hass.action_log)
    for i in range(24):  # two hours of a sensor that moves around the limit
        _read(coord, hass, scheduler, 59.5 if i % 2 else 60.9, state="heat", wait=300)
    assert ("set_hvac_mode", "off") not in _to(hass, DAIKIN, start)


def test_vacation_only_keeps_the_away_temperatures_when_away():
    coord, hass, scheduler = _one(away_strategy_main=RESTART_VAC)
    _occupancy(coord, scheduler, "away")
    ae = coord.automation_engine
    assert ae.full_off_now() == frozenset() and ae.away_off_view() is None and coord.away_off_warnings() == []


def test_the_away_timer_comes_first():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "away", timer_fired=False)
    assert coord.automation_engine.full_off_now() == frozenset()


@pytest.mark.parametrize("back", ["home", "guest"])
def test_home_and_guests_end_it_at_once(back):
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    _occupancy(coord, scheduler, back)
    ae = coord.automation_engine
    assert ae.full_off_now() == frozenset() and ae._away_restart is None
    assert _starts(hass, DAIKIN, start)[-1]["data"].get("temperature") == pytest.approx(70.0, abs=3.0)


def test_a_missing_reading_lets_the_thermostat_guard_the_house_by_itself():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    _read(coord, hass, scheduler, None, state="off", wait=60)
    assert _starts(hass, DAIKIN, start) == []
    with scheduler.installed():  # no further report: the confirmation's own timer
        scheduler.advance_by(120)
    sent = _sent(hass, DAIKIN, start)
    assert any(m == "heat" for m, _t in sent)
    assert [t for _m, t in sent if t is not None][-1] == pytest.approx(60.0, abs=0.6)
    hold = coord.automation_engine.safety_hold_now()
    assert hold.heat and hold.cool  # exactly today's Off
    assert "the room temperature cannot be read" in _status(coord)
    _read(coord, hass, scheduler, 66.0, state="heat", wait=700)
    _read(coord, hass, scheduler, 66.0, state="heat")
    assert coord.automation_engine.full_off_now() == {DAIKIN}


def test_after_a_restart_only_the_room_temperature_counts():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    _read(coord, hass, scheduler, 59.0, state="off")
    ae = coord.automation_engine
    assert ae._away_restart.families == {"heat"}
    saved = ae.get_serializable_state()
    assert not any("restart" in str(k) and "away" in str(k) for k in saved)
    ae._away_restart = None  # a new process
    hass.states.async_set(DAIKIN, "heat", {"current_temperature": 60.5, "hvac_modes": SPLIT_MODES})
    assert ae.full_off_now() == {DAIKIN}
    hass.states.async_set(DAIKIN, "heat", {"current_temperature": 59.0, "hvac_modes": SPLIT_MODES})
    assert ae.full_off_now() == frozenset()


def test_an_open_window_keeps_heating_off_and_it_starts_after_the_window_closes():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    ae._paused_by_door = True
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 50.0, state="off", wait=1800)
    assert _starts(hass, DAIKIN, start) == [] and ae.full_off_now() == {DAIKIN}
    ae._paused_by_door = False
    _read(coord, hass, scheduler, 50.0, state="off")
    assert _starts(hass, DAIKIN, start)


def test_observe_only_sends_nothing():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    coord.automation_engine.dry_run = True
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 50.0, state="off", wait=1800)
    assert _sent(hass, DAIKIN, start) == []


def test_an_arrival_window_ends_it(monkeypatch):
    from custom_components.climate_advisor import automation as am

    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    _read(coord, hass, scheduler, 59.0, state="off")
    ae = coord.automation_engine
    monkeypatch.setattr(am, "arrival_span", lambda *_a, **_k: object())
    assert ae.full_off_now() == frozenset() and ae.full_off_families() == frozenset()
    assert ae.step_away_restart() == (None, False) and ae._away_restart is None


def test_a_change_by_hand_is_respected():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    _read(coord, hass, scheduler, 66.0, state="off")
    ae._manual_override_active = True
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 55.0, state="off")
    assert _sent(hass, DAIKIN, start) == [] and ae._manual_override_active
    ae._manual_override_active = False
    _read(coord, hass, scheduler, 55.0, state="off")
    assert _starts(hass, DAIKIN, start)


@pytest.mark.parametrize("room", [66.0, 59.0])
def test_no_high_cost_pre_heat(room):
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    _read(coord, hass, scheduler, room, state="off")
    assert coord._tou_bank_family_allowed("heat") is False and coord._tou_bank_family_allowed("cool") is False


def test_blank_safe_temperatures_use_the_vacation_ones():
    coord, hass, scheduler = _one(
        away_strategy_main=RESTART, safety_heat=None, safety_cool=None, vacation_heat=56.0, vacation_cool=88.0
    )
    _occupancy(coord, scheduler, "vacation")
    _read(coord, hass, scheduler, 57.0, state="off")
    assert coord.automation_engine.full_off_now() == {DAIKIN}
    _read(coord, hass, scheduler, 55.0, state="off")
    assert coord.automation_engine.full_off_now() == frozenset()


# ------------------------------------------------------------------------------------------------- two thermostats


def test_the_other_thermostat_carries_on_and_the_restart_one_stays_off():
    coord, hass, scheduler = _two(away_strategy_main=RESTART, heat_source="second")
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.source_router.hold(DAIKIN, sr.HOLD_FULL_OFF) is not None
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 55.0, state="off", wait=1800)  # the boiler answers: it does the heating
    assert _starts(hass, DAIKIN, start) == []
    assert "Off" not in _status(coord) and "restarts if the room goes below 60°F or above 85°F" in _status(coord)


def test_an_outage_starts_it_only_past_the_safe_temperature_and_says_so_once():
    coord, hass, scheduler = _two(away_strategy_second=RESTART)
    _occupancy(coord, scheduler, "vacation")
    start = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(30)
        assert coord.source_outage_view()["low_f"] == 60.0
        scheduler.advance_by(870)
    _read(coord, hass, scheduler, 65.0, entity=BOILER, state="off", wait=1800)
    assert _starts(hass, BOILER, start) == []
    told = {n for n in _notices(hass, start) if "starts only if the room goes" in n}
    assert len(told) == 1 and not [n for n in _notices(hass, start) if "completely off" in n]
    assert "starts only if the room goes below 60°F" in _status(coord)
    _read(coord, hass, scheduler, 59.0, entity=BOILER, state="off")
    sent = _sent(hass, BOILER, start)
    assert any(m == "heat" for m, _t in sent), sent
    assert BOILER in coord.automation_engine.source_router.lifted()
    # the Daikin is back: the boiler is off again
    start = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "off", {"current_temperature": 59.0, "hvac_modes": SPLIT_MODES})
        scheduler.advance_by(1300)
    _read(coord, hass, scheduler, 59.0, entity=BOILER, state=hass.states.get(BOILER).state, wait=1300)
    _read(coord, hass, scheduler, 59.0, entity=BOILER, state=hass.states.get(BOILER).state)
    assert ("set_hvac_mode", "off") in _to(hass, BOILER, start)
    assert BOILER in coord.automation_engine.full_off_now()


def test_with_completely_off_beside_it_only_the_restart_one_starts():
    coord, hass, scheduler = _two(away_strategy_main=RESTART, away_strategy_second=FULL)
    _occupancy(coord, scheduler, "vacation")
    status = _status(coord)
    assert "completely off" in status and "restarts if the room" in status and "no protection" not in status
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 59.0, state="off")
    assert _starts(hass, DAIKIN, start) and _starts(hass, BOILER, start) == []
    assert "restarted" in _status(coord)


def test_both_restart_together_past_the_limit():
    coord, hass, scheduler = _two(away_strategy_main=RESTART, away_strategy_second=RESTART)
    _occupancy(coord, scheduler, "vacation")
    ae = coord.automation_engine
    assert ae.full_off_now() == {DAIKIN, BOILER}
    start = len(hass.action_log)
    _read(coord, hass, scheduler, 59.0, state="off")
    assert len(_starts(hass, DAIKIN, start)) + len(_starts(hass, BOILER, start)) > 0
    assert ae.full_off_now() == frozenset()


# ------------------------------------------------------------------------------------- what the household is told


def test_the_triangle_names_what_only_home_assistant_protects():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    (msg,) = coord.away_off_warnings()
    assert i18n.render_en(msg) == (
        "If Home Assistant or Wi-Fi is down, nothing restarts the thermostat, so nothing protects the home from "
        "freezing or overheating."
    )
    assert _away_off_warnings_payload(coord) == [msg.to_wire()]
    _read(coord, hass, scheduler, 59.0, state="off")
    assert coord.away_off_warnings() == []  # it runs and holds the limit by itself


def test_the_triangle_for_completely_off_names_the_side():
    coord, hass, scheduler = _one(away_strategy_main=FULL)
    _occupancy(coord, scheduler, "vacation")
    assert [i18n.render_en(m) for m in coord.away_off_warnings()] == [
        "The system will not protect the home from freezing or overheating while nobody is home."
    ]
    coord, hass, scheduler = _two(away_strategy_main=FULL)  # the boiler still heats: only cooling is lost
    _occupancy(coord, scheduler, "vacation")
    assert [i18n.render_en(m) for m in coord.away_off_warnings()] == [
        "The system will not protect the home from overheating while nobody is home."
    ]
    coord, hass, scheduler = _two(away_strategy_second=FULL)  # the Daikin does both
    _occupancy(coord, scheduler, "vacation")
    assert coord.away_off_warnings() == []


def test_the_activity_rows_say_off_then_restarted_and_why():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    label, settings = ctx._render_occupancy_setback(_rows(coord)[-1], "fahrenheit")
    assert i18n.render_en(label) == (
        "Occupancy setback (vacation); main thermostat off, restarts below 60.0°F or above 85.0°F"
    )
    assert settings == ""
    _read(coord, hass, scheduler, 59.0, state="off")
    label, _settings = ctx._render_occupancy_setback(_rows(coord)[-1], "fahrenheit")
    text = i18n.render_en(label)
    assert "main thermostat restarted: room 59.0°F, below the lowest safe temperature 60.0°F" in text
    assert "completely off" not in text


def test_the_status_code_drives_for_you():
    coord, hass, scheduler = _one(away_strategy_main=RESTART)
    _occupancy(coord, scheduler, "vacation")
    code, msg = coord._away_exception_action()
    assert code == "away_restart_off" and i18n.render_en(msg).startswith("Nothing needs you: off while nobody is home")
    _read(coord, hass, scheduler, 59.0, state="off")
    assert coord._away_exception_action()[0] == "away_restart_on"


def test_the_assistant_context_explains_the_choice():
    (line,) = ctx._away_strategy_lines({"away_strategy_main": RESTART})
    assert "restarts past a safe temperature" in line and "Wi-Fi is down" in line


# ------------------------------------------------------------------------------------------------------- the forms


def test_the_form_asks_twice_and_names_a_blank_safe_temperature_too():
    flow, captured = _flow({**_ENTRY, "safety_heat": 55.0, "safety_cool": 85.0})
    first = asyncio.run(flow.async_step_occupancy({"away_strategy_main": RESTART}))
    assert first["errors"] == {"away_strategy_main": sc.WARN_AWAY_RESTART}
    assert "data" not in captured
    second = asyncio.run(flow.async_step_occupancy({"away_strategy_main": RESTART}))
    assert second["step_id"] == "init" and captured["data"]["away_strategy_main"] == RESTART

    flow, _captured = _flow(_ENTRY)
    first = asyncio.run(flow.async_step_occupancy({"away_strategy_main": RESTART}))
    assert first["errors"] == {
        "away_strategy_main": sc.WARN_AWAY_RESTART,
        "base": sc.WARN_AWAY_OFF_SAFETY_HEAT_BLANK,
    }
