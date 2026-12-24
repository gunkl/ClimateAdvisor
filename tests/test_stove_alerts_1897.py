"""Issue #1897: a wood stove's temperature must not send heat alerts all evening.

What the occupant gets: with a temperature sensor on or near the stove, a five-hour fire used to send up to 107 "very
hot: please check the fire" pushes (and as many emails), because a 1 degF dip in the reading cancelled the 30-minute
limit. Now "very hot" is said once per fire and again only when the room is clearly hotter, a sensor on the stove is
recognised and explained once, and the heat alerts have their own switch.
"""

from __future__ import annotations

import asyncio
import math
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.test_fireplace_1545 import ROOM, T0, Fire, _at, fires  # noqa: F401
from tools.sim_harness.ha_stubs import install_ha_stubs

install_ha_stubs()

from custom_components.climate_advisor import fireplace as fp  # noqa: E402
from custom_components.climate_advisor.ai_skills_context import _fireplace_line  # noqa: E402
from custom_components.climate_advisor.automation import AutomationEngine  # noqa: E402

F = "fahrenheit"


def _evening(fire: Fire, reading, *, minutes: int = 300) -> list[str]:
    fire.set_signal(1, "on")
    for m in range(2, minutes + 1):
        fire.room(m, round(reading(m), 1))
    return fire.notices()


def _wave(level: float, swing: float, period: float):
    return lambda m: 68 + (level - 68) * (1 - math.exp(-m / 20)) + swing * math.sin(2 * math.pi * m / period)


# ---- the reporter's evening, through the real coordinator ----------------------------------------------------------


@pytest.mark.parametrize("reading", [_wave(130, 8, 30), _wave(350, 40, 45)], ids=["on-stove-130F", "on-pipe-350F"])
def test_a_sensor_on_the_stove_is_explained_once_and_the_blower_still_runs(fires, reading):  # noqa: F811
    f = fires()
    notices = _evening(f, reading)
    assert sum("seems to be on the stove" in n for n in notices) == 1
    assert ROOM in next(n for n in notices if "seems to be on the stove" in n)
    assert len(notices) <= 4, notices  # the climb to 120 F on the first fire, then the explanation
    assert f.fan_modes() == ["on"]


def test_the_next_fire_with_the_sensor_on_the_stove_is_silent(fires):  # noqa: F811
    f = fires()
    _evening(f, _wave(350, 40, 45), minutes=120)
    f.set_signal(130, "off")
    f.room(400, 68.0)
    f.set_signal(500, "on")
    for m in range(501, 620):
        f.room(m, round(_wave(350, 40, 45)(m - 500), 1))
    assert f.notices(since=495) == []


def test_a_hot_house_is_still_announced_when_the_room_sensor_is_on_the_stove(fires):  # noqa: F811
    """The heat alerts read the main sensor instead: safety is not lost."""
    f = fires()
    _evening(f, lambda m: 300.0, minutes=20)
    f.hall(21, 86.0)
    f.room(22, 301.0)
    said = f.notices(since=21)
    assert len(said) == 1 and "very hot" in said[0] and "in the house" in said[0]


def test_near_the_stove_a_wobbling_reading_says_very_hot_once(fires):  # noqa: F811
    notices = _evening(fires(), _wave(88, 1.5, 20))
    assert sum("very hot" in n for n in notices) == 1, notices
    assert len(notices) <= 4, notices


# ---- what the zone says about it (Issue #2072) ----------------------------------------------------------------------

FAR_WALL = "sensor.living_far_wall"


def _told(fire: Fire) -> tuple[bool, str, float | None]:
    st = fire.coord.fireplace_status()
    return st["room_sensor_on_stove"], st["heat_alerts_read"], st["room"]


def test_the_zone_says_the_sensor_is_on_the_stove_and_never_calls_it_the_room(fires):  # noqa: F811
    f = fires()
    f.set_signal(1, "on")
    f.room(2, 75.0)
    assert _told(f) == (False, "room", 75.0)
    assert "stove" not in _fireplace_line(f.coord)
    f.room(3, 300.0)
    assert _told(f) == (True, "main", None)
    assert "Sensor is on the stove: heat alerts read the main sensor" in _fireplace_line(f.coord)
    f.set_signal(60, "off")
    f.room(400, 68.0)
    assert _told(f) == (True, "main", None)  # still known between fires
    f.coord.config["fireplace_room_sensor"] = FAR_WALL  # another sensor chosen: true at once, before the next fire
    assert _told(f)[0] is False


def test_a_hot_stove_is_not_the_room_while_the_fire_signal_is_off(fires):  # noqa: F811
    """Only a burning fire is remembered: a stove already hot, or still hot after the signal, was given as the room."""
    f = fires()
    f.room(1, 119.0)
    assert _told(f) == (False, "room", 119.0)
    f.room(2, 120.0)
    assert _told(f) == (True, "main", None)
    assert f.notices() == []  # the status only: nothing is sent without a fire
    f.room(3, 70.0)
    assert _told(f) == (False, "room", 70.0)


def test_the_zone_names_the_same_sensor_as_the_alerts_when_the_room_has_its_own(fires):  # noqa: F811
    f = fires(rooms=[{"id": "a" * 32, "name": "Living", "sensor": FAR_WALL, "fireplace": True}])
    f.feed(0, type="external_entity_state_change", entity=FAR_WALL, state="72.0")
    f.set_signal(1, "on")
    f.room(2, 300.0)
    assert _told(f) == (True, "room", 72.0)
    assert "heat alerts read the fireplace room's own sensor" in _fireplace_line(f.coord)
    f.feed(3, type="external_entity_state_change", entity=FAR_WALL, state="86.0")
    f.room(4, 301.0)
    assert "very hot" in f.notices(since=3)[-1] and "in the house" not in f.notices(since=3)[-1]
    f.feed(5, type="external_entity_state_change", entity=FAR_WALL, state="unavailable")
    assert _told(f) == (True, "main", None)


# ---- the pure rules ------------------------------------------------------------------------------------------------


def _session() -> fp.FireplaceSession:
    s = fp.FireplaceSession()
    s.start(T0)
    return s


def test_a_room_hovering_at_the_limit_is_announced_at_most_hourly():
    s = _session()
    sent = [m for m in range(300) if s.step_alerts(73.7 + 1.3 * math.sin(m / 4), 74.0, unit=F, now=_at(m))]
    assert sent and all(b - a >= 60 for a, b in zip(sent, sent[1:], strict=False))


def test_a_flicker_of_the_signal_is_the_same_fire_and_an_hour_off_is_a_new_one():
    s = _session()
    assert s.step_alerts(86.0, 74.0, unit=F, now=_at(1)) == [fp.ALERT_EXTREME]
    s.stop(_at(10))
    s.start(_at(11))
    assert s.step_alerts(86.0, 74.0, unit=F, now=_at(12)) == []
    s.stop(_at(20))
    s.start(_at(80))
    assert s.step_alerts(86.0, 74.0, unit=F, now=_at(81)) == [fp.ALERT_EXTREME]


def test_a_signal_that_keeps_dropping_out_is_announced_at_most_hourly(fires):  # noqa: F811
    f = fires()
    f.set_signal(1, "on")
    for m in range(10, 130, 12):
        f.set_signal(m, "unavailable")
        f.go(m + 11)
        f.set_signal(m + 11.5, "on")
    lost = [n for n in f.notices() if "can't read the fireplace signal" in n]
    assert len(lost) == 2, lost  # two hours of dropouts, not ten notices


def test_celsius_zone_says_very_hot_again_three_degrees_c_hotter():
    c = lambda v: v * 1.8 + 32  # noqa: E731
    s = _session()
    assert s.step_alerts(c(29.5), c(23), unit="celsius", now=_at(0)) == [fp.ALERT_EXTREME]
    assert s.step_alerts(c(32.4), c(23), unit="celsius", now=_at(40)) == []
    assert s.step_alerts(c(32.6), c(23), unit="celsius", now=_at(41)) == [fp.ALERT_EXTREME]


def test_the_stove_sensor_is_forgotten_when_replaced_or_moved():
    s = _session()
    assert s.note_room_sensor("sensor.a", 119.9) is False
    assert s.note_room_sensor("sensor.a", 120.0) is True
    assert s.note_room_sensor("sensor.a", 300.0) is False  # said once
    assert s.note_room_sensor("sensor.b", 75.0) is False and s.stove_sensor is None  # another sensor chosen
    assert s.note_room_sensor("sensor.b", 130.0) is True
    s.stop(_at(120))
    assert s.stove_sensor == "sensor.b"
    s.start(_at(600))
    s.note_room_sensor("sensor.b", 78.0)
    s.stop(_at(630))
    assert s.stove_sensor == "sensor.b"  # half an hour proves nothing: a stove warms up slowly
    s.start(_at(800))
    s.note_room_sensor("sensor.b", 78.0)
    s.stop(_at(870))
    assert s.stove_sensor is None  # a whole fire at room temperatures: moved into the room


def test_finding_the_stove_sensor_starts_the_notices_over_for_the_other_sensor():
    s = _session()
    assert s.step_alerts(118.0, 74.0, unit=F, now=_at(1)) == [fp.ALERT_EXTREME]
    assert s.note_room_sensor("sensor.a", 125.0) is True
    assert s.step_alerts(86.0, 74.0, unit=F, now=_at(2)) == [fp.ALERT_EXTREME]  # the house itself


def test_the_notice_state_survives_a_restart_and_older_files_load():
    s = _session()
    s.note_room_sensor("sensor.a", 130.0)
    s.step_alerts(78.0, 74.0, unit=F, now=_at(1))
    s.stop(_at(5))
    assert fp.FireplaceSession.from_state(s.to_state()) == s
    old = fp.FireplaceSession.from_state(
        {"active": True, "extreme_at": T0.isoformat(), "extreme_peak_f": 88.0, "stove_sensor": 5}
    )
    assert old.stove_sensor is None
    assert old.step_alerts(86.0, 74.0, unit=F, now=T0 + timedelta(hours=2)) == []


# ---- the switch ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "heat", "other"),
    [
        ({}, ["mobile_app", "send_email"], ["mobile_app", "send_email"]),
        ({"push_fireplace_heat": False}, ["send_email"], ["mobile_app", "send_email"]),
        ({"push_fireplace_heat": False, "email_fireplace_heat": False}, [], ["mobile_app", "send_email"]),
        # a home that turned the fireplace notices off before the new switch existed stays quiet
        ({"push_fireplace": False, "email_fireplace": False}, [], []),
        ({"push_fireplace": False, "push_fireplace_heat": True}, ["send_email"], ["send_email"]),
    ],
)
def test_the_heat_alerts_have_their_own_switch_under_the_fireplace_one(config, heat, other):
    def sent(kind: str) -> list[str]:
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.config.language = "en"
        engine = AutomationEngine(
            hass=hass,
            climate_entity="climate.t",
            weather_entity="weather.home",
            door_window_sensors=[],
            notify_service="notify.mobile_app",
            config=config,
        )
        asyncio.run(engine._notify("m", "t", kind))
        return [c.args[1] for c in hass.services.async_call.call_args_list]

    assert sent("fireplace_heat") == heat
    assert sent("fireplace") == other


def test_the_switch_stops_the_heat_alerts_and_keeps_the_stove_explanation(fires):  # noqa: F811
    f = fires(push_fireplace_heat=False, email_fireplace_heat=False)
    notices = _evening(f, _wave(350, 40, 45), minutes=60)
    assert len(notices) == 1 and "seems to be on the stove" in notices[0]
