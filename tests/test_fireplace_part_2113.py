"""Issue #2113: the fireplace part keeps the evening going when something around it fails or changes.

Occupant story: a fire burns while a sensor lookup, a thermostat command or a setting goes wrong. The household must not
lose the rest of the zone: the step is logged, the rooms keep counting, and the fire's own protection stays on.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.test_fireplace_1545 import ROOM, SIGNAL, Fire, _at, fires  # noqa: F401 - ``fires`` is a fixture
from tools.sim_harness._loop import run_coro

PART = "custom_components.climate_advisor.fireplace_live"


@pytest.fixture
def lit(fires) -> Fire:  # noqa: F811 - the fixture imported above
    f = fires()
    f.set_signal(30, "on")
    return f


def _broken(*_a, **_k):
    raise RuntimeError("no reading")


def test_an_unreadable_main_sensor_and_room_list_leave_every_room_in(lit, monkeypatch):
    part = lit.coord.fireplace
    monkeypatch.setattr(part.host, "main_sensor_f", _broken)
    assert part._main_f() is None
    monkeypatch.setattr(part, "_fire_room", _broken)
    assert part.excluded_room_id() is None
    assert part.burning and lit.engine._fireplace_lock  # the fire's protection does not depend on them


def test_a_failing_step_is_logged_and_the_next_one_works(lit, monkeypatch, caplog):
    part = lit.coord.fireplace
    with monkeypatch.context() as m, caplog.at_level(logging.WARNING, logger=PART):
        m.setattr(part, "_step", _broken)
        run_coro(part._async_update("tick"))
    assert "Fireplace step failed (trigger=tick)" in caplog.text
    lit.set_signal(60, "off")
    assert not part.burning and not lit.engine._fireplace_lock


def test_a_failing_replan_after_the_hold_option_still_refreshes(lit, monkeypatch, caplog):
    part = lit.coord.fireplace
    spawned = []
    monkeypatch.setattr(part, "_reapply", _broken)
    monkeypatch.setattr(part.host, "spawn", lambda coro: spawned.append(coro) or coro.close())
    with caplog.at_level(logging.WARNING, logger=PART):
        run_coro(part._async_heat_hold_replan())
    assert "Fireplace heat-hold re-plan failed" in caplog.text and len(spawned) == 1


def test_the_hold_reads_as_unknown_without_an_engine_and_no_floor_without_a_plan(lit, monkeypatch):
    part = lit.coord.fireplace
    assert part.hold_in_force() is True and part._held_f() == 62.0
    monkeypatch.setattr(part.host, "decide_sync", _broken)
    assert part._held_f() is None
    monkeypatch.setattr(lit.coord, "_current_classification", None)
    assert part._held_f() is None
    monkeypatch.setattr(lit.coord, "automation_engine", None)
    assert part.hold_in_force() is None


def test_a_setting_saved_again_or_without_a_config_changes_nothing(lit, monkeypatch):
    part = lit.coord.fireplace
    blower, hold = part._blower_enabled(), part._heat_hold_enabled()
    assert part.apply_blower_circulation(blower) is False and part.apply_heat_hold(hold) is False
    monkeypatch.setattr(lit.coord, "config", None)
    assert part.apply_blower_circulation(not part._blower_enabled()) is False
    assert part.apply_heat_hold(not part._heat_hold_enabled()) is False


def test_a_signal_that_cannot_be_switched_is_never_turned_off(fires):  # noqa: F811
    f = fires(fireplace_entity="binary_sensor.fireplace")
    f.hass.services.async_call = AsyncMock()
    assert run_coro(f.coord.fireplace._turn_off("away")) is False
    f.hass.services.async_call.assert_not_awaited()


def test_a_zone_that_is_shut_down_does_not_turn_the_fireplace_off(lit):
    lit.hass.services.async_call = AsyncMock()
    lit.coord._shut_down = True
    try:
        assert run_coro(lit.coord.fireplace._turn_off("away")) is False
    finally:
        lit.coord._shut_down = False
    lit.hass.services.async_call.assert_not_awaited()


def test_a_blower_start_that_was_refused_waits_half_an_hour(lit):
    part = lit.coord.fireplace
    lit.engine.command_fireplace_circulation = AsyncMock(return_value=False)
    part._circulation_possible = MagicMock(return_value=True)
    part._blower_live_on = MagicMock(return_value=False)
    lit.hass.states.async_set(ROOM, "80", {"unit_of_measurement": "°F", "device_class": "temperature"})
    lit.engine.command_fireplace_circulation.reset_mock()
    part._circ_refused_at = None
    for minutes, asked in ((40, 1), (60, 1), (71, 2)):
        run_coro(part._blower_step(_at(minutes)))
        assert lit.engine.command_fireplace_circulation.await_count == asked, minutes
    assert not part.circulating and lit.signal_entity == SIGNAL
