"""The Comfort Score's minutes outside the comfort range, and what counts as no failure, in the running zone.

Occupant view: a room is not "uncomfortable" when it is only doing what was asked of it: the sleep or away temperatures,
the thermostat's own swing, natural ventilation's cycle, the bedroom loop, or the climb after waking up. What remains
counts against the Comfort Score, and may raise an incident or the stall alert.

This part owns the one judgment that the score, the incident scan and the stall alert share. It never commands anything.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .automation import ComfortBand
from .comfort_periods import comfort_setting
from .const import (
    CONF_NAT_VENT_HYSTERESIS_F,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    NAT_VENT_HYSTERESIS_F,
    WAKE_STEP_GRACE_S,
)
from .remote_offset import RemoteLoopComfortView, loop_tolerates_deviation
from .swing import within_band_step_recovery, within_thermostat_hysteresis
from .temperature import read_state_temp_f
from .time_utils import seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .learning import DailyRecord


class ComfortScoreHost(ZoneHost):
    """What only this part asks of its zone."""

    @property
    def today_record(self) -> DailyRecord | None:
        return self._c._today_record

    def add_indoor_sample(self, when: str, indoor: float) -> None:
        """One more room reading of today (the chart, and the day's average)."""
        self._c._indoor_temp_history.append((when, indoor))

    def target_band_now(self) -> tuple[float | None, float | None]:
        """The range the chart draws now; (None, None) before the first one is worked out."""
        return self._c._target_band_lower_upper_now()

    def bank_bands(self, now: datetime) -> tuple[tuple[float, float], ...] | None:
        """The two ranges that count while the zone pre-heats or pre-cools for a high-cost period, else None."""
        return self._c._comfort_score_bank_bands(now)

    def learned_swings(self) -> tuple[float | None, float | None]:
        """The thermostat's learned swing for heating and cooling, in F."""
        return self._c.swing.learned()


class ComfortScoreLive(ZonePart):
    """One zone's comfort judgment and the minutes that count. Event loop only. The minutes are kept in the day's
    record."""

    host: ComfortScoreHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = ComfortScoreHost(coordinator)
        self._last_check: datetime | None = None

    def new_day(self) -> None:
        """The day's record was closed: the next look starts a new count."""
        self._last_check = None

    # ---- the minutes ----

    def track(self, indoor: float | None) -> None:
        """Record the indoor sample and the Comfort Score minutes for this cycle (indoor only, no weather; #1337)."""
        now_str = dt_util.now().isoformat()
        if indoor is not None:
            self.host.add_indoor_sample(now_str, indoor)

            # Track comfort violations (elapsed minutes since last check, capped at 30).
            # Issue #1107: judged against the target range in effect (sleep/away
            # setbacks included), not the static awake comfort range.
            record = self.host.today_record
            if record:
                now = dt_util.now()
                # Issue #1407 (C22): in a bank, outside BOTH the hold and the schedule band; else the band in effect.
                bands = self.host.bank_bands(now) or (self._band_now(),)
                if self._last_check is not None:
                    elapsed_minutes = min(seconds_since(self._last_check, now=now) / 60, 30.0)
                else:
                    elapsed_minutes = 30.0
                self._last_check = now
                if all(
                    (indoor < low or indoor > high) and not self.tolerates(indoor, low, high) for low, high in bands
                ):
                    record.comfort_violations_minutes += elapsed_minutes

    def _band_now(self) -> tuple[float, float]:
        """The (low, high) range the Comfort Score judges indoor against right now (Issue #1107).

        Occupant outcome: a planned sleep/away setback the person configured is not counted
        as discomfort. Uses this cycle's resolved target band (``_target_band_lower_upper_now()``
        -- the same band the chart draws, Issue #514), so a minute only counts as a
        violation when indoor is outside the range Climate Advisor is actually holding.
        Falls back to the static ``comfort_heat``/``comfort_cool`` while no band has been
        resolved (``(None, None)``: before the first cycle's band, or a weather source with
        no hourly forecast) -- i.e. exactly the pre-#1107 behaviour, never a guess.
        """
        lower, upper = self.host.target_band_now()
        if lower is None or upper is None:
            return (
                float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT)),
                float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
            )
        return float(lower), float(upper)

    # ---- what is no failure ----

    def tolerates(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if this out-of-band reading is expected behaviour, not a comfort failure.

        THE one gate for the incident scan, the ``comfort_violations_minutes`` accumulation and the stall alert:
        nat-vent cycling tolerance (Issue #411) OR the thermostat's own swing (Issue #1258) OR the remote-sensor
        loop's cycle/correction OR the wake-step recovery (Issue #1678) OR an edge the zone does not serve (#1544).
        """
        # Issue #1544: past an edge this zone does not serve (above the ceiling with no cooling, below the floor with
        # no heating: missing equipment, an outdoor lockout or the season). That edge is advisory: the breach is outside
        # what the equipment (or the lockout) allows, never a Climate Advisor failure -- no incident, no Comfort Score
        # minutes, no stall alert.
        # Judged on the DEFENDED view: a side the safety release is running now is judged like any other.
        service = self.host.zone_service()
        if (indoor > comfort_cool and not service.defends("cool")) or (
            indoor < comfort_heat and not service.defends("heat")
        ):
            return True
        return self.nat_vent_tolerates(indoor, comfort_heat, comfort_cool) or self.control_tolerates(
            indoor, comfort_heat, comfort_cool
        )

    def nat_vent_tolerates(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if this comfort-band deviation is expected nat-vent cycling tolerance, not a violation.

        WHF nat-vent cycling (see automation.py's nat_vent_temperature_check()) is designed to
        let indoor oscillate slightly past the comfort_heat/comfort_cool band edges — the fan
        cycles on/off around a midpoint using the same CONF_NAT_VENT_HYSTERESIS_F hysteresis band.
        A momentary deviation within that hysteresis tolerance, while a nat-vent session is
        actively running, is the system successfully exercising control (CLAUDE.md
        "Goal-Oriented Comfort Model", Issue #74) — not a comfort failure. Only used to gate
        false-positive detection (incident emission, violation-minute accumulation); it does not
        change the underlying >0.5°F trigger threshold or any other decision logic.
        """
        if not (self.host.engine and self.host.engine._natural_vent_active):
            return False
        hysteresis = float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
        return (comfort_heat - hysteresis) <= indoor <= (comfort_cool + hysteresis)

    def control_tolerates(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """The control tolerances of the comfort gate (everything but nat-vent): the thermostat's own swing
        (Issue #1258), the remote-sensor loop's cycle and correction, and the wake-step recovery (Issue #1678)."""
        return (
            self._swing_tolerates(indoor, comfort_heat, comfort_cool)
            or self._loop_tolerates(indoor, comfort_heat, comfort_cool)
            or self._recovers_from_wake_step(indoor, comfort_heat, comfort_cool)
        )

    def _swing_tolerates(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if indoor is out of band only by the thermostat's own learned swing (Issue #1258).

        Occupant outcome: the thermostat is deliberately letting the room drift about its swing past the setpoint
        before it starts the equipment - a configured state, not a comfort failure - so it must not raise an
        incident or count violation minutes. Only while the thermostat mode matches the direction (owner rule).
        The rule itself lives in ``swing.within_thermostat_hysteresis``.
        """
        swing_heat, swing_cool = self.host.learned_swings()
        return within_thermostat_hysteresis(
            indoor, comfort_heat, comfort_cool, swing_heat, swing_cool, self.host.thermostat_mode()
        )

    def remote_loop_view(self) -> RemoteLoopComfortView | None:
        """The engine's view of the remote-sensor outer loop for the comfort detectors (Issue #1678), or None."""
        getter = getattr(getattr(self.host, "engine", None), "remote_loop_comfort_view", None)
        if not callable(getter):
            return None
        try:
            view = getter()
        except Exception:  # noqa: BLE001 - a comfort-gate read must never break the update cycle
            return None
        return view if isinstance(view, RemoteLoopComfortView) else None

    def _loop_tolerates(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if the remote-sensor outer loop is cycling or correcting this reading (Issue #1678).

        Occupant outcome: the bedroom loop lets the room drift one measured swing past the sleep edge before it
        raises the thermostat (its trigger reading is up to one sensor step further out), and the room then needs the
        minutes the equipment runs. That is the loop holding the band, not failing to. ``remote_offset.
        loop_tolerates_deviation`` is the rule (at the cap, gated, stale, Off, or a furnace that never starts: False).
        """
        return loop_tolerates_deviation(
            indoor, comfort_heat, comfort_cool, self.host.thermostat_mode(), self.remote_loop_view()
        )

    def _recovers_from_wake_step(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True while the room is only recovering from the band's step at wake time (Issue #1678).

        Occupant outcome: at wake the band steps from the sleep floor to the awake floor while the house is still at
        the sleep floor; the thermostat, set to the new edge, closes that planned gap in minutes. For at most
        ``WAKE_STEP_GRACE_S`` (rule: ``swing.within_band_step_recovery``; it does not need the equipment running at
        the wake instant itself). The cool side mirrors.
        """
        getter = getattr(getattr(self.host, "engine", None), "wake_band_step", None)
        if not callable(getter):
            return False
        try:
            step = getter()
        except Exception:  # noqa: BLE001 - a comfort-gate read must never break the update cycle
            return False
        if not (isinstance(step, tuple) and len(step) == 3 and isinstance(step[0], ComfortBand)):
            return False
        before, _after, since = step
        swing_heat, swing_cool = self.host.learned_swings()
        return within_band_step_recovery(
            indoor,
            comfort_heat,
            comfort_cool,
            prev_floor_f=before.floor,
            prev_ceiling_f=before.ceiling,
            seconds_since_step=since,
            max_s=WAKE_STEP_GRACE_S,
            thermostat_mode=self.host.thermostat_mode(),
            setpoint_f=self._thermostat_setpoint_f(),
            swing_heat_f=swing_heat,
            swing_cool_f=swing_cool,
        )

    def _thermostat_setpoint_f(self) -> float | None:
        """The thermostat's single live setpoint (internal degF), or None when unreadable."""
        ae = getattr(self.host, "engine", None)
        if ae is None:
            return None
        state = self.host.hass.states.get(ae.climate_entity)
        if state is None:
            return None
        value = read_state_temp_f(state, "temperature", self.host.config.get("temp_unit", "fahrenheit"))
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
