"""Issue #1872: an occupant's own heat (or cool) change survives a restart while a window is open.

Occupant view (2026-12-10): with a window open the occupant switched the heat on by hand; Climate Advisor left it
alone (a protected change). A restart 80 minutes later forgot that (clean slate, #263/#327), treated the window as
just opened, turned the heat Off and started the whole-house fan. Now the persisted change is re-armed at startup
coalescing, before the door/window decision, when a window is still open, the thermostat still shows the saved mode
and the grace has time left. The cool side takes the same path (owner: symmetric).

Drives the REAL engine through the headless coordinator (``restore_state()`` then ``_do_startup_coalesce()``).
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_coordinator import build_headless_coordinator
from tools.sim_harness.fake_hass import FakeState
from tools.sim_harness.ha_stubs import install_ha_stubs

install_ha_stubs()


def _build(*, mode: str, window_open: bool = True):
    coordinator, fake_hass, scheduler, event_log = build_headless_coordinator(skip_startup_coalesce=True)
    climate_entity = coordinator.config["climate_entity"]
    fake_hass.states.set(
        climate_entity,
        FakeState(
            state=mode,
            attributes={
                "hvac_action": "heating" if mode == "heat" else "cooling" if mode == "cool" else "idle",
                "hvac_modes": ["off", "heat", "cool"],
                "current_temperature": 69.6 if mode == "heat" else 75.0,
            },
        ),
    )
    coordinator._resolved_sensors = ["binary_sensor.window"]
    fake_hass.states.set("binary_sensor.window", FakeState(state="on" if window_open else "off", attributes={}))
    coordinator._read_live_remote_timer_provenance = lambda: None
    return coordinator, fake_hass, scheduler, event_log


def _persisted(scheduler, *, mode: str, remaining_s: float) -> dict:
    now = scheduler.now()
    return {
        "last_resume_source": "manual",
        "last_grace_trigger": "override_confirmed",
        "grace_end_time": (now + timedelta(seconds=remaining_s)).isoformat(),
        "grace_duration_seconds": 10800,
        "manual_override_mode": mode,
        "manual_override_source": "normal",
        "manual_override_time": (now - timedelta(minutes=80)).isoformat(),
    }


def _restart(coordinator, scheduler, state: dict) -> None:
    with scheduler.installed():
        coordinator.automation_engine.restore_state(state)
        run_coro(coordinator._do_startup_coalesce())
        scheduler.advance_to(scheduler.now())


def _mode_off_calls(fake_hass) -> list:
    return [c for c in fake_hass.action_log if "set_hvac_mode" in str(c) and "'off'" in str(c)]


@pytest.mark.parametrize("mode", ["heat", "cool"])
class TestOverrideSurvivesRestartWithWindowOpen:
    def test_override_and_grace_are_rearmed_and_the_thermostat_is_left_alone(self, mode: str) -> None:
        from custom_components.climate_advisor.override_grace_lifecycle import GraceState, OverrideConfirmState

        coordinator, fake_hass, scheduler, _log = _build(mode=mode)
        _restart(coordinator, scheduler, _persisted(scheduler, mode=mode, remaining_s=5400))
        ae = coordinator.automation_engine
        assert ae._manual_override_active is True and ae._manual_override_mode == mode
        assert ae._grace_active is True and ae._grace_protects_override is True
        assert ae._last_grace_trigger == "override_confirmed"
        assert ae.override_grace_lifecycle_state == (OverrideConfirmState.IDLE, GraceState.ACTIVE_PROTECTING_OVERRIDE)
        assert 5300 <= ae._grace_duration_seconds <= 5400  # the remaining time, not a fresh grace
        assert ae._natural_vent_active is False
        assert _mode_off_calls(fake_hass) == []

    def test_orphaned_grace_watchdog_leaves_it_alone(self, mode: str) -> None:
        coordinator, _fh, scheduler, _log = _build(mode=mode)
        _restart(coordinator, scheduler, _persisted(scheduler, mode=mode, remaining_s=3600))
        with scheduler.installed():
            coordinator._check_orphaned_grace()
        assert coordinator.automation_engine._manual_override_active is True
        assert coordinator.automation_engine._grace_active is True


class TestCleanSlateStillApplies:
    def test_window_closed_is_clean_slate(self) -> None:
        coordinator, _fh, scheduler, _log = _build(mode="heat", window_open=False)
        _restart(coordinator, scheduler, _persisted(scheduler, mode="heat", remaining_s=3600))
        assert coordinator.automation_engine._manual_override_active is False

    def test_thermostat_changed_during_the_outage_is_clean_slate(self) -> None:
        coordinator, _fh, scheduler, _log = _build(mode="cool")
        _restart(coordinator, scheduler, _persisted(scheduler, mode="heat", remaining_s=3600))
        assert coordinator.automation_engine._manual_override_active is False

    def test_grace_expired_while_down_is_clean_slate(self) -> None:
        coordinator, _fh, scheduler, _log = _build(mode="heat")
        _restart(coordinator, scheduler, _persisted(scheduler, mode="heat", remaining_s=-60))
        assert coordinator.automation_engine._manual_override_active is False

    def test_override_mode_is_persisted_only_while_active(self) -> None:
        coordinator, _fh, scheduler, _log = _build(mode="heat")
        ae = coordinator.automation_engine
        assert ae.get_serializable_state()["manual_override_mode"] is None
        ae._manual_override_active, ae._manual_override_mode = True, "heat"
        assert ae.get_serializable_state()["manual_override_mode"] == "heat"


class TestCoalescingAfterReconnectOnAColdMorning:
    """The incident path with the clean slate (no persisted override): the window sensor reconnected while open and
    startup coalescing asked the window-open question. 69.6 indoor, 44.4 outdoor, 68/74 band, low model: no fan."""

    def _build(self, *, hourly: list[dict] | None):
        coordinator, fake_hass, scheduler, event_log = build_headless_coordinator(
            config={
                "fan_mode": "whole_house_fan",
                "fan_entity": "fan.whf",
                "comfort_heat": 68.0,
                "comfort_cool": 74.0,
            },
            skip_startup_coalesce=True,
        )
        fake_hass.states.set(
            coordinator.config["climate_entity"],
            FakeState(
                state="heat",
                attributes={
                    "hvac_action": "heating",
                    "hvac_modes": ["off", "heat", "cool"],
                    "current_temperature": 69.6,
                },
            ),
        )
        fake_hass.states.set("fan.whf", FakeState(state="off", attributes={}))
        coordinator._resolved_sensors = ["binary_sensor.window"]
        # The reconnect blip: unavailable, then open again (the coordinator skips the debounce for it).
        fake_hass.states.set("binary_sensor.window", FakeState(state="unavailable", attributes={}))
        fake_hass.states.set("binary_sensor.window", FakeState(state="on", attributes={}))
        coordinator._read_live_remote_timer_provenance = lambda: None
        coordinator._last_outdoor_temp = 44.4
        coordinator.automation_engine._last_outdoor_temp = 44.4
        if hourly is not None:
            start = scheduler.now()
            coordinator._hourly_forecast_temps = [
                {"temperature": 48.0, "datetime": (start + timedelta(hours=h)).isoformat()} for h in range(1, 25)
            ]
        return coordinator, fake_hass, scheduler, event_log

    @pytest.mark.parametrize("hourly", [True, None])
    def test_no_fan_start(self, hourly: bool | None) -> None:
        coordinator, fake_hass, scheduler, _log = self._build(hourly=[] if hourly else None)
        with scheduler.installed():
            run_coro(coordinator._do_startup_coalesce())
        assert coordinator.automation_engine._natural_vent_active is False
        assert not [c for c in fake_hass.action_log if "fan.whf" in str(c) and "turn_on" in str(c)]


class TestRestoreOrderWithTheOccupantsFanRun:
    """Review A6 (#1205 F3): a persisted heat change and the occupant's own fan run. Only one grace is persisted (the
    latest manual change's), so the latest change wins after the restart: a heat change made after the fan run is
    restored; a fan run made after the heat change is restored and the heat change is not."""

    def _build_with_fan(self, *, mode: str, fan_on: bool):
        coordinator, fake_hass, scheduler, event_log = _build(mode=mode)
        state = fake_hass.states.get(coordinator.config["climate_entity"])
        attrs = dict(state.attributes)
        attrs["fan_mode"] = "on" if fan_on else "auto"
        fake_hass.states.set(coordinator.config["climate_entity"], FakeState(state=mode, attributes=attrs))
        return coordinator, fake_hass, scheduler, event_log

    def test_heat_change_after_the_fan_run_is_restored(self) -> None:
        coordinator, _fh, scheduler, _log = self._build_with_fan(mode="heat", fan_on=False)
        state = _persisted(scheduler, mode="heat", remaining_s=3600)
        state["fan_override_until"] = (scheduler.now() + timedelta(minutes=50)).isoformat()
        _restart(coordinator, scheduler, state)
        ae = coordinator.automation_engine
        assert ae._manual_override_active is True and ae._manual_override_mode == "heat"
        assert ae._last_grace_trigger == "override_confirmed"

    def test_fan_run_after_the_heat_change_wins(self) -> None:
        coordinator, _fh, scheduler, _log = self._build_with_fan(mode="heat", fan_on=True)
        state = _persisted(scheduler, mode="heat", remaining_s=3600)
        state["last_grace_trigger"] = "fan_manual_override"  # the fan run was the latest manual change
        _restart(coordinator, scheduler, state)
        ae = coordinator.automation_engine
        assert ae._manual_override_active is False  # only the latest change's grace survives a restart


class TestRearmNeedsARealGrace:
    def test_no_grace_no_override(self) -> None:
        """Review A6: when no grace can start (e.g. the engine is shutting down), no override is set: an override with
        no grace behind it would never expire."""
        coordinator, _fh, scheduler, _log = _build(mode="heat")
        ae = coordinator.automation_engine
        with scheduler.installed():
            ae.restore_state(_persisted(scheduler, mode="heat", remaining_s=3600))
            ae._start_grace_period_action = lambda *_a, **_k: False
            assert ae.rearm_manual_override_after_restart(window_open=True) is False
        assert ae._manual_override_active is False and ae._manual_override_mode is None
