"""Off target for hours while nothing heats or cools, in the running zone (Issue #1048 change 9).

Occupant view: a house left cold (or hot) by a thermostat that never starts the equipment raises an alert and a line on
Status, instead of going unnoticed for days. ``comfort_stall_decision`` decides; this part owns the clock, the Activity
events, the alert and the Status entry. It never commands the equipment.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from . import i18n
from .comfort_family_decision import _native_family
from .comfort_stall_decision import StallReason, decide_comfort_stall, stall_margins
from .const import (
    COMFORT_STALL_MARGIN_F,
    COMFORT_STALL_REMINDER_SECONDS,
    COMFORT_STALL_SUSTAIN_SECONDS,
    HVAC_CMD_REFUSED_ALERT_S,
    is_unavailable_state,
)
from .hvac_action import hvac_action_word, hvac_mode_word
from .temperature import reminder_due
from .time_utils import seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class ComfortStallHost(ZoneHost):
    """What only this part asks of its zone."""

    def note_equipment_activity(self, action: str | None, *, now: datetime) -> None:
        """What the equipment does now, for everything that asks when it last ran."""
        self._c.day_record.note_equipment_activity(action, now=now)

    def equipment_last_active(self) -> dict[str, datetime]:
        """When heating ("heat") and cooling ("cool") last ran."""
        return dict(self._c.day_record.equipment_last_active or {})

    def nat_vent_tolerates(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """Whether the reading is within what natural ventilation is allowed to drift."""
        return self._c.comfort_score.nat_vent_tolerates(indoor, comfort_heat, comfort_cool)

    def control_tolerates(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """Whether the thermostat's swing, the remote-sensor loop or the wake-up step explains the reading."""
        return self._c.comfort_score.control_tolerates(indoor, comfort_heat, comfort_cool)

    def mode_not_obeyed(self) -> bool:
        """The thermostat does not follow the mode Climate Advisor asked for."""
        return any(i["issue"] == "mode_not_obeyed" for i in self._c.status.hvac_control_issues())


class ComfortStallLive(ZonePart):
    """One zone's comfort stall episode. Event loop only. Not saved: a restart restarts the 3 h clock, matching
    ``confirmed_transition``."""

    host: ComfortStallHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = ComfortStallHost(coordinator)
        self._direction: str | None = None
        self._since: datetime | None = None
        self._announced_direction: str | None = None
        self._announced_at: datetime | None = None
        self._last_push: datetime | None = None
        self._status: dict[str, Any] | None = None

    @property
    def status(self) -> dict[str, Any] | None:
        """The open ``hvac_control_issues`` entry, else None."""
        return self._status

    def check(
        self, indoor: float | None, comfort_heat: float | None, comfort_cool: float | None, now: datetime
    ) -> None:
        """Track and announce "off-target for hours with no equipment running" (Issue #1048 change 9).

        Occupant outcome: a house left cold (or hot) by a thermostat that never starts the
        equipment now raises a push alert (not email) after 3 h, repeating every 12 h, instead
        of going unnoticed for days. Decision lives in ``decide_comfort_stall`` (pure); this
        shell owns the clock state, the Activity Log events, the push and the Status entry
        (``hvac_control_issues``). Suppressed -- but the clock keeps running -- while a
        mode-not-obeyed episode is open, because that entry already explains the idle equipment.
        """
        ae: AutomationEngine | None = self.host.engine  # None on a partially built coordinator (tests)
        if ae is None:
            return
        state = self.host.hass.states.get(ae.climate_entity)
        state_str = getattr(state, "state", None)
        raw_attrs = getattr(state, "attributes", None)
        attrs: dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
        action = attrs.get("hvac_action")
        action = action if isinstance(action, str) and action else None
        modes = attrs.get("hvac_modes")
        if self.host.sources.router is not None:
            # Issue #1546: what either source runs, and what either can do (a heat-only boiler plus a split can cool)
            action = ae.zone_hvac_action() or action
            modes = list(ae._source_capabilities().modes) or modes
            if state is None or is_unavailable_state(state_str):
                _avail = next((st for st in self.host.sources.states() if not is_unavailable_state(st.state)), None)
                state, state_str = (_avail, _avail.state) if _avail is not None else (state, state_str)
        self.host.note_equipment_activity(action, now=now)

        # The same tolerances as ComfortScoreLive.tolerates (nat-vent OR the control tolerances: swing, the remote
        # loop, the wake step), kept apart only so the exclusion names the right reason in the log (#1258, #1678).
        # (the three ``is not None`` checks are spelled out, not held in a flag, so the types narrow)
        nat_vent_tolerated = (
            indoor is not None
            and comfort_heat is not None
            and comfort_cool is not None
            and self.host.nat_vent_tolerates(indoor, comfort_heat, comfort_cool)
        )
        swing_tolerated = (
            indoor is not None
            and comfort_heat is not None
            and comfort_cool is not None
            and not nat_vent_tolerated
            and self.host.control_tolerates(indoor, comfort_heat, comfort_cool)
        )
        # Only a direction CA itself would act on counts: against the day's grain the margin
        # includes the day-type comfort-family deadband (see stall_margins).
        _day_type = getattr(self.host.classification, "day_type", None) if self.host.classification else None
        _heat_margin, _cool_margin = stall_margins(
            _native_family(_day_type),
            ae.heat_or_cool.comfort_deadband_for_day_type(_day_type),
            COMFORT_STALL_MARGIN_F,
        )
        # Issue #2170: a thermostat that has refused every command for half an hour will not fix this by itself.
        refused_s = ae.refused_for_s(now)
        refused = refused_s is not None and refused_s >= HVAC_CMD_REFUSED_ALERT_S
        decision = decide_comfort_stall(
            indoor=indoor,
            comfort_heat=comfort_heat,
            comfort_cool=comfort_cool,
            now=now,
            heat_margin_f=_heat_margin,
            cool_margin_f=_cool_margin,
            sustain_seconds=0 if refused else COMFORT_STALL_SUSTAIN_SECONDS,
            previous_direction=self._direction,
            previous_since=self._since,
            last_active=dict(self.host.equipment_last_active()),
            thermostat_available=state is not None and not is_unavailable_state(state_str),
            has_hvac_action=action is not None,
            hvac_modes=modes if isinstance(modes, (list, tuple)) else None,
            manual_control=bool(ae._manual_change_protected()),
            sensor_open=self.host.any_sensor_open() or bool(getattr(ae, "_paused_by_door", False)),
            startup_coalescing=bool(self.host.settling),
            nat_vent_tolerated=nat_vent_tolerated,
            thermostat_swing_tolerated=swing_tolerated,
            # Issue #1544: a direction the zone does not defend now (no equipment, a lockout or the season, not
            # released by the safety rule) is outside what the zone can do: no "house is cold, nothing running" alert.
            defended=self.host.zone_service().defends,
        )
        self._direction = decision.direction
        self._since = decision.since

        if decision.reason is StallReason.EXCLUDED:
            # Quiet: hide the Status entry; keep any announcement so recovery is still reported.
            self._status = None
            _LOGGER.debug("Comfort stall check skipped: excluded_by=%s", decision.excluded_by)
            return

        announced = self._announced_direction
        if announced is not None:
            # An announced episode closes ONLY on a real recovery: back in the band (or the
            # house crossed to the opposite side), or heating/cooling equipment actually ran in
            # the announced direction after the alert. A PENDING tick that merely follows an
            # exclusion (thermostat unavailable, window opened...) is NOT a recovery -- the
            # 3 h pending clock restarts but the episode, its reminder cadence and its
            # "already announced" state carry on (no false recovery row, no second alert).
            recovered_by: str | None = None
            if decision.reason is StallReason.IN_BAND or (
                decision.direction is not None and decision.direction != announced
            ):
                recovered_by = "in_band"
            else:
                _ran = self.host.equipment_last_active().get(announced)
                if (
                    _ran is not None
                    and self._announced_at is not None
                    and seconds_since(self._announced_at, now=_ran) > 0  # as instants (Issue #1244)
                ):
                    recovered_by = "equipment_ran"
            if recovered_by is not None:
                minutes = round(seconds_since(self._announced_at, now=now) / 60) if self._announced_at else None
                _LOGGER.info(
                    "Comfort stall recovered: direction=%s reason=%s minutes=%s", announced, recovered_by, minutes
                )
                self.host.emit_event(
                    "hvac_output_stall_recovered",
                    {"direction": announced, "reason": recovered_by, "minutes_down": minutes},
                )
                self._announced_direction = None
                self._announced_at = None
                self._last_push = None
                announced = None
                # hvac_control_issues was computed earlier in this cycle: refresh once (on the
                # transition only, so no loop) so Status drops the entry now, not 30 min later.
                self.host.hass.async_create_task(self.host.request_refresh())
        if decision.reason is not StallReason.STALLED:
            self._status = None
            return

        # Confirmed stall.
        direction = decision.direction or "heat"
        if indoor is None or comfort_heat is None or comfort_cool is None:
            return  # unreachable: the decision excludes missing inputs
        unit = self.host.config.get("temp_unit", "fahrenheit")
        edge = comfort_heat if direction == "heat" else comfort_cool
        elapsed_s = seconds_since(decision.effective_since or now, now=now)
        hours = max(1, round(elapsed_s / 3600))
        gap = i18n.TempDelta(abs(indoor - edge), unit, 1)
        mode_txt = state_str if isinstance(state_str, str) else "unknown"
        diag = i18n.Msg("notify.stall_diag", mode=hvac_mode_word(mode_txt), action=hvac_action_word(action))
        self._status = None
        if self.host.mode_not_obeyed():
            _LOGGER.info(
                "Comfort stall alert held: direction=%s hours=%d -- a mode-not-obeyed episode is open", direction, hours
            )
            return
        long_idle = elapsed_s >= COMFORT_STALL_SUSTAIN_SECONDS
        if long_idle:
            _stall_msg = i18n.Msg("notify.control_output_stall", gap=gap, direction=direction, hours=hours, diag=diag)
            self._status = {
                "issue": "output_stall",
                "detail": i18n.render_en(_stall_msg),
                "detail_msg": _stall_msg.to_wire(),
            }
        # (earlier, Status already says that the thermostat commands are failing)
        if refused_s is not None and refused:
            message = i18n.Msg(
                "notify.stall_refused_message",
                gap=gap,
                direction=direction,
                edge=i18n.Temp(edge, unit),
                minutes=round(refused_s / 60),
            )
        else:
            message = i18n.Msg(
                "notify.stall_message", gap=gap, direction=direction, edge=i18n.Temp(edge, unit), hours=hours, diag=diag
            )
        if announced != direction:
            _LOGGER.warning(
                "Comfort stall detected: direction=%s indoor=%.1fF edge=%.1fF hours=%d thermostat_mode=%s action=%s",
                direction,
                indoor,
                edge,
                hours,
                mode_txt,
                action,
            )
            self.host.emit_event(
                "hvac_output_stall",
                {
                    "direction": direction,
                    "indoor_f": indoor,
                    "edge_f": edge,
                    "hours": hours if long_idle else None,
                    "thermostat_mode": mode_txt,
                    "thermostat_action": action,
                },
            )
            self._announced_direction = direction
            self._announced_at = now
            self._last_push = now
            self.host.notify(i18n.Msg("notify.title.stall_off_target"), message, "hvac_output_stall", email=False)
            # Same lag as the recovery path: refresh once on the open transition only.
            self.host.hass.async_create_task(self.host.request_refresh())
        elif reminder_due(self._last_push, now, COMFORT_STALL_REMINDER_SECONDS):
            _LOGGER.info("Comfort stall reminder: direction=%s hours=%d", direction, hours)
            self._last_push = now
            self.host.notify(i18n.Msg("notify.title.stall_still_off_target"), message, "hvac_output_stall", email=False)
