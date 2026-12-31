"""Tests for nat-vent thermostat cycling (Bug 3, Issue #321).

Natural ventilation now acts as an active thermostat: the fan cycles on/off based
on indoor temperature relative to the comfort band midpoint. Tests cover:
  - nat_vent_temperature_check(): midpoint thresholds for fan on/off
  - _deactivate_fan(restore_hvac=False): cycling-off does not restore HVAC mode
  - Fan status: 'nat-vent (session active, fan idle)' when session active, fan off

Occupant framing: previously the fan ran continuously during nat-vent, potentially
over-cooling the home. Now the fan cycles to hold the indoor temperature at the band
midpoint, improving comfort and reducing noise.

Since nat_vent_temperature_check() and _deactivate_fan(restore_hvac=...) are not
yet in the codebase (implemented by C2/C3), tests replicate the expected logic
inline — same pattern as test_fan_control.py and test_contact_status.py.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.climate_advisor.automation import AutomationEngine, FanCommandResult
from custom_components.climate_advisor.const import (
    CONF_FAN_MODE,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _consume_coroutine(coro):
    """Close coroutine to prevent 'never awaited' RuntimeWarning."""
    coro.close()


def _make_automation_engine(config_overrides: dict | None = None) -> AutomationEngine:
    """Create an AutomationEngine with mocked HA dependencies."""
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
    hass.states = MagicMock()

    config = {
        "comfort_heat": 68,
        "comfort_cool": 74,
        "setback_heat": 60,
        "setback_cool": 80,
        "notify_service": "notify.notify",
        CONF_FAN_MODE: FAN_MODE_HVAC,
        "nat_vent_hysteresis_f": 1.0,
    }
    if config_overrides:
        config.update(config_overrides)

    engine = AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.forecast_home",
        door_window_sensors=["binary_sensor.front_door"],
        notify_service="notify.notify",
        config=config,
    )
    return engine


def _compute_nat_vent_cycling_thresholds(comfort_heat: float, comfort_cool: float, hysteresis_f: float = 1.0):
    """Compute nat-vent fan cycling thresholds from comfort band.

    Replicates the threshold logic expected in nat_vent_temperature_check():
      midpoint = (comfort_heat + comfort_cool) / 2
      off_threshold = midpoint - hysteresis_f   (fan turns off when indoor falls here)
      on_threshold  = midpoint + hysteresis_f   (fan turns on when indoor rises here)
    """
    midpoint = (comfort_heat + comfort_cool) / 2.0
    off_threshold = midpoint - hysteresis_f
    on_threshold = midpoint + hysteresis_f
    return midpoint, off_threshold, on_threshold


def _simulate_nat_vent_temperature_check(
    ae: AutomationEngine,
    indoor_temp: float,
    emitted_events: list,
) -> None:
    """Replicate nat_vent_temperature_check() logic inline.

    This mirrors the expected implementation in automation.py (Bug 3 fix):

    def nat_vent_temperature_check(self, indoor_temp: float) -> None:
        if not self._natural_vent_active:
            return
        comfort_heat = float(self.config.get("comfort_heat", 70))
        comfort_cool = float(self.config.get("comfort_cool", 75))
        hysteresis_f = float(self.config.get("nat_vent_hysteresis_f", 1.0))
        midpoint = (comfort_heat + comfort_cool) / 2.0
        off_threshold = midpoint - hysteresis_f
        on_threshold  = midpoint + hysteresis_f

        if self._fan_active and indoor_temp <= off_threshold:
            # Fan cycling off — indoor reached midpoint-1; NOT a hard session exit
            asyncio.get_event_loop().run_until_complete(
                self._deactivate_fan(reason="nat-vent cycling", restore_hvac=False))
            self._emit_event_callback("nat_vent_fan_off", {
                "indoor_temp": indoor_temp,
                "off_threshold": off_threshold,
            })
        elif not self._fan_active and indoor_temp >= on_threshold:
            # Fan cycling on — indoor reached midpoint+1 AND outdoor < indoor
            outdoor = self._last_outdoor_temp
            if outdoor is not None and outdoor < indoor_temp:
                asyncio.get_event_loop().run_until_complete(
                    self._activate_fan(reason="nat-vent cycling"))
                self._emit_event_callback("nat_vent_fan_on", {
                    "indoor_temp": indoor_temp,
                    "on_threshold": on_threshold,
                })
    """
    if not ae.natural_vent.active:
        return

    comfort_heat = float(ae.config.get("comfort_heat", 70))
    comfort_cool = float(ae.config.get("comfort_cool", 75))
    hysteresis_f = float(ae.config.get("nat_vent_hysteresis_f", 1.0))
    midpoint = (comfort_heat + comfort_cool) / 2.0
    off_threshold = midpoint - hysteresis_f
    on_threshold = midpoint + hysteresis_f

    if ae.fan_owner.active and indoor_temp <= off_threshold:
        # Fan cycling off — do NOT restore HVAC (cycling, not session end)
        ae._deactivate_fan_called_with_restore = False
        ae.fan_owner.active = False
        emitted_events.append(("nat_vent_fan_off", {"indoor_temp": indoor_temp, "off_threshold": off_threshold}))
    elif not ae.fan_owner.active and indoor_temp >= on_threshold:
        outdoor = getattr(ae, "_last_outdoor_temp", None)
        if outdoor is not None and outdoor < indoor_temp:
            ae.fan_owner.active = True
            emitted_events.append(("nat_vent_fan_on", {"indoor_temp": indoor_temp, "on_threshold": on_threshold}))


def _compute_fan_status_extended(ae: AutomationEngine, hass_states_get=None) -> str:
    """Replicate fan.status including new nat-vent idle state.

    Extends the existing fan.status logic with:
      - 'nat-vent (session active, fan idle)': session active but fan cycling off
    """
    fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
    if fan_mode == FAN_MODE_DISABLED:
        return "disabled"
    if ae.fan_owner.override_active:
        return "running (manual override)" if ae.fan_owner.active else "off (manual override)"
    if ae.fan_owner.active:
        return "active"
    # NEW: nat-vent session active but fan cycling-off
    if getattr(ae.natural_vent, "active", False) and not ae.fan_owner.active:
        return "nat-vent (session active, fan idle)"
    return "inactive"


# ---------------------------------------------------------------------------
# TestNatVentTemperatureCheck: cycling on/off at midpoint thresholds
# ---------------------------------------------------------------------------


class TestNatVentTemperatureCheck:
    """nat_vent_temperature_check() cycles fan based on midpoint thresholds.

    Config: comfort_heat=68, comfort_cool=74 → midpoint=71, off=70, on=72
    """

    def test_thresholds_computed_correctly(self):
        """Verify midpoint/off/on thresholds for comfort_heat=68, comfort_cool=74."""
        midpoint, off, on = _compute_nat_vent_cycling_thresholds(68, 74, 1.0)
        assert midpoint == 71.0
        assert off == 70.0
        assert on == 72.0

    def test_fan_cycles_off_at_off_threshold(self):
        """Fan turns off when indoor reaches off_threshold=70.

        Occupant: fan pauses cycling to avoid overcooling below 70°F.
        """
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = True
        ae._last_outdoor_temp = 65.0
        ae._deactivate_fan_called_with_restore = None

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=70.0, emitted_events=events)

        assert ae.fan_owner.active is False
        nat_off_events = [e for e in events if e[0] == "nat_vent_fan_off"]
        assert len(nat_off_events) == 1
        assert nat_off_events[0][1]["indoor_temp"] == 70.0

    def test_fan_cycles_off_below_off_threshold(self):
        """Fan turns off when indoor drops below off_threshold (69°F < 70°F)."""
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = True
        ae._last_outdoor_temp = 65.0

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=69.0, emitted_events=events)

        assert ae.fan_owner.active is False
        assert any(e[0] == "nat_vent_fan_off" for e in events)

    def test_fan_does_not_cycle_off_above_off_threshold(self):
        """Fan stays on when indoor is between thresholds (71°F > 70°F off threshold)."""
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = True
        ae._last_outdoor_temp = 65.0

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=71.0, emitted_events=events)

        # Fan still on — in the dead band
        assert ae.fan_owner.active is True
        assert not any(e[0] == "nat_vent_fan_off" for e in events)

    def test_fan_cycles_on_at_on_threshold(self):
        """Fan turns on when indoor reaches on_threshold=72 and outdoor < indoor.

        Occupant: home has warmed back up; fan resumes free cooling.
        """
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = False
        ae._last_outdoor_temp = 65.0  # outdoor < indoor=72

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=72.0, emitted_events=events)

        assert ae.fan_owner.active is True
        nat_on_events = [e for e in events if e[0] == "nat_vent_fan_on"]
        assert len(nat_on_events) == 1
        assert nat_on_events[0][1]["indoor_temp"] == 72.0

    def test_fan_does_not_cycle_on_when_outdoor_warm(self):
        """Fan does NOT cycle on when outdoor >= indoor — no cooling benefit.

        Occupant: running the fan with warm outdoor air would heat the home.
        """
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = False
        ae._last_outdoor_temp = 73.0  # outdoor >= indoor=72 — gate fails

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=72.0, emitted_events=events)

        assert ae.fan_owner.active is False
        assert not any(e[0] == "nat_vent_fan_on" for e in events)

    def test_fan_does_not_cycle_on_when_fan_already_active(self):
        """No duplicate activation when fan is already running."""
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = True  # already running
        ae._last_outdoor_temp = 65.0

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=73.0, emitted_events=events)

        # No "on" event since fan was already active; no "off" since 73>70
        assert not any(e[0] == "nat_vent_fan_on" for e in events)

    def test_no_cycling_when_nat_vent_not_active(self):
        """nat_vent_temperature_check is a no-op when nat-vent session is not active."""
        ae = _make_automation_engine()
        ae.natural_vent.active = False
        ae.fan_owner.active = True
        ae._last_outdoor_temp = 65.0

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=70.0, emitted_events=events)

        # Fan state unchanged — method should have returned early
        assert ae.fan_owner.active is True
        assert events == []

    def test_cycling_off_leaves_nat_vent_session_active(self):
        """Fan cycling off does not end the nat-vent session.

        Occupant: nat-vent mode stays active so the fan resumes when indoor
        warms up again — the session only ends on a hard exit (floor breach, etc).
        """
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = True
        ae._last_outdoor_temp = 65.0

        events = []
        _simulate_nat_vent_temperature_check(ae, indoor_temp=70.0, emitted_events=events)

        # Fan off, but session still active
        assert ae.fan_owner.active is False
        assert ae.natural_vent.active is True

    def test_full_cycle_off_then_on(self):
        """Fan cycles off then on in sequence — full midpoint hysteresis loop."""
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = True
        ae._last_outdoor_temp = 65.0

        events = []

        # Step 1: indoor drops to 70 → fan off
        _simulate_nat_vent_temperature_check(ae, indoor_temp=70.0, emitted_events=events)
        assert ae.fan_owner.active is False

        # Step 2: indoor rises to 72 → fan on
        _simulate_nat_vent_temperature_check(ae, indoor_temp=72.0, emitted_events=events)
        assert ae.fan_owner.active is True

        off_events = [e for e in events if e[0] == "nat_vent_fan_off"]
        on_events = [e for e in events if e[0] == "nat_vent_fan_on"]
        assert len(off_events) == 1
        assert len(on_events) == 1


# ---------------------------------------------------------------------------
# TestNatVentFanStatusNewValue: 'nat-vent (session active, fan idle)'
# ---------------------------------------------------------------------------


class TestNatVentFanStatusNewValue:
    """Fan status returns new value when session active but fan cycling-off."""

    def test_fan_status_nat_vent_session_active_fan_idle(self):
        """fan.status returns 'nat-vent (session active, fan idle)'.

        Occupant: the dashboard shows the nat-vent session is still running
        even when the fan is temporarily off between cycles.
        """
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = False
        ae.fan_owner.override_active = False

        status = _compute_fan_status_extended(ae)
        assert status == "nat-vent (session active, fan idle)"

    def test_fan_status_active_when_fan_running_in_nat_vent(self):
        """When nat-vent session active AND fan running, status is 'active'."""
        ae = _make_automation_engine()
        ae.natural_vent.active = True
        ae.fan_owner.active = True
        ae.fan_owner.override_active = False

        status = _compute_fan_status_extended(ae)
        assert status == "active"

    def test_fan_status_inactive_when_no_session(self):
        """When no nat-vent session and fan is off, status is 'inactive'."""
        ae = _make_automation_engine()
        ae.natural_vent.active = False
        ae.fan_owner.active = False
        ae.fan_owner.override_active = False

        status = _compute_fan_status_extended(ae)
        assert status == "inactive"

    def test_fan_status_disabled_when_fan_mode_disabled(self):
        """'disabled' returned when fan_mode=disabled regardless of session state."""
        ae = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_DISABLED})
        ae.natural_vent.active = True
        ae.fan_owner.active = False
        ae.fan_owner.override_active = False

        status = _compute_fan_status_extended(ae)
        assert status == "disabled"


# ---------------------------------------------------------------------------
# TestNatVentRestoreHvac: restore_hvac=False for WHF cycling
# ---------------------------------------------------------------------------


class TestNatVentRestoreHvac:
    """_deactivate_fan restore_hvac=False does not restore HVAC for WHF cycling."""

    def _simulate_deactivate_fan(self, ae: AutomationEngine, *, restore_hvac: bool) -> list:
        """Replicate _deactivate_fan() with restore_hvac parameter (Bug 3 addition).

        Expected implementation in automation.py:

        async def _deactivate_fan(self, *, reason: str, restore_hvac: bool = True) -> None:
            fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            ...
            if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
                # turn off fan entity
                if restore_hvac and self._pre_fan_hvac_mode is not None:
                    await self._set_hvac_mode(self._pre_fan_hvac_mode, reason=...)
                    self._pre_fan_hvac_mode = None
            ...
            self._fan_active = False

        When restore_hvac=False (nat-vent cycling): HVAC mode is NOT restored,
        _pre_fan_hvac_mode stays intact so a future hard exit can still restore it.
        """
        # Track calls without invoking AsyncMock (avoids unawaited-coroutine warnings).
        fan_entity_calls: list[str] = []
        hvac_mode_calls: list[str] = []

        if ae.config.get(CONF_FAN_MODE) in (FAN_MODE_WHOLE_HOUSE,):
            # Fan entity turn off (always happens)
            fan_entity = ae.config.get("fan_entity", "fan.whole_house")
            fan_entity_calls.append(fan_entity)  # record instead of calling AsyncMock

            if restore_hvac and getattr(ae.fan_owner, "pre_fan_hvac_mode", None) is not None:
                prior_mode = ae.fan_owner.pre_fan_hvac_mode
                hvac_mode_calls.append(prior_mode)
                ae.fan_owner.pre_fan_hvac_mode = None

        ae.fan_owner.active = False
        return hvac_mode_calls

    def test_whf_cycling_off_does_not_restore_hvac(self):
        """WHF cycling off (restore_hvac=False) does NOT restore prior HVAC mode.

        Occupant: mid-cycle fan pause is a temporary comfort control action —
        the prior HVAC mode must remain stored for when the session fully ends.
        """
        ae = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, "fan_entity": "fan.whole_house"})
        ae.fan_owner.pre_fan_hvac_mode = "cool"
        ae.fan_owner.active = True

        hvac_calls = self._simulate_deactivate_fan(ae, restore_hvac=False)

        # No HVAC restore
        assert hvac_calls == []
        # _pre_fan_hvac_mode preserved for hard exit
        assert ae.fan_owner.pre_fan_hvac_mode == "cool"
        assert ae.fan_owner.active is False

    def test_whf_hard_exit_restores_hvac(self):
        """WHF hard exit (restore_hvac=True, default) restores prior HVAC mode.

        Occupant: when nat-vent session ends (e.g. comfort floor reached),
        HVAC resumes in the mode it was in before nat-vent started.
        """
        ae = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, "fan_entity": "fan.whole_house"})
        ae.fan_owner.pre_fan_hvac_mode = "cool"
        ae.fan_owner.active = True

        hvac_calls = self._simulate_deactivate_fan(ae, restore_hvac=True)

        # HVAC was restored
        assert "cool" in hvac_calls
        # _pre_fan_hvac_mode consumed
        assert ae.fan_owner.pre_fan_hvac_mode is None
        assert ae.fan_owner.active is False

    def test_hvac_restore_skipped_when_no_pre_fan_mode(self):
        """No restore if _pre_fan_hvac_mode is None (e.g. nat-vent without prior suppression)."""
        ae = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, "fan_entity": "fan.whole_house"})
        ae.fan_owner.pre_fan_hvac_mode = None
        ae.fan_owner.active = True

        hvac_calls = self._simulate_deactivate_fan(ae, restore_hvac=True)

        assert hvac_calls == []
        assert ae.fan_owner.active is False

    def test_hvac_fan_mode_no_hvac_restoration_needed(self):
        """HVAC fan mode (hvac_fan) does not involve HVAC suppression — no restore needed."""
        ae = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        ae.fan_owner.pre_fan_hvac_mode = None
        ae.fan_owner.active = True

        hvac_calls = self._simulate_deactivate_fan(ae, restore_hvac=True)

        # hvac_fan mode doesn't have a whole-house fan to turn off
        assert hvac_calls == []
        assert ae.fan_owner.active is False


# ---------------------------------------------------------------------------
# TestNatVentSleepWindowCycling: sleep-window branch uses sleep_heat target
# ---------------------------------------------------------------------------

# Patched 'now' values for sleep-window cycling tests
_SLEEP_NOW_THERMO = datetime(2026, 7, 21, 1, 0, 0)  # 01:00 — inside 22:30–07:00 window
_AWAKE_NOW_THERMO = datetime(2026, 7, 21, 14, 0, 0)  # 14:00 — outside sleep window

_DT_NOW_THERMO_PATH = "custom_components.climate_advisor.automation.dt_util.now"
_IN_SLEEP_WINDOW_PATH = "custom_components.climate_advisor.natural_ventilation._in_sleep_window"


def _make_sleep_engine(
    indoor_f: float,
    sleep_heat: float = 65.0,
    comfort_heat: float = 68.0,
    comfort_cool: float = 74.0,
    hysteresis: float = 1.0,
    fan_active: bool = True,
    outdoor_f: float = 60.0,
) -> AutomationEngine:
    """Engine pre-wired for sleep-window cycling tests."""
    ae = _make_automation_engine(
        {
            "comfort_heat": comfort_heat,
            "comfort_cool": comfort_cool,
            "sleep_heat": sleep_heat,
            "sleep_time": "22:30",
            "wake_time": "07:00",
            "nat_vent_hysteresis_f": hysteresis,
            CONF_FAN_MODE: FAN_MODE_HVAC,
        }
    )
    ae.natural_vent.active = True
    ae.fan_owner.active = fan_active
    ae.fan_owner.override_active = False
    ae._last_outdoor_temp = outdoor_f
    ae.fan_owner.deactivate = AsyncMock()
    ae.fan_owner.activate = AsyncMock()
    ae._async_save_state = AsyncMock()
    ae._get_indoor_temp_f = MagicMock(return_value=indoor_f)
    return ae


class TestNatVentSleepWindowCycling:
    """nat_vent_temperature_check() uses sleep_heat+hysteresis as target during sleep window.

    sleep_heat=65, hysteresis=1 → target=66, off_threshold=65, on_threshold=67.
    During daytime the midpoint (comfort_heat+comfort_cool)/2 is used as before.

    Occupant experience: overnight cycling cools the home toward the sleep floor
    (65°F) rather than the daytime midpoint (71°F), delivering deeper free cooling
    without the AC ever turning on.
    """

    def test_sleep_window_fan_off_at_sleep_heat_floor(self):
        """Fan cycles off when indoor reaches sleep_heat (off_threshold=65) in sleep window.

        sleep_heat=65, hysteresis=1 → target=66, off_threshold=65.
        indoor=65 ≤ 65 → fan off, session stays alive.
        Occupant: fan pauses when the room reaches the sleep floor; AC not needed.
        """
        ae = _make_sleep_engine(indoor_f=65.0, sleep_heat=65.0, hysteresis=1.0, fan_active=True)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(65.0, outdoor=ae._last_outdoor_temp))

        ae.fan_owner.deactivate.assert_called_once()
        call_kwargs = ae.fan_owner.deactivate.call_args[1]
        assert call_kwargs.get("restore_hvac") is False, (
            f"Sleep-window cycling off must pass restore_hvac=False; got: {call_kwargs}"
        )
        # Session stays alive — only the fan is paused
        assert ae.natural_vent.active is True
        event_names = [e[0] for e in emitted]
        assert "nat_vent_fan_off" in event_names, f"Expected nat_vent_fan_off; got: {event_names}"

    def test_sleep_window_fan_stays_on_above_off_threshold(self):
        """Fan stays on when indoor=66 (> off_threshold=65) in sleep window.

        sleep_heat=65, hysteresis=1 → off_threshold=65.
        indoor=66 > 65 → no fan-off action; fan stays running.
        Occupant: room hasn't reached the sleep floor yet — fan keeps cooling.
        """
        ae = _make_sleep_engine(indoor_f=66.0, sleep_heat=65.0, hysteresis=1.0, fan_active=True)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(66.0, outdoor=ae._last_outdoor_temp))

        ae.fan_owner.deactivate.assert_not_called()
        ae.fan_owner.activate.assert_not_called()
        assert "nat_vent_fan_off" not in [e[0] for e in emitted]

    def test_sleep_window_fan_on_at_sleep_heat_plus_2x_hysteresis(self):
        """Fan cycles back on when indoor reaches on_threshold (sleep_heat + 2×hysteresis) in sleep window.

        sleep_heat=65, hysteresis=1 → target=66, on_threshold=67.
        indoor=67, fan_active=False, outdoor=60 < 67 → fan cycles on.
        Occupant: home warmed back above 67°F overnight; fan resumes free cooling.
        """
        ae = _make_sleep_engine(
            indoor_f=67.0,
            sleep_heat=65.0,
            hysteresis=1.0,
            fan_active=False,
            outdoor_f=60.0,
        )
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(67.0, outdoor=ae._last_outdoor_temp))

        ae.fan_owner.activate.assert_called_once()
        event_names = [e[0] for e in emitted]
        assert "nat_vent_fan_on" in event_names, f"Expected nat_vent_fan_on; got: {event_names}"

    def test_daytime_still_uses_midpoint_not_sleep_heat(self):
        """Daytime (sleep_window=False) uses comfort midpoint, not sleep_heat.

        comfort_heat=68, comfort_cool=74 → midpoint=71, off_threshold=70.
        sleep_heat=65 — must be ignored outside sleep window.
        indoor=70 (= daytime off_threshold), fan_active=True → fan cycles off.
        Occupant: daytime cycling is unchanged by the sleep-window feature.
        """
        ae = _make_sleep_engine(indoor_f=70.0, sleep_heat=65.0, comfort_heat=68.0, comfort_cool=74.0, fan_active=True)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        # Patch _in_sleep_window to return False (daytime)
        with patch(_IN_SLEEP_WINDOW_PATH, return_value=False):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(70.0, outdoor=ae._last_outdoor_temp))

        ae.fan_owner.deactivate.assert_called_once()
        # Verify the nat_vent_fan_off event carries the daytime target (71°F), not sleep target (66°F)
        off_events = [e for e in emitted if e[0] == "nat_vent_fan_off"]
        assert len(off_events) == 1, f"Expected one nat_vent_fan_off event; got: {emitted}"
        assert off_events[0][1]["target"] == 71.0, (
            f"Daytime target must be midpoint 71.0, not sleep target; got: {off_events[0][1]['target']}"
        )

    def test_sleep_window_hard_floor_ends_session_at_sleep_heat_minus_hysteresis(self):
        """Hard floor exit terminates the session at sleep_heat - hysteresis during sleep window.

        sleep_heat=65, hysteresis=1 → hard exit floor=64.
        indoor=64 ≤ 64 → session ends, HVAC restored.
        Cycling-off threshold (65) is above the hard floor so cycling can always fire first.
        Occupant: if the home falls 1°F below the sleep floor the engine heats it back up.
        """
        ae = _make_sleep_engine(indoor_f=64.0, sleep_heat=65.0, comfort_heat=68.0, hysteresis=1.0, fan_active=True)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        # Issue #821: pre-arm the COMFORT_FLOOR candidate as already sustained (well
        # over 90s before the fixed test clock) — without this, sustain-confirmation
        # defers the hard exit for this single call, and the test falls through to the
        # unrelated cycling-off branch instead of the hard-exit branch it's testing.
        from custom_components.climate_advisor.nat_vent_exit import NatVentExitReason

        ae.natural_vent._nat_vent_exit_candidate_reason = NatVentExitReason.COMFORT_FLOOR
        ae.natural_vent._nat_vent_exit_candidate_since = _SLEEP_NOW_THERMO - timedelta(hours=1)
        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(64.0, outdoor=ae._last_outdoor_temp))

        # Hard exit fires — session ends, HVAC is restored. Issue #411: this now routes
        # through _exit_nat_vent(), which relies on _deactivate_fan()'s restore_hvac=True
        # default rather than passing it explicitly — so the kwarg may be absent from the
        # call rather than present-and-True; either way restore_hvac must not be False.
        ae.fan_owner.deactivate.assert_called_once()
        call_kwargs = ae.fan_owner.deactivate.call_args[1]
        assert call_kwargs.get("restore_hvac", True) is True, (
            f"Hard floor exit must not suppress HVAC restore; got: {call_kwargs}"
        )
        # The activity log's fan-deactivated reason must state the WHY with real numbers
        # (not just an internal identifier like "nat_vent_floor_exit").
        reason = call_kwargs.get("reason", "")
        assert "64.0" in reason, f"reason must state the actual indoor temp; got: {reason!r}"
        assert "sleep" in reason.lower(), f"reason must identify the sleep-window context; got: {reason!r}"
        assert ae.natural_vent.active is False, "Hard floor exit must end the nat-vent session"
        floor_exit_events = [e for e in emitted if e[0] == "nat_vent_comfort_floor_exit"]
        assert floor_exit_events, f"Expected nat_vent_comfort_floor_exit; got: {emitted}"
        assert "fan_device" in floor_exit_events[0][1], "Issue #402: exit events must identify the fan mechanism"


# ---------------------------------------------------------------------------
# TestNatVentReactivationFloorSleepAware: Issue #417 regression
# ---------------------------------------------------------------------------
#
# Real incident: comfort_heat=68, sleep_heat=64, sleep window 20:30-06:30. Indoor
# hovered at 67-70F overnight — above the correct sleep floor (64) but flapping
# across the wrong flat daytime floor (68) that the (since-deleted) _nat_vent_may_reactivate() and its
# callers used unconditionally. Config below mirrors the real incident values.


class TestNatVentReactivationFloorSleepAware:
    """_nat_vent_reactivation_floor() must use sleep_heat during the sleep window."""

    def test_returns_daytime_cycling_off_threshold_outside_sleep_window(self):
        """Issue #775: the daytime branch no longer returns raw comfort_heat — it
        returns the same cycling-off threshold ((comfort_heat+comfort_cool)/2 -
        hysteresis) a live session already uses, so a stopped session can't restart
        below where a continuously-running one would have cycled off. With
        comfort_heat=68, comfort_cool default 74 (DEFAULT_COMFORT_COOL), hysteresis
        default 1.0: (68+74)/2-1 = 70.0."""
        ae = _make_automation_engine({"comfort_heat": 68.0, "sleep_heat": 64.0})
        with patch(_IN_SLEEP_WINDOW_PATH, return_value=False):
            assert ae.natural_vent.nat_vent_reactivation_floor() == 70.0

    def test_returns_sleep_heat_inside_sleep_window(self):
        ae = _make_automation_engine({"comfort_heat": 68.0, "sleep_heat": 64.0})
        with patch(_IN_SLEEP_WINDOW_PATH, return_value=True):
            assert ae.natural_vent.nat_vent_reactivation_floor() == 64.0

    def test_falls_back_to_comfort_heat_if_sleep_heat_unset(self):
        ae = _make_automation_engine({"comfort_heat": 68.0})
        ae.config.pop("sleep_heat", None)
        with patch(_IN_SLEEP_WINDOW_PATH, return_value=True):
            assert ae.natural_vent.nat_vent_reactivation_floor() == 68.0


class TestReconcileFanOnStartupSleepAwareFloor:
    """reconcile_fan_on_startup() eligibility must use the sleep-aware floor (Issue #417).

    Real incident values: comfort_heat=68, sleep_heat=64. Indoor=67F sits below the
    (wrong) daytime floor but above the (correct) sleep floor — this is exactly the
    band that caused the observed ~5min overnight flapping.
    """

    def _make_reconcile_engine(self, fan_mode: str = FAN_MODE_WHOLE_HOUSE) -> AutomationEngine:
        # Issue #984: defaults to FAN_MODE_WHOLE_HOUSE rather than FAN_MODE_HVAC — the
        # turn-off/_exit_nat_vent()-routing behavior these tests exercise is now scoped to
        # WHF/BOTH archetypes only. FAN_MODE_HVAC's daytime-ineligible case silently adopts
        # instead (see test_daytime_ineligible_hvac_archetype_adopts_silently below).
        ae = _make_automation_engine(
            {
                "comfort_heat": 68.0,
                "comfort_cool": 74.0,
                "sleep_heat": 64.0,
                "sleep_time": "20:30",
                "wake_time": "06:30",
                "nat_vent_hysteresis_f": 1.0,
                CONF_FAN_MODE: fan_mode,
            }
        )
        ae.fan_owner.active = False
        ae.natural_vent.active = False
        ae.fan_owner.override_active = False
        ae.natural_vent.exit_nat_vent = AsyncMock()
        ae.fan_owner.start_fan_thermo_backstop = MagicMock()
        ae._record_action = MagicMock()
        return ae

    def test_indoor_between_sleep_floor_and_daytime_floor_is_eligible_at_night(self):
        """indoor=67F: below comfort_heat(68) but above sleep_heat(64) — must adopt, not turn off.

        Before the Issue #417 fix, this evaluated indoor(67) > comfort_heat(68) == False and
        force-deactivated a fan CA had legitimately just turned on for nat-vent.
        """
        ae = self._make_reconcile_engine()
        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(
                ae.fan_owner.reconcile(
                    indoor=67.0,
                    outdoor=59.0,
                    thermostat_fan_running=True,
                    any_sensor_open=True,
                )
            )

        ae.natural_vent.exit_nat_vent.assert_not_called()
        assert ae.fan_owner.active is True
        assert ae.natural_vent.active is True

    def test_indoor_between_sleep_floor_and_daytime_floor_is_ineligible_in_daytime(self):
        """Same indoor=67F reading during the daytime must still be ineligible (comfort_heat applies)."""
        ae = self._make_reconcile_engine()
        with patch(_IN_SLEEP_WINDOW_PATH, return_value=False):
            asyncio.run(
                ae.fan_owner.reconcile(
                    indoor=67.0,
                    outdoor=59.0,
                    thermostat_fan_running=True,
                    any_sensor_open=True,
                )
            )

        ae.natural_vent.exit_nat_vent.assert_called_once()

    def test_turn_off_branch_routes_through_exit_nat_vent_with_specific_event(self):
        """The turn-off branch must emit nat_vent_reconcile_exit and call _exit_nat_vent(),
        not hand-roll the pause/grace decision (Issue #417 blast-radius finding)."""
        ae = self._make_reconcile_engine()
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_IN_SLEEP_WINDOW_PATH, return_value=False):
            asyncio.run(
                ae.fan_owner.reconcile(
                    indoor=67.0,
                    outdoor=59.0,
                    thermostat_fan_running=True,
                    any_sensor_open=True,
                )
            )

        assert ae.fan_owner.active is True, (
            "_fan_active must be True before _exit_nat_vent() so its internal deactivate is not a no-op"
        )
        ae.natural_vent.exit_nat_vent.assert_called_once()
        event_names = [e[0] for e in emitted]
        assert "nat_vent_reconcile_exit" in event_names, f"Expected nat_vent_reconcile_exit event; got: {event_names}"

    def test_daytime_ineligible_hvac_archetype_adopts_silently(self):
        """Issue #984 mirror: the same daytime-ineligible indoor=67F reading used by
        test_indoor_between_sleep_floor_and_daytime_floor_is_ineligible_in_daytime and
        test_turn_off_branch_routes_through_exit_nat_vent_with_specific_event above must
        NOT route through _exit_nat_vent() for a FAN_MODE_HVAC archetype WHEN no sensor
        is open — HVAC-fan circulation has no separate physical-exterior-airflow
        requirement, so it silently adopts instead of being treated as an unwarranted
        nat-vent session.

        Issue #984 regression fix (caught by Toolsmith validation against
        issue_790_reconcile_startup_bypasses_lockout): any_sensor_open=False here,
        not True as originally written. A genuinely open monitored sensor must still
        route through the turn-off/_exit_nat_vent() path regardless of fan archetype
        (see test_hvac_archetype_with_open_sensor_still_turns_off below) — the
        FAN_MODE_HVAC silent-adopt exemption is scoped to "no sensor open, ordinary
        circulation" only, not to every ineligible case."""
        ae = self._make_reconcile_engine(fan_mode=FAN_MODE_HVAC)
        # Issue #1103: an UNOWNED fan the thermostat reports as "on" (not its own schedule blower) is
        # still adopted; the schedule-blower case is observe-only (next test).
        live = MagicMock()
        live.attributes = {"fan_modes": ["auto", "on"], "fan_mode": "on", "hvac_action": "fan"}
        ae.hass.states.get.return_value = live
        ae._emit_event_callback = MagicMock()

        with patch(_IN_SLEEP_WINDOW_PATH, return_value=False):
            asyncio.run(
                ae.fan_owner.reconcile(
                    indoor=67.0,
                    outdoor=59.0,
                    thermostat_fan_running=True,
                    any_sensor_open=False,
                )
            )

        ae.natural_vent.exit_nat_vent.assert_not_called()
        ae._emit_event_callback.assert_not_called()
        assert ae.fan_owner.active is True
        assert ae.natural_vent.active is False

    def test_hvac_thermostat_schedule_blower_is_observed_not_adopted(self):
        """Issue #1103: same daytime-ineligible reading and no open sensor, but the live thermostat
        reports its own schedule blower (hvac_action "fan", fan_mode attribute "auto") with no CA record.
        The occupant's Ecobee keeps running its fan-minimum-runtime blower and CA neither claims it
        (_fan_active False), stops it, nor starts a grace/nat-vent exit -- it only records
        fan_observed_started."""
        ae = self._make_reconcile_engine(fan_mode=FAN_MODE_HVAC)
        live = MagicMock()
        live.attributes = {"fan_modes": ["auto", "on"], "fan_mode": "auto", "hvac_action": "fan"}
        ae.hass.states.get.return_value = live
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_IN_SLEEP_WINDOW_PATH, return_value=False):
            asyncio.run(
                ae.fan_owner.reconcile(
                    indoor=67.0,
                    outdoor=59.0,
                    thermostat_fan_running=True,
                    any_sensor_open=False,
                )
            )

        ae.natural_vent.exit_nat_vent.assert_not_called()
        assert ae.fan_owner.active is False
        assert ae.natural_vent.active is False
        assert ae._grace_active is False
        assert [e[0] for e in emitted] == ["fan_observed_started"], emitted

    def test_hvac_archetype_with_open_sensor_still_turns_off(self):
        """Issue #984 regression fix: a FAN_MODE_HVAC fan running and NOT nat-vent
        eligible, but with a monitored sensor genuinely open, must still route through
        the turn-off/_exit_nat_vent() path — a real open door/window is not "ordinary
        circulation" regardless of fan archetype. CA's door/window-pause mechanism
        (and its reactivation lockout) must engage the same way it would for a
        WHOLE_HOUSE/BOTH fan. This is the exact shape of
        issue_790_reconcile_startup_bypasses_lockout, which caught the original #984
        fix's over-broad exemption."""
        ae = self._make_reconcile_engine(fan_mode=FAN_MODE_HVAC)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_IN_SLEEP_WINDOW_PATH, return_value=False):
            asyncio.run(
                ae.fan_owner.reconcile(
                    indoor=67.0,
                    outdoor=59.0,
                    thermostat_fan_running=True,
                    any_sensor_open=True,
                )
            )

        ae.natural_vent.exit_nat_vent.assert_called_once()
        event_names = [e[0] for e in emitted]
        assert "nat_vent_reconcile_exit" in event_names, f"Expected nat_vent_reconcile_exit event; got: {event_names}"


# ---------------------------------------------------------------------------
# Issue #936: cycler emission gating on a rate-limited fan command.
# ---------------------------------------------------------------------------
#
# Occupant-first framing: nat_vent_temperature_check()'s cycling-off/cycling-on
# branches previously always emitted nat_vent_fan_off/nat_vent_fan_on regardless of
# whether the paired _deactivate_fan()/_activate_fan() command actually reached the
# fan. When the Issue #641 anti-cycling rate limiter deferred that command (up to 5
# minutes), the Activity Report would claim the fan changed state when it physically
# didn't -- misleading the occupant about what's actually happening in their home. A
# duplicate deferral within the same window (RATE_LIMITED_DUP) is also routine noise
# that shouldn't spam a fresh event row every tick.


class TestNatVentCyclingEmissionGating:
    def test_cycling_off_rate_limited_dup_suppresses_event(self):
        """RATE_LIMITED_DUP -- a repeat deferral report within the same window --
        must not emit a fresh nat_vent_fan_off event at all."""
        ae = _make_sleep_engine(indoor_f=65.0, sleep_heat=65.0, hysteresis=1.0, fan_active=True)
        ae.fan_owner.deactivate = AsyncMock(return_value=FanCommandResult.RATE_LIMITED_DUP)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(65.0, outdoor=ae._last_outdoor_temp))

        ae.fan_owner.deactivate.assert_called_once()
        assert "nat_vent_fan_off" not in [e[0] for e in emitted], (
            f"RATE_LIMITED_DUP must not emit a duplicate nat_vent_fan_off event; got: {emitted}"
        )

    def test_cycling_off_rate_limited_new_emits_event_with_deferred_marker(self):
        """RATE_LIMITED_NEW -- the first deferral -- still emits nat_vent_fan_off (so the
        occupant sees SOMETHING happened) but its payload carries a fan_mode_change
        'deferred' marker instead of silently implying the fan actually turned off."""
        ae = _make_sleep_engine(indoor_f=65.0, sleep_heat=65.0, hysteresis=1.0, fan_active=True)
        ae.fan_owner.deactivate = AsyncMock(return_value=FanCommandResult.RATE_LIMITED_NEW)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(65.0, outdoor=ae._last_outdoor_temp))

        off_events = [e for e in emitted if e[0] == "nat_vent_fan_off"]
        assert len(off_events) == 1, f"Expected exactly one nat_vent_fan_off event; got: {emitted}"
        assert "deferred" in str(off_events[0][1].get("fan_mode_change", "")), (
            f"RATE_LIMITED_NEW must carry a 'deferred' fan_mode_change marker; got: {off_events[0][1]}"
        )

    def test_cycling_off_executed_emits_event_without_deferred_marker(self):
        """Control: a real EXECUTED command still emits the event, with no
        fan_mode_change override -- the guard doesn't suppress/mark the normal case."""
        ae = _make_sleep_engine(indoor_f=65.0, sleep_heat=65.0, hysteresis=1.0, fan_active=True)
        ae.fan_owner.deactivate = AsyncMock(return_value=FanCommandResult.EXECUTED)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(65.0, outdoor=ae._last_outdoor_temp))

        off_events = [e for e in emitted if e[0] == "nat_vent_fan_off"]
        assert len(off_events) == 1
        assert "fan_mode_change" not in off_events[0][1]

    def test_cycling_on_rate_limited_dup_suppresses_event(self):
        """Mirror on the fan-ON side: RATE_LIMITED_DUP suppresses nat_vent_fan_on."""
        ae = _make_sleep_engine(indoor_f=67.0, sleep_heat=65.0, hysteresis=1.0, fan_active=False, outdoor_f=60.0)
        ae.fan_owner.activate = AsyncMock(return_value=FanCommandResult.RATE_LIMITED_DUP)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(67.0, outdoor=ae._last_outdoor_temp))

        ae.fan_owner.activate.assert_called_once()
        assert "nat_vent_fan_on" not in [e[0] for e in emitted], (
            f"RATE_LIMITED_DUP must not emit a duplicate nat_vent_fan_on event; got: {emitted}"
        )

    def test_cycling_on_rate_limited_new_emits_event_with_deferred_marker(self):
        """Mirror on the fan-ON side: RATE_LIMITED_NEW emits nat_vent_fan_on with a
        deferred fan_mode_change marker."""
        ae = _make_sleep_engine(indoor_f=67.0, sleep_heat=65.0, hysteresis=1.0, fan_active=False, outdoor_f=60.0)
        ae.fan_owner.activate = AsyncMock(return_value=FanCommandResult.RATE_LIMITED_NEW)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(67.0, outdoor=ae._last_outdoor_temp))

        on_events = [e for e in emitted if e[0] == "nat_vent_fan_on"]
        assert len(on_events) == 1, f"Expected exactly one nat_vent_fan_on event; got: {emitted}"
        assert "deferred" in str(on_events[0][1].get("fan_mode_change", "")), (
            f"RATE_LIMITED_NEW must carry a 'deferred' fan_mode_change marker; got: {on_events[0][1]}"
        )

    def test_cycling_on_executed_emits_event_without_deferred_marker(self):
        """Control: a real EXECUTED command still emits the event normally."""
        ae = _make_sleep_engine(indoor_f=67.0, sleep_heat=65.0, hysteresis=1.0, fan_active=False, outdoor_f=60.0)
        ae.fan_owner.activate = AsyncMock(return_value=FanCommandResult.EXECUTED)
        emitted: list[tuple] = []
        ae._emit_event_callback = lambda name, payload: emitted.append((name, payload))

        with patch(_DT_NOW_THERMO_PATH, return_value=_SLEEP_NOW_THERMO):
            asyncio.run(ae.natural_vent.nat_vent_temperature_check(67.0, outdoor=ae._last_outdoor_temp))

        on_events = [e for e in emitted if e[0] == "nat_vent_fan_on"]
        assert len(on_events) == 1
        assert "fan_mode_change" not in on_events[0][1]
