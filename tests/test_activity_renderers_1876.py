"""Issue #1876 / #1879: the Activity rows this PR added or extended render the sentences the occupant reads.

- ``bedtime_close_windows_advised``: "Asked you to close the windows before bed" with the room by morning and the floor.
- A window-cooling start that began with the fan off (``fan_starts_at`` on ``sensor_opened`` and
  ``nat_vent_reactivated_while_paused``) says "window cooling ready, fan starts at X".
"""

from __future__ import annotations

import sys

if "homeassistant" not in sys.modules:
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

import custom_components.climate_advisor.ai_skills_context as act  # noqa: E402

R = act.EVENT_RENDERERS
F = "fahrenheit"


class TestBedtimeCloseWindowsAdvised:
    def test_bedroom_by_morning_and_floor(self):
        ev, st = R["bedtime_close_windows_advised"](
            {"bedroom": 67.1, "projected_wake": 62.6, "sleep_floor": 66.0, "room": "bedroom"}, F
        )
        assert ev == "Asked you to close the windows before bed"
        assert st == "bedroom 67.1°F now, about 62.6°F by morning with the windows open, floor: 66°F"

    def test_house_wording_without_a_bedroom_sensor(self):
        _ev, st = R["bedtime_close_windows_advised"](
            {"bedroom": 67.0, "projected_wake": 63.0, "sleep_floor": 66.0, "room": "house"}, F
        )
        assert st.startswith("house 67.0°F now, about 63.0°F by morning")

    def test_older_rows_without_a_room_read_as_the_bedroom(self):
        _ev, st = R["bedtime_close_windows_advised"]({"bedroom": 67.0, "projected_wake": 63.0, "room": "attic"}, F)
        assert st == "bedroom 67.0°F now, about 63.0°F by morning with the windows open"

    def test_missing_numbers_leave_only_the_label(self):
        ev, st = R["bedtime_close_windows_advised"]({"bedroom": None, "projected_wake": "x"}, F)
        assert ev == "Asked you to close the windows before bed"
        assert st == ""

    def test_celsius(self):
        _ev, st = R["bedtime_close_windows_advised"](
            {"bedroom": 68.0, "projected_wake": 62.6, "sleep_floor": 66.2, "room": "bedroom"}, "celsius"
        )
        assert "°C" in st and "°F" not in st


class TestIdleStartFact:
    def test_sensor_opened_start_that_began_idle(self):
        _ev, st = R["sensor_opened"](
            {"entity": "binary_sensor.window", "result": "natural_ventilation", "fan_starts_at": 68.0}, F
        )
        assert "window cooling ready, fan starts at 68°F" in st

    def test_sensor_opened_fan_start_says_nothing_about_waiting(self):
        _ev, st = R["sensor_opened"](
            {"entity": "binary_sensor.window", "result": "natural_ventilation", "fan_mode_change": "WHF: off->on"}, F
        )
        assert "window cooling ready" not in st

    def test_unreadable_fan_starts_at_is_dropped(self):
        _ev, st = R["sensor_opened"](
            {"entity": "binary_sensor.window", "result": "natural_ventilation", "fan_starts_at": "soon"}, F
        )
        assert "window cooling ready" not in st

    def test_reactivated_while_paused_with_and_without_threshold(self):
        ev, st = R["nat_vent_reactivated_while_paused"](
            {"outdoor": 57.0, "indoor": 67.1, "threshold": 77.0, "fan_starts_at": 68.0}, F
        )
        assert st.startswith("window cooling ready, fan starts at 68°F") and "77" in st
        _ev, st2 = R["nat_vent_reactivated_while_paused"]({"outdoor": 57.0, "indoor": 67.1, "fan_starts_at": 72.0}, F)
        assert st2 == "window cooling ready, fan starts at 72°F"


def test_humid_notice_row_names_a_house_drier_than_outside():
    """The close-the-windows rows share one gate since #1876 (B-F4); the humid row's 'wetter than the house' fact."""
    _ev, st = R["humid_windows_close_notice"](
        {"reason": "wetter_than_house", "outdoor_dew_point": 62.0, "indoor_dew_point": 55.0}, F
    )
    assert "55.0°F" in st


# ── module coverage support for the PR's ratchet (existing rows next to the ones this PR changed) ───────────────────


def test_thermostat_setpoint_change_with_only_the_new_setpoint():
    ev, st = R["thermostat_setpoint_changed"]({"new_setpoint_f": 69.0}, F)
    assert "69°F" in st
    _ev, st2 = R["thermostat_setpoint_changed"]({"new_setpoint_f": "x"}, F)
    assert st2 == ""


def test_startup_coalesced_names_what_it_did():
    ev, _st = R["startup_coalesced"]({"nat_vent_activated": True, "hvac_commanded": True, "sensors_open_count": 2}, F)
    assert "2" in ev


def test_cross_check_readers_never_raise():
    from types import SimpleNamespace

    def _boom():
        raise RuntimeError

    obj = SimpleNamespace(
        n=lambda: 3, b=lambda: True, boom=_boom, band=lambda: (66.0, 72.0), bad_band=lambda: ("a", 1), attr=5
    )
    assert act._call_real_number(obj, "n") == 3.0
    assert act._call_real_number(obj, "b") is None
    assert act._call_real_number(obj, "boom") is None
    assert act._call_real_number(obj, "attr") is None
    assert act._call_real_band(obj, "band") == (66.0, 72.0)
    assert act._call_real_band(obj, "bad_band") is None
    assert act._call_real_band(obj, "boom") is None
    assert act._call_real_band(obj, "missing") is None
