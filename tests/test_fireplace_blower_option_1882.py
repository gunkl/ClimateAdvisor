"""Issue #1882: a per-zone option to turn off the fireplace blower circulation.

Occupant story: in some houses the furnace blower pulls the fire room's heat into ducts in a cold attic and blows
moving air on people, so the room feels cooler and the house is no warmer. With "Blower Spreads Fire Heat" off,
Climate Advisor never starts the blower for the fire, while everything else of the fire stays: heating holds at
Away, no cooling, Climate Advisor's fans wait, the whole-house fan stays off, the heat notices read the fire room and
learning is masked. Switching it off mid-fire stops only the blower Climate Advisor started; switching it on mid-fire
lets the next step start circulation. Default on (the behaviour before the option).

Tier A: the real coordinator + engine under FakeHass (the ``Fire`` harness of ``test_fireplace_1545``).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tools.sim_harness.ha_stubs import install_ha_stubs

install_ha_stubs()

from custom_components.climate_advisor import config_flow as cf  # noqa: E402
from custom_components.climate_advisor.ai_skills_context import _fireplace_line  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    CONF_FIREPLACE_BLOWER_CIRCULATION,
    CONFIG_METADATA,
    DEFAULT_FIREPLACE_BLOWER_CIRCULATION,
)
from custom_components.climate_advisor.indoor_temp import settings_row_applies  # noqa: E402
from tests.test_fireplace_1545 import ROOM, SIGNAL, Fire, _at  # noqa: E402
from tools.sim_harness._loop import run_coro  # noqa: E402
from tools.sim_harness.build_coordinator import build_headless_coordinator  # noqa: E402

KEY = "fireplace_blower_circulation"


@pytest.fixture
def fires():
    made: list[Fire] = []

    def make(**kw: Any) -> Fire:
        f = Fire(**kw)
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


def _occupant_blower(f: Fire, minutes: float, fan_mode: str) -> None:
    attrs = f.thermostat_attrs()
    attrs["fan_mode"] = fan_mode
    f.s.advance_to(_at(minutes))
    f.hass.states.async_set("climate.test_thermostat", f.hass.states.get("climate.test_thermostat").state, attrs)


# ---- the option ---------------------------------------------------------------------------------------------------


def test_the_option_is_on_by_default_and_registered_as_a_live_setting():
    assert CONF_FIREPLACE_BLOWER_CIRCULATION == KEY and DEFAULT_FIREPLACE_BLOWER_CIRCULATION is True
    assert CONFIG_METADATA[KEY]["default"] is True and CONFIG_METADATA[KEY]["category"] == "sensors"
    assert KEY in cf.LIVE_SETTING_KEYS


def test_an_entry_from_before_the_option_still_circulates(fires):
    f = fires()
    assert KEY not in f.coord.config and f.coord._fireplace_blower_enabled() is True
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"]


@pytest.mark.parametrize(
    ("config", "shown"),
    [
        ({"fireplace_room_sensor": ROOM}, True),  # forced air is the default heating system
        ({"fireplace_room_sensor": ROOM, "heating_system": "forced_air"}, True),
        ({}, False),  # no fireplace-room sensor
        ({"fireplace_room_sensor": ROOM, "heating_system": "radiators"}, False),
        (  # radiators on the main thermostat, forced air on the saved second one
            {
                "fireplace_room_sensor": ROOM,
                "heating_system": "radiators",
                "climate_entity": "climate.a",
                "second_climate_entity": "climate.b",
                "second_heating_system": "forced_air",
            },
            True,
        ),
        (  # a second heating system with no second thermostat saved does not count
            {"fireplace_room_sensor": ROOM, "heating_system": "radiators", "second_heating_system": "forced_air"},
            False,
        ),
    ],
)
def test_the_settings_tab_shows_the_option_only_where_it_can_apply(config, shown):
    assert settings_row_applies(KEY, config) is shown


def test_saving_only_the_blower_option_needs_no_reload(monkeypatch):
    created = MagicMock()
    monkeypatch.setattr(cf.ir, "async_create_issue", created)
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=MagicMock()))
    entry = SimpleNamespace(entry_id="e1", data={"climate_entity": "climate.x", KEY: True})
    cf.commit_zone_settings(hass, entry, {"climate_entity": "climate.x", KEY: False})
    created.assert_not_called()
    cf.commit_zone_settings(hass, entry, {"climate_entity": "climate.y", KEY: False})
    created.assert_called_once()


def test_the_entry_update_listener_applies_the_option_live():
    from custom_components.climate_advisor import _async_apply_schedule_times

    co = MagicMock()
    entry = SimpleNamespace(runtime_data=co, data={KEY: False})
    run_coro(_async_apply_schedule_times(MagicMock(), entry))
    co.apply_fireplace_blower_circulation.assert_called_once_with(False)
    co.reset_mock()
    entry.data = {}  # an entry without the key reads as the default (on)
    run_coro(_async_apply_schedule_times(MagicMock(), entry))
    co.apply_fireplace_blower_circulation.assert_called_once_with(True)


# ---- the state matrix ---------------------------------------------------------------------------------------------


def test_option_off_the_blower_is_never_run_and_everything_else_of_the_fire_stays(fires):
    f = fires(**{KEY: False})
    f.set_signal(30, "on")
    f.room(40, 72.0)  # 4 F over the hall: today's start gap
    f.go(70)
    f.room(70, 78.0)  # hotter still, and past the margin
    f.go(100)
    assert f.fan_modes() == []
    session = f.coord._fireplace_session()
    assert not session.blower_on and not f.engine._fireplace_circulating
    assert f.coord._compute_hvac_fan_status() != "running (fireplace)"
    assert not f.events("fireplace_circulation_started")
    # the rest of the fire: the hold, the fan lockout, the heat notices from the fire room, the learning mask
    assert f.setpoints(30)[0] == 62.0 and f.engine.fireplace_hold_active()
    assert f.engine._fan_start_runtime_refusal() == "fireplace on"
    assert f.notices(since=69), "the heat notice still reads the fire room"
    assert "fireplace" in f.coord.learning_exclusion()
    assert f.coord.fireplace_status()["blower_option"] is False
    assert "blower circulation turned off in settings" in _fireplace_line(f.coord)


def test_option_off_still_stops_the_whole_house_fan_when_the_fire_is_lit(fires):
    f = fires(fan_mode="whole_house_fan", fan_entity="fan.whf", fan_state_feedback=True, **{KEY: False})
    f.feed(5, type="external_fan_state_change", entity="fan.whf", state="off")
    f.feed(28, type="external_fan_state_change", entity="fan.whf", state="on")  # the occupant's whole-house fan
    f.set_signal(30, "on")
    f.go(31)
    assert len(f.calls("fan", "turn_off", since=30)) == 1
    f.room(40, 75.0)
    f.go(60)
    assert f.fan_modes() == []


def test_switching_it_off_mid_fire_stops_climate_advisors_blower(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"] and f.coord._fireplace_session().blower_on
    f.go(45)
    assert f.coord.apply_fireplace_blower_circulation(False) is True
    f.go(46)
    assert f.fan_modes() == ["on", "auto"]
    session = f.coord._fireplace_session()
    assert not session.blower_on and not session.blower_off_pending and not f.engine._fireplace_circulating
    assert f.events("fireplace_circulation_stopped")
    assert session.active and f.engine.fireplace_hold_active()  # still a fire
    f.room(80, 76.0)
    f.go(100)
    assert f.fan_modes() == ["on", "auto"]  # not started again
    assert f.coord.apply_fireplace_blower_circulation(False) is False  # unchanged


def test_switching_it_off_mid_fire_leaves_the_occupants_blower_alone(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.fan_modes() == ["on"]
    _occupant_blower(f, 44, "auto")
    f.room(45, 72.5)
    assert f.coord._fireplace_session().blower_declined
    _occupant_blower(f, 50, "on")  # the occupant runs the blower themselves
    f.coord.apply_fireplace_blower_circulation(False)
    f.go(80)
    assert f.fan_modes() == ["on"]  # no off was sent to the occupant's blower
    assert f.thermostat_attrs()["fan_mode"] == "on"


def test_switching_it_on_mid_fire_lets_the_next_step_start_circulation(fires):
    f = fires(**{KEY: False})
    f.set_signal(30, "on")
    f.room(40, 72.0)
    f.go(50)
    assert f.fan_modes() == []
    assert f.coord.apply_fireplace_blower_circulation(True) is True
    f.go(56)  # the step the change runs (or at the latest the next 5-minute tick)
    assert f.fan_modes() == ["on"] and f.coord._fireplace_session().blower_on
    assert f.coord._compute_hvac_fan_status() == "running (fireplace)"


def test_switching_it_back_on_respects_the_blower_dwell(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    f.go(42)
    f.coord.apply_fireplace_blower_circulation(False)
    f.go(43)
    assert f.fan_modes() == ["on", "auto"]
    f.coord.apply_fireplace_blower_circulation(True)
    f.go(46)
    assert f.fan_modes() == ["on", "auto"]  # inside the 10-minute dwell: no short cycling
    f.go(60)
    assert f.fan_modes() == ["on", "auto", "on"]


def test_switching_it_with_no_fire_changes_nothing_now(fires):
    f = fires()
    f.coord.apply_fireplace_blower_circulation(False)
    f.go(30)
    assert f.fan_modes() == [] and f.coord.config[KEY] is False
    f.set_signal(40, "on")
    f.room(45, 74.0)
    f.go(60)
    assert f.fan_modes() == []


def test_restart_mid_fire_with_the_option_off_releases_the_restored_blower(fires):
    f = fires()
    f.set_signal(30, "on")
    f.room(40, 72.0)
    assert f.coord._fireplace_session().blower_on
    run_coro(f.coord._async_save_state())
    saved = str(Path(f.hass.config.config_dir))
    cfg = {**f.coord.config, KEY: False}  # turned off while Home Assistant was down
    co, fh, sch, _ev = build_headless_coordinator(
        config=cfg, climate_state="heat", start_time=_at(41), config_dir=saved, skip_startup_coalesce=True
    )
    try:
        session = co._fireplace_session()
        assert session.active and not session.blower_on and session.blower_off_pending
        assert co.automation_engine._fireplace_circulating is False and co.automation_engine._fireplace_lock
        with sch.installed():
            fh.states.async_set(SIGNAL, "on", {})
            fh.states.async_set(ROOM, "74.0", {"unit_of_measurement": "°F"})
            fh.states.async_set("climate.test_thermostat", "heat", {"fan_modes": ["auto", "on"], "fan_mode": "on"})
            sch.advance_to(_at(60))
        sent = [c["data"]["fan_mode"] for c in fh.action_log if c.get("service") == "set_fan_mode"]
        assert sent == ["auto"] and not session.blower_off_pending and not session.blower_on
        assert session.active  # the fire and its hold go on
    finally:
        del co, fh
