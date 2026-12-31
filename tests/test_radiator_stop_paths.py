"""Radiators and heated floors: paths of the heating stop that no scenario and no other test reaches.

Occupant outcome: with Radiant overshoot control on, the thermostat is lowered only while the stored heat will really
carry the room, somebody else's setpoint is never overwritten when that ends, and between the early stop and bedtime
every reader shows the sleep temperature the house is held to.

Everything goes through the engine's own entry points; ``_owner`` is the one place that names who has the code.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.climate_advisor import emitter_limiter as el
from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import CEILING_ESCALATION_SAVINGS_MARGIN_F
from tests.test_emitter_alpha_1956 import Env
from tests.test_emitter_phase4b_1775 import _emitter_stepper

EVENING = datetime(2026, 1, 13, 22, 0, tzinfo=UTC)  # 30 minutes before the 22:30 bedtime
BEDTIME = EVENING + timedelta(minutes=30)
AFTERNOON = datetime(2026, 1, 13, 14, 0, tzinfo=UTC)


def _owner(env: Env) -> Any:
    """Who decides about the radiators' stored heat."""
    return env.engine.radiator


def _hooks(env: Env, **over: Any) -> None:
    """The coordinator hands the model readers in; one of them is replaced."""
    readers: dict[str, Any] = {
        "coast": lambda _reading, _now: el.CoastView(peak_f=68.8, coast_min=45.0, confidence="ok"),
        "k": lambda: 1.0,
        "fraction": lambda: 0.75,
        "stepper": _emitter_stepper,
    }
    _owner(env).set_emitter_alpha_hooks(el.EmitterAlphaHooks(**(readers | over)))


def _fails(*_args: Any) -> Any:
    raise RuntimeError("the model cannot be read")


def _cold_day(mode: str = "heat") -> DayClassification:
    day = DayClassification(
        day_type="cold",
        trend_direction="stable",
        trend_magnitude=0,
        today_high=35,
        today_low=20,
        tomorrow_high=35,
        tomorrow_low=20,
    )
    day.hvac_mode = mode
    return day


def _evening(**cfg: Any) -> Env:
    env = Env(start=EVENING, cfg={"sleep_heat": 64.0, "sleep_cool": 74.0, **cfg})
    env.engine._current_classification = _cold_day()
    env.engine._last_outdoor_temp = 38.0
    _hooks(env)
    return env


def _stop_early(env: Env) -> bool:
    return env.run(_owner(env).maybe_stop_heating_early(env.sched.now()))


def _view(env: Env) -> dict[str, Any] | None:
    with env.sched.installed():
        return _owner(env).coast_adjustment_view()


# ── what every reader shows between the early stop and bedtime ─────────────────────────────────────────────────────
class TestBedtimeView:
    def test_the_early_stop_lowers_the_thermostat_and_the_view_names_bedtime(self):
        env = _evening()
        assert _view(env) is None  # nothing is acting yet
        assert _stop_early(env) is True
        assert env.sp() == [64.0]
        assert _view(env) == {
            "reason": "bedtime",
            "lowered_by_f": 4.0,
            "until": BEDTIME.isoformat(),
            "heat_f": 64.0,
        }

    def test_the_view_ends_at_bedtime(self):
        env = _evening()
        _stop_early(env)
        env.advance(29 * 60)
        assert _view(env)["reason"] == "bedtime"
        env.advance(60)
        assert _view(env) is None

    def test_a_sleep_temperature_that_moves_above_the_day_floor_is_never_a_negative_lowering(self):
        env = _evening()
        _stop_early(env)
        env.engine.config["sleep_heat"] = 70.0
        view = _view(env)
        assert view["lowered_by_f"] == 0.0 and view["heat_f"] == 70.0

    def test_the_savings_setting_and_an_empty_house_move_the_bands_the_view_reads(self):
        env = _evening()
        _stop_early(env)
        home = _view(env)
        env.engine._occupancy_mode = "away"
        away = _view(env)
        assert away["heat_f"] == 60.0 and away["lowered_by_f"] == 0.0  # the Away setback, day and night
        env.engine._occupancy_mode = "home"
        env.engine.config["aggressive_savings"] = True
        saving = _view(env)
        # Savings lets the day floor sag, not the night's: less is taken off at the early stop.
        assert home["lowered_by_f"] == 4.0 and saving["lowered_by_f"] == 4.0 - CEILING_ESCALATION_SAVINGS_MARGIN_F
        assert saving["heat_f"] == home["heat_f"] == 64.0

    @pytest.mark.parametrize("day", [None, "cool", "off"])
    def test_no_view_without_a_heating_day(self, day):
        env = _evening()
        _stop_early(env)
        env.engine._current_classification = None if day is None else _cold_day(day)
        assert _view(env) is None

    def test_no_view_once_the_setting_is_off(self):
        env = _evening()
        _stop_early(env)
        env.engine.config["emitter_overshoot_control"] = False
        assert _view(env) is None


# ── the early stop when the model cannot be read ───────────────────────────────────────────────────────────────────
class TestEarlyStopWithoutAModel:
    def test_no_early_stop_when_the_house_model_fails(self):
        env = _evening()
        _hooks(env, stepper=_fails)
        assert _stop_early(env) is False
        assert env.sp() == [] and _owner(env).ca_stop_mark() is None
        assert not _owner(env).stop_early_active(env.sched.now())

    def test_a_learned_share_that_fails_gives_the_default_three_quarters(self):
        """The coast is about 45 minutes: three quarters reach 30 minutes before bedtime, half of it does not."""
        env = _evening()
        _hooks(env, fraction=lambda: 0.5)
        assert _stop_early(env) is False and env.sp() == []
        _hooks(env, fraction=_fails)
        assert _stop_early(env) is True and env.sp() == [64.0]

    def test_a_heat_source_change_with_an_unreadable_model_gives_the_day_band_back(self, monkeypatch):
        env = _evening()
        _stop_early(env)
        now = env.sched.now()
        with env.sched.installed():
            assert _owner(env).reconcile_stop_early(now, source_changed=True) == "kept"
            monkeypatch.setattr(env.engine, "_get_indoor_temp_f", _fails)
            assert _owner(env).reconcile_stop_early(now, source_changed=True) == "restarted"
            assert not _owner(env).stop_early_active(now)


# ── the overshoot limiter: when it must not start ──────────────────────────────────────────────────────────────────
class TestLimiterHoldsOff:
    def _nothing_happened(self, env: Env) -> None:
        assert env.sp() == [68.0]  # the band's own write only
        assert env.events("overshoot_limit_started") == [] and _owner(env).ca_stop_mark() is None
        assert _view(env) is None

    def test_when_the_coast_cannot_be_predicted(self):
        env = Env()
        _hooks(env, coast=_fails)
        env.write()
        env.check()
        self._nothing_happened(env)

    def test_when_the_learned_correction_cannot_be_read(self):
        env = Env()
        _hooks(env, k=_fails)
        env.write()
        env.check()
        self._nothing_happened(env)

    @pytest.mark.parametrize(
        "runs",
        [
            [],  # nothing recorded yet
            [["2026-01-13T13:00:00+00:00", "2026-01-13T13:40:00+00:00"]],  # the last run is over
        ],
    )
    def test_when_the_thermostat_heats_but_no_run_is_open(self, runs):
        env = Env()
        env.engine.restore_state({"heating_runs": runs})
        env.write()
        env.check()
        self._nothing_happened(env)

    def test_after_the_zone_was_shut_down(self, caplog):
        env = Env()
        env.write()
        env.engine.cleanup()
        with caplog.at_level(logging.WARNING):
            env.check()
        self._nothing_happened(env)
        assert "asked to overshoot limit check" in caplog.text

    def test_while_another_setpoint_is_on_its_way(self):
        """The check that lands during a write leaves it alone; the next one decides on what it landed."""
        env = Env()
        send = env.hass.services.async_call
        checked = []

        async def _call(*args: Any, **kwargs: Any) -> Any:
            if not checked:
                checked.append(True)
                await _owner(env).overshoot_limit_check()
                checked.append(list(env.events("overshoot_limit_started")))
            return await send(*args, **kwargs)

        env.hass.services.async_call = _call
        env.write()
        assert checked == [True, []]
        self._nothing_happened(env)
        env.check()
        assert env.sp() == [68.0, 67.0]


# ── the overshoot limiter: what ends it, and who writes then ───────────────────────────────────────────────────────
class TestLimiterEnds:
    def _lowered(self) -> Env:
        env = Env()
        env.write()
        env.check()
        assert env.sp() == [68.0, 67.0]
        return env

    @pytest.mark.parametrize(
        ("owner", "reason"),
        [("_manual_override_active", "gate:occupant_change"), ("_paused_by_door", "gate:door_window_pause")],
    )
    def test_an_owners_setpoint_is_not_overwritten(self, owner, reason):
        env = self._lowered()
        setattr(env.engine, owner, True)
        env.advance(300)
        env.check()
        ended = env.events("overshoot_limit_ended")
        assert [e["reason"] for e in ended] == [reason]
        assert ended[0]["minutes"] == 5.0 and ended[0]["target"] == 68.0 and ended[0]["lowered_by_f"] == 1.0
        assert env.sp() == [68.0, 67.0]  # the owner's value stands
        assert _view(env) is None

    def test_a_window_open_without_a_pause_gets_the_plain_target_back(self):
        env = self._lowered()
        env.engine._sensor_check_callback = lambda: True
        env.advance(300)
        env.check()
        assert [e["reason"] for e in env.events("overshoot_limit_ended")] == ["gate:window_open"]
        assert env.sp() == [68.0, 67.0, 68.0]

    def test_a_dashboard_resume_under_way_ends_it(self, monkeypatch):
        env = self._lowered()
        monkeypatch.setattr(type(env.engine), "resume_restore_pending", property(lambda _self: True))
        env.advance(300)
        env.check()
        assert [e["reason"] for e in env.events("overshoot_limit_ended")] == ["gate:resume_restore"]
        assert env.sp() == [68.0, 67.0]

    def test_a_door_opened_a_moment_ago_changes_nothing_but_the_reading_counts(self):
        """The door is inside its delay: the limiter stays as it is. The readings taken meanwhile are kept, so the
        peak they show ends it as soon as the door is shut again."""
        env = self._lowered()
        env.set_room(69.0, "idle")
        env.advance(300)
        env.check()  # the highest mean so far
        env.engine._sensor_check_callback = lambda: True
        env.engine._sensor_debounce_pending_callback = lambda: True
        env.set_room(67.9)
        for _ in range(3):
            env.advance(300)
            env.check()
        assert env.events("overshoot_limit_ended") == [] and env.sp() == [68.0, 67.0]
        env.engine._sensor_check_callback = lambda: False
        env.set_room(69.0)
        env.check()  # one warm reading; the 10-minute mean still holds the two cooler ones
        assert [e["reason"] for e in env.events("overshoot_limit_ended")] == ["peaked"]
        assert env.sp() == [68.0, 67.0, 68.0]


# ── the heating runs a restart brings back ─────────────────────────────────────────────────────────────────────────
def test_damaged_heating_runs_are_dropped_and_the_good_ones_kept():
    env = Env(start=AFTERNOON)
    good = ["2026-01-13T12:00:00+00:00", "2026-01-13T12:30:00+00:00"]
    env.engine.restore_state(
        {
            "heating_runs": [
                "not a run",
                [good[0]],
                [good[0], good[1], good[1]],
                ["yesterday", good[1]],
                [good[0], "later"],
                good,
            ]
        }
    )
    assert env.engine.get_serializable_state()["heating_runs"] == [good]
    assert env.engine.radiator.heating_minutes_in_window(AFTERNOON) == 30.0


def test_a_run_open_at_the_restart_ends_when_the_heating_was_last_seen():
    seen, start = "2026-01-13T12:20:00+00:00", "2026-01-13T12:00:00+00:00"
    env = Env(start=AFTERNOON)
    env.engine.restore_state({"heating_runs": [[start, None]], "last_hvac_heating_active": seen})
    assert env.engine.get_serializable_state()["heating_runs"] == [[start, seen]]
    never = Env(start=AFTERNOON)
    never.engine.heat_or_cool._last_hvac_heating_active = None
    never.engine.restore_state({"heating_runs": [[start, None]]})
    assert never.engine.get_serializable_state()["heating_runs"] == [[start, start]]
