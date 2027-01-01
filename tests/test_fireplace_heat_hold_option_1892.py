"""Issue #1892: holding heating at the Away temperature while the fire burns is a per-zone option, default off.

Occupant story: the fire warms only the living room, but while it burns Climate Advisor held the whole house at the Away
temperature, so the bedrooms cooled to 62 °F. Now "Fire Holds Heating at Away" decides it, per zone,
off by default (owner decision 2026-12-11, existing zones included). Off: heating follows the normal comfort range
during the fire; the house is still not cooled (cooling waits), the whole-house fan stays off, Climate Advisor's fans
wait, the blower, the heat notices, the learning mask and the turn-offs are unchanged, and no surface says heating is
held. On: exactly the #1545 hold. Switching it mid-fire re-plans at once, with no reload.

Tier A: the real coordinator + engine under FakeHass (the ``Fire`` harness of ``test_fireplace_1545``).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tools.sim_harness.ha_stubs import install_ha_stubs

install_ha_stubs()

from custom_components.climate_advisor import config_flow as cf  # noqa: E402
from custom_components.climate_advisor import i18n  # noqa: E402
from custom_components.climate_advisor import zone_capability as zc  # noqa: E402
from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS, _fireplace_line  # noqa: E402
from custom_components.climate_advisor.comfort_band import ComfortBand  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    CONF_FIREPLACE_HEAT_HOLD,
    CONFIG_METADATA,
    DEFAULT_FIREPLACE_HEAT_HOLD,
)
from tests.test_fireplace_1545 import Fire, _at  # noqa: E402
from tools.sim_harness._loop import run_coro  # noqa: E402

KEY = "fireplace_heat_hold"
COMFORT_HEAT, AWAY_HEAT, COMFORT_COOL, AWAY_COOL = 68.0, 62.0, 74.0, 80.0


@pytest.fixture
def fires():
    made: list[Fire] = []

    def make(hold: bool | None = None, **kw: Any) -> Fire:
        """``hold`` None: an entry without the key (the default, off); True / False: the stored option."""
        f = Fire(**{KEY: hold}, **kw)
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


def _band(f: Fire) -> ComfortBand:
    return f.engine._resolved_comfort_band(f.coord._current_classification)


# ---- the option ---------------------------------------------------------------------------------------------------


def test_the_option_is_off_by_default_and_registered_as_a_live_setting():
    assert CONF_FIREPLACE_HEAT_HOLD == KEY and DEFAULT_FIREPLACE_HEAT_HOLD is False
    assert CONFIG_METADATA[KEY]["default"] is False and CONFIG_METADATA[KEY]["category"] == "sensors"
    assert KEY in cf.LIVE_SETTING_KEYS


def test_saving_only_the_heat_hold_option_needs_no_reload(monkeypatch):
    created = MagicMock()
    monkeypatch.setattr(cf.ir, "async_create_issue", created)
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=MagicMock()))
    entry = SimpleNamespace(entry_id="e1", data={"climate_entity": "climate.x"})
    cf.commit_zone_settings(hass, entry, {"climate_entity": "climate.x", KEY: True})
    created.assert_not_called()


def test_the_entry_update_listener_applies_the_option_live():
    from custom_components.climate_advisor import _async_apply_schedule_times

    co = MagicMock()
    entry = SimpleNamespace(runtime_data=co, data={KEY: True})
    run_coro(_async_apply_schedule_times(MagicMock(), entry))
    co.fireplace.apply_heat_hold.assert_called_once_with(True)
    co.reset_mock()
    entry.data = {}  # an entry without the key (every zone from before the option) reads as off
    run_coro(_async_apply_schedule_times(MagicMock(), entry))
    co.fireplace.apply_heat_hold.assert_called_once_with(False)


@pytest.mark.parametrize(("stored", "on"), [(None, False), (False, False), (True, True), ("yes", False), (1, False)])
def test_only_a_stored_true_turns_the_hold_on(stored, on):
    from custom_components.climate_advisor.automation import AutomationEngine

    engine = AutomationEngine.__new__(AutomationEngine)
    engine.config = {} if stored is None else {KEY: stored}
    assert engine.fireplace_heat_hold_enabled() is on


# ---- the band -----------------------------------------------------------------------------------------------------


def test_option_off_the_band_keeps_its_floor_and_only_the_ceiling_widens(fires):
    f = fires()
    before = _band(f)
    f.set_signal(30, "on")
    band = _band(f)
    assert band.floor == before.floor == COMFORT_HEAT, "the fire lowered the heating floor with the option off"
    assert band.ceiling == AWAY_COOL, "cooling waits: the ceiling widens to the Away ceiling"
    assert (band.active, band.reason, band.context) == (before.active, before.reason, before.context)
    narrow = ComfortBand(floor=66.0, ceiling=85.0, active="floor", reason="r", context="sleep")
    assert f.engine._fireplace_band(narrow, f.coord._current_classification) is narrow  # already wider: unchanged


def test_option_on_the_band_is_the_hold(fires):
    f = fires(hold=True)
    f.set_signal(30, "on")
    band = _band(f)
    assert (band.floor, band.ceiling, band.active) == (AWAY_HEAT, AWAY_COOL, "floor")
    assert f.engine._fireplace_heat_cap_f() == AWAY_HEAT


# ---- the state matrix ---------------------------------------------------------------------------------------------


def test_option_off_mid_fire_heating_follows_the_comfort_range_and_the_rest_of_the_fire_stays(fires):
    f = fires()
    assert f.setpoints(0)[-1] == COMFORT_HEAT
    f.set_signal(30, "on")
    f.room(40, 72.0)
    f.go(60)
    assert all(sp == COMFORT_HEAT for sp in f.setpoints(30)), f.setpoints(30)  # never down to Away
    eng = f.engine
    assert eng._fireplace_lock and not eng.fireplace_hold_active() and eng.fireplace_burning_with_someone_home()
    assert eng._fireplace_heat_cap_f() is None and eng._fireplace_hold_target_f() is None
    assert eng.steering._remote_offset_gate_and_reason()[1] != "fireplace"  # the fire does not close the offset gate
    # everything else of the fire stays
    cap = eng._zone_capability()
    assert not cap.cool.available and cap.cool.reason == zc.REASON_FIREPLACE
    assert eng.fan_owner.fan_start_runtime_refusal() == "fireplace on"
    assert f.fan_modes() == ["on"], "the blower circulation (#1882) is unchanged"
    assert "fireplace" in f.coord.learning_pause.exclusion()
    # no surface shows a hold
    hold = f.coord.target_band.current_hold()
    assert hold is not None and not hold.fireplace
    assert f.coord.target_band.current_hold_payload() is None
    assert f.coord.status.automation_status().code != "fireplace_hold"
    st = f.coord.fireplace.status()
    assert st["on"] and not st["hold"] and st["held"] is None and st["heat_hold_option"] is False and st["home"]
    line = _fireplace_line(f.coord)
    assert "heating held" not in line and "nobody home" not in line and "heating follows the comfort range" in line
    assert f.coord.fireplace.hold_in_force() is False
    now = _at(60)
    chart = [{"ts": now.replace(minute=0).isoformat(), "lower": COMFORT_HEAT, "upper": COMFORT_COOL}]
    assert f.coord.fireplace.chart_band(chart, now) is chart  # the chart draws no hold
    # the Activity line: someone home, heating as usual
    ev = f.events("fireplace_on")[0]
    assert ev["held_f"] is None and ev["home"] is True
    text = i18n.render_en(EVENT_RENDERERS["fireplace_on"](ev, "fahrenheit")[0])
    assert "heating follows your comfort range" in text and "held" not in text and "nobody home" not in text
    f.set_signal(90, "off")
    assert f.setpoints(90) in ([], [COMFORT_HEAT])  # nothing to undo


def test_option_on_mid_fire_holds_heating_at_away_and_says_so(fires):
    f = fires(hold=True)
    f.set_signal(30, "on")
    assert f.setpoints(30) == [AWAY_HEAT]
    assert (
        f.coord.target_band.current_hold().fireplace
        and f.coord.target_band.current_hold_payload()["kind"] == "fireplace"
    )
    assert f.coord.status.automation_status().code == "fireplace_hold"
    st = f.coord.fireplace.status()
    assert st["hold"] and st["held"] == AWAY_HEAT and st["heat_hold_option"] is True
    assert "heating held at the Away range" in _fireplace_line(f.coord)
    assert f.engine.steering._remote_offset_gate_and_reason()[1] == "fireplace"


@pytest.mark.parametrize("hold", [None, True])
def test_nobody_home_the_away_band_applies_either_way(fires, hold):
    f = fires(hold=hold, home_toggle_entity="input_boolean.home", fireplace_off_when_away=False)
    f.feed(1, type="external_entity_state_change", entity="input_boolean.home", state="on")
    f.go(10)
    f.set_signal(30, "on")
    f.feed(40, type="external_entity_state_change", entity="input_boolean.home", state="off")
    f.go(55)
    assert not f.engine.fireplace_hold_active() and not f.engine.fireplace_burning_with_someone_home()
    assert f.coord.fireplace.status()["home"] is False
    assert "nobody home" in _fireplace_line(f.coord)


# ---- switching it mid-fire ----------------------------------------------------------------------------------------


def test_switching_it_on_mid_fire_holds_heating_at_once(fires):
    f = fires()
    f.set_signal(30, "on")
    f.go(40)
    assert f.setpoints(30) in ([], [COMFORT_HEAT])
    assert f.coord.fireplace.apply_heat_hold(True) is True
    f.go(41)
    assert f.setpoints(40) == [AWAY_HEAT], "re-planned at once, not at the next 30-minute cycle"
    assert f.coord.target_band.current_hold().fireplace
    assert f.coord.fireplace.apply_heat_hold(True) is False  # unchanged


def test_switching_it_off_mid_fire_returns_heating_to_the_comfort_range_at_once(fires):
    f = fires(hold=True)
    f.set_signal(30, "on")
    assert f.setpoints(30) == [AWAY_HEAT]
    f.go(40)
    assert f.coord.fireplace.apply_heat_hold(False) is True
    f.go(41)
    assert f.setpoints(40) == [COMFORT_HEAT]
    assert not f.coord.target_band.current_hold().fireplace and f.coord.target_band.current_hold_payload() is None
    assert f.engine._fireplace_lock and _band(f).ceiling == AWAY_COOL  # still a fire: cooling waits


def test_switching_it_with_no_fire_writes_nothing_now(fires):
    f = fires()
    f.go(20)
    n = len(f.setpoints(0))
    assert f.coord.fireplace.apply_heat_hold(True) is True
    f.go(25)
    assert len(f.setpoints(0)) == n and f.coord.config[KEY] is True
    f.set_signal(30, "on")
    assert f.setpoints(30) == [AWAY_HEAT]  # the next fire is held


# ---- the notices --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("hold", "says_away"), [(None, False), (True, True)])
def test_the_ceiling_notice_mentions_the_away_temperature_only_with_the_hold(fires, hold, says_away):
    f = fires(hold=hold)
    f.set_signal(30, "on")
    f.room(35, 74.2)
    notice = f.notices()[0]
    assert "top of your comfort range" in notice
    assert ("Away temperature" in notice) is says_away


@pytest.mark.parametrize(("hold", "says_away"), [(None, False), (True, True)])
def test_the_signal_lost_notice_mentions_the_away_temperature_only_with_the_hold(fires, hold, says_away):
    f = fires(hold=hold)
    f.set_signal(30, "on")
    f.set_signal(40, "unavailable")
    f.go(50)
    lost = [n for n in f.notices() if "can't read the fireplace signal" in n]
    assert len(lost) == 1 and "still burning" in lost[0] and "no cooling" in lost[0]
    assert ("Away temperature" in lost[0]) is says_away


def test_an_activity_event_from_before_the_option_still_renders():
    render = EVENT_RENDERERS["fireplace_on"]
    old_home = i18n.render_en(render({"held_f": 62.0, "whf": False}, "fahrenheit")[0])
    old_away = i18n.render_en(render({"held_f": None, "whf": False}, "fahrenheit")[0])
    assert "held" in old_home and "nobody home" in old_away
