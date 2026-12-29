"""Issue #2119: while the Delay After Leaving runs, the house says when it ends and what starts then.

Occupant story: everyone leaves and the heating stays on, as it should: a short errand changes nothing. Asked "why is
the heating still on?", nothing explained it: Next Automation read "No more actions today" although the Away
temperatures (or Off) were minutes away.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.arrival_window import ARRIVAL_KEY, ArrivalSpan
from custom_components.climate_advisor.const import (
    CONF_HOME_TOGGLE,
    CONF_VACATION_TOGGLE,
    OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
)
from tests.test_away_off_1985 import _one, _two
from tests.test_occupancy_toggle_confirm_1739 import _event, _make_state, _setup

HOME, VACATION = "input_boolean.home", "input_boolean.vacation"
OFF = "off_away_vacation"
COLD = SimpleNamespace(day_type="cold", hvac_mode="heat", pre_condition=False, windows_recommended=False)


# --------------------------------------------------------------------- the end time lives and dies with the timer


def _house(mode: str):
    """A house in ``mode`` whose timers are driven by hand, and ``toggle(entity, value)`` that waits out the 60 s."""
    states = {HOME: "off" if mode == "away" else "on", VACATION: "on" if mode == "vacation" else "off"}
    coord, clock, live = _setup(
        states,
        mode=mode,
        config={CONF_HOME_TOGGLE: HOME, CONF_VACATION_TOGGLE: VACATION, "away_delay_minutes": 30},
    )
    coord._compute_occupancy_mode()

    def toggle(entity: str, value: str) -> None:
        live[entity] = _make_state(value)
        _event(coord, clock, entity)
        (confirm,) = [t for t in clock.live() if t["delay"] == OCCUPANCY_TOGGLE_CONFIRM_SECONDS]
        confirm["cancelled"] = True
        tasks: list = []
        coord.hass.async_create_task = tasks.append
        with patch("custom_components.climate_advisor.coordinator.async_call_later", side_effect=clock):
            confirm["cb"](None)
            for coro in tasks:
                asyncio.run(coro)

    return coord, clock, toggle


def _together(coord) -> None:
    """The end time exists exactly while the timer does."""
    assert (coord._occupancy_away_ends is None) is (coord._occupancy_away_timer_cancel is None)


def _left():
    coord, clock, toggle = _house("home")
    _together(coord)
    toggle(HOME, "off")
    _together(coord)
    assert isinstance(coord._occupancy_away_ends, datetime)
    return coord, clock, toggle


def test_leaving_keeps_the_end_of_the_wait_the_high_cost_hours_part_got():
    coord, clock, _toggle = _left()
    assert [t["delay"] for t in clock.live()] == [1800]
    assert coord.tou._arrivals.until == coord._occupancy_away_ends


def test_coming_back_early_ends_it():
    coord, _clock, toggle = _left()
    toggle(HOME, "on")
    _together(coord)
    assert coord._occupancy_away_ends is None


def test_vacation_ends_it_and_vacation_to_away_waits_again():
    coord, _clock, toggle = _left()
    toggle(VACATION, "on")
    _together(coord)
    assert coord._occupancy_away_ends is None
    toggle(VACATION, "off")  # still nobody home: Away
    assert coord._occupancy_mode == "away"
    _together(coord)
    assert isinstance(coord._occupancy_away_ends, datetime)


def test_the_finished_wait_is_gone_before_the_away_temperatures_are_sent():
    coord, clock, _toggle = _left()
    (timer,) = clock.live()
    with patch.object(coord.hass, "async_create_task", side_effect=lambda coro: coro.close()):
        timer["cb"](None)
    _together(coord)
    assert coord._occupancy_away_ends is None


# ------------------------------------------------------------------------------------------------- what is said of it


def _waiting(coord, scheduler, minutes: int = 25) -> datetime:
    coord._occupancy_mode = "away"
    coord.automation_engine.set_occupancy_mode("away")
    coord.automation_engine.set_away_setback_pending(True)
    coord._occupancy_away_ends = scheduler.now() + timedelta(minutes=minutes)
    return coord._occupancy_away_ends


def _next(coord) -> tuple[str, str]:
    action, at = coord.status.next_automation_action(COLD)
    return str(action), str(at)


def test_without_a_wait_nothing_is_said():
    """At home, really away, and after a restart of Home Assistant during the wait (it is not resumed)."""
    coord, _hass, scheduler = _one()
    with scheduler.installed():
        for mode in ("home", "away", "vacation"):
            coord._occupancy_mode = mode
            coord.automation_engine.set_occupancy_mode(mode)
            assert coord.away_off.coming() is None


@pytest.mark.parametrize(
    ("config", "said"),
    [
        ({}, "Change to the Away temperatures"),
        ({"away_strategy_main": "off_vacation"}, "Change to the Away temperatures"),
        ({"away_strategy_main": OFF}, "Off while nobody is home"),
        ({"away_strategy_main": "off_restart_away_vacation"}, "Off while nobody is home"),
        ({"away_strategy_main": "full_off_away_vacation"}, "Off while nobody is home"),
    ],
)
def test_the_card_says_what_starts_and_when(config, said):
    coord, _hass, scheduler = _one(**config)
    with scheduler.installed():
        ends = _waiting(coord, scheduler)
        assert _next(coord) == (said, i18n.format_time(ends, "en"))


def test_with_two_thermostats_each_choice_is_named():
    coord, _hass, scheduler = _two(away_strategy_main=OFF)
    ae = coord.automation_engine
    with scheduler.installed():
        _waiting(coord, scheduler)
        main, second = ae._source_name(ae.main_climate_entity), ae._source_name(ae.source_router.second)
        assert _next(coord)[0] == f"{main} off while nobody is home; Away temperatures for {second}"
        coord.config["away_strategy_second"] = ae.config["away_strategy_second"] = OFF
        assert _next(coord)[0] == "Off while nobody is home"


def test_an_earlier_step_still_comes_first():
    coord, _hass, scheduler = _one()
    with scheduler.installed():
        _waiting(coord, scheduler)
        sooner = scheduler.now() + timedelta(minutes=5)
        with patch.object(coord.sources, "takeover_at", return_value=(sooner, "Boiler")):
            assert _next(coord)[0] == "Boiler takes over heating and cooling"


def test_a_house_kept_ready_for_an_arrival_has_no_change_coming():
    """The end of the wait then changes nothing: the arrival window says what the house does."""
    coord, _hass, scheduler = _one()
    with scheduler.installed():
        ends = _waiting(coord, scheduler)
        hour = timedelta(hours=1)
        span = ArrivalSpan(start=ends - hour, earliest=ends, until=ends + hour, started=True, clock=scheduler.now)
        coord.config[ARRIVAL_KEY] = span
        assert coord.away_off.coming() is None


def test_every_language_has_the_step():
    for key, params in (
        ("away_temperatures", {}),
        ("away_off", {}),
        ("away_off_sources", {"sources": "A", "others": "B"}),
    ):
        texts = {
            lang: i18n.render(i18n.Msg(f"status.next_automation.{key}", **params), lang) for lang in i18n.LANGUAGES
        }
        assert len(texts) == 17 and all(texts.values())
        assert [lang for lang, text in texts.items() if text == texts["en"]] == ["en"]
