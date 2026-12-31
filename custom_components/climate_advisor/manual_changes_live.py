"""A change at the thermostat: is it a person's, or Climate Advisor's own?

Occupant view: change the mode, the temperature or the fan at the thermostat and Climate Advisor notices, waits a
moment to see whether you mean it, and leaves your choice alone for the grace period. It never takes the echo of its own
command for yours, also when the thermostat reports it minutes late, and a change you make while a command is on its way
is judged again once that command has landed.

The listener stays in the coordinator (``_async_thermostat_changed``): it asks this part about the mode, the
setpoint and the fan mode in turn, because one event counts as one change. What an override does is decided in the
engine; nothing is commanded from here.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from homeassistant.util import dt as dt_util

from .const import (
    CONF_FAN_MODE,
    DROPPED_CHANGE_RECHECK_MAX_ATTEMPTS,
    DROPPED_CHANGE_RECHECK_S,
    FAN_MODE_DISABLED,
    is_availability_recovery,
    is_unavailable_state,
)
from .fan_mode_resolver import (
    fan_control_enabled,
    is_thermostat_fan_physically_active,
    thermostat_blower_is_ca_fan,
)
from .override_confirm_split import ca_expected_mode
from .temperature import read_attribute_temp_f
from .time_utils import seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from homeassistant.core import Event

    from .classifier import DayClassification
    from .coordinator import ClimateAdvisorCoordinator
    from .learning import DailyRecord

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ThermostatChange:
    """One change at the thermostat, and what is known about it before it is judged."""

    event: Any
    old_state: Any
    new_state: Any
    last_cmd_mode: str | None
    last_cmd_time: datetime | None
    is_expected_confirmation: bool  # it reports what Climate Advisor itself commanded
    is_availability_recovery: bool  # the thermostat only came back from unavailable


@dataclass(frozen=True)
class _RecheckState:
    """The part of a thermostat State the change handler reads (Issue #1603 dropped-change re-check)."""

    state: str
    attributes: Mapping[str, Any]


@dataclass(frozen=True)
class _RecheckEvent:
    """A synthetic thermostat-change event for the dropped-change re-check (Issue #1603)."""

    data: dict[str, Any]
    context: Any = None
    recheck_attempt: int = 0


def _state_value(state: Any, key: str) -> Any:
    """``state.state`` for ``"state"``, else that attribute (dropped-change re-check keys, Issue #1603)."""
    return state.state if key == "state" else state.attributes.get(key)


class ManualChangesHost(ZoneHost):
    """What only this part asks of its zone."""

    @property
    def automation_enabled(self) -> bool:
        """Automation is switched on (off: Climate Advisor only watches)."""
        return getattr(self._c, "_automation_enabled", True) is not False

    def add_override_row(self) -> None:
        """The chart's history gets a row at this change."""
        self._c.chart.add_override_row()

    def cancel_door_window_delays(self) -> None:
        """Doors and windows that wait for their delay no longer act: a person took over."""
        self._c.openings.cancel_delays()

    def reassert_setpoint_after_fan_off(self) -> Coroutine[Any, Any, None]:
        """Send today's plan again once the thermostat has settled after its fan was switched off."""
        return self._c._async_reassert_setpoint_after_fan_off()


class ManualChangesLive(ZonePart):
    """One zone's judge of changes at the thermostat. Event loop only."""

    host: ManualChangesHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = ManualChangesHost(coordinator)
        self._dropped_change: dict[str, Any] | None = None  # Issue #1603: what the re-check will judge again
        self._recheck_cancel: Callable[[], None] | None = None  # Issue #1603: the timer of that re-check

    def stop(self) -> None:
        if self._recheck_cancel is not None:  # Issue #1603
            self._recheck_cancel()
            self._recheck_cancel = None

    # ---- telling Climate Advisor's own command from a person's change ----

    def recognise_own_command(self, event: Event, old_state: Any, new_state: Any) -> ThermostatChange:
        """Whether the thermostat only confirms Climate Advisor's own command, or only came back from unavailable."""
        # Expected-state confirmation suppression: if thermostat is confirming an automation
        # command (same mode, within 2 minutes), this is not a user override.
        # Covers cloud-thermostat lag where _hvac_command_pending is already cleared by the time
        # the state-change event arrives (e.g. 3–30s for Ecobee/Nest cloud round-trips).
        _last_cmd_mode = self.host.engine._last_commanded_hvac_mode
        _last_cmd_time = self.host.engine._last_commanded_hvac_time
        # Single-setpoint only (Issue #301): the dual-setpoint heat_cool path is removed.
        # CA always sends one call with hvac_mode + single temperature; no _pending_setpoint_low/high.
        _is_expected_confirmation = (
            _last_cmd_mode is not None
            and _last_cmd_time is not None
            and new_state.state == _last_cmd_mode
            and seconds_since(_last_cmd_time, now=dt_util.now()) < 120  # Issue #1244: real time across DST
        )
        # Issue #1246: CA can send two mode writes inside the echo window (door-close restore, then a family flip);
        # a slow cloud thermostat reports the FIRST after the second was sent. Membership in the recent own-write
        # list, not equality with the last one. Only an actual mode change is an echo (and is consumed).
        _is_own_mode_echo = (
            old_state.state != new_state.state
            and self.host.engine.recognise_own_mode_echo(new_state.state) is True  # `is True`: stub-safe
        )
        _is_expected_confirmation = _is_expected_confirmation or _is_own_mode_echo
        # Issue #1049: the thermostat waking from unavailable/unknown (often reporting Off or
        # stale attributes) is a reconnect, never an occupant action. Computed once; gates all
        # four override-detection sites below. No early return — other bookkeeping must run.
        _is_availability_recovery = is_availability_recovery(old_state)
        return ThermostatChange(
            event=event,
            old_state=old_state,
            new_state=new_state,
            last_cmd_mode=_last_cmd_mode,
            last_cmd_time=_last_cmd_time,
            is_expected_confirmation=_is_expected_confirmation,
            is_availability_recovery=_is_availability_recovery,
        )

    def is_recent_hvac_command(self, threshold_seconds: float = 3.0) -> bool:
        """Check if an HVAC command was issued very recently (race guard)."""
        cmd_time = self.host.engine._hvac_command_time
        if cmd_time is None:
            return False
        return seconds_since(cmd_time, now=dt_util.now()) < threshold_seconds

    def is_recent_temp_command(self, threshold_seconds: float = 30.0) -> bool:
        """Check if a temperature setpoint command was issued recently (race guard)."""
        cmd_time = self.host.engine._temp_command_time
        if cmd_time is None:
            return False
        return seconds_since(cmd_time, now=dt_util.now()) < threshold_seconds

    def _command_in_flight(self) -> bool:
        """A CA thermostat/fan command is in flight: pending flags, or a mode/setpoint command under 3 s ago."""
        ae = self.host.engine
        return bool(
            ae._hvac_command_pending
            or ae.fan_owner.command_pending
            or ae._temp_command_pending
            or self.is_recent_hvac_command()
        )

    # ---- the mode ----

    async def async_judge_mode_change(self, change: ThermostatChange) -> bool:
        """Whether an occupant chose another mode. If so the change is registered as an override."""
        old_state, new_state = change.old_state, change.new_state
        mode_override = False  # set by any of the mode-change override registrations below
        supersede_candidate, normal_mode_candidate = self._mode_override_candidates(change)

        # Detect manual HVAC override during a door/window pause.
        # Note: we intentionally do NOT require old_state == "off" here.
        # The async _set_hvac_mode("off") service call may not have
        # propagated to HA's state machine yet when the user quickly
        # turns HVAC back on, so old_state could still be the pre-pause
        # mode (e.g. "cool"). The paused_by_door flag is authoritative.
        # We DO require old_state != new_state to skip attribute-only events
        # (e.g. hvac_action idle→cooling) where the HVAC mode didn't change.
        if (
            self.host.engine.is_paused_by_door
            and old_state.state != new_state.state
            and new_state.state not in ("off", "unavailable", "unknown")
            and not change.is_availability_recovery
        ):
            _any_command_pending = (
                self.host.engine._hvac_command_pending
                or self.host.engine.fan_owner.command_pending
                or self.host.engine._temp_command_pending
            )
            if change.is_expected_confirmation:
                _LOGGER.debug(
                    "Skipping pause-override: thermostat confirmed automation command (mode=%s, commanded %.1fs ago)",
                    change.last_cmd_mode,
                    # Every _record_commanded_mode caller stamps _last_commanded_hvac_time in the same synchronous
                    # step, and neither field is persisted, so the time is set whenever a command was recorded.
                    seconds_since(cast(datetime, change.last_cmd_time), now=dt_util.now()),
                )
            elif not _any_command_pending and not self.is_recent_hvac_command(threshold_seconds=3.0):
                _LOGGER.info(
                    "Manual HVAC override detected during door/window pause: %s -> %s",
                    old_state.state,
                    new_state.state,
                )
                await self.host.decide(
                    self.host.engine.handle_manual_override_during_pause,
                    old_mode=old_state.state,
                    new_mode=new_state.state,
                    classification_mode=(self.host.classification.hvac_mode if self.host.classification else None),
                )
                mode_override = True
                self.host.cancel_door_window_delays()
            else:
                _LOGGER.debug(
                    "Skipping pause-override detection: HVAC mode change was automation-initiated "
                    "(hvac_pending=%s, fan_pending=%s, temp_pending=%s, recent_command=%s)",
                    self.host.engine._hvac_command_pending,
                    self.host.engine.fan_owner.command_pending,
                    self.host.engine._temp_command_pending,
                    self.is_recent_hvac_command(threshold_seconds=3.0),
                )
                self._note_dropped_change(change.event, old_state, new_state, ("state",))  # Issue #1613: re-check
        elif supersede_candidate and not self._command_in_flight():
            # Fix D (Issue #282): mode change to a DIFFERENT mode while grace is active.
            # The existing elif below guards with `not _manual_override_active`, so this
            # branch fires first and handles the re-override case.
            self._supersede_override(old_state.state, new_state.state)
            mode_override = True
        elif supersede_candidate:
            # Issue #1603: the same change, but a CA command is in flight (pending flags or the 3 s window). Dropping
            # it left "manual override: off" over a house the occupant had switched to cool/heat until grace expiry,
            # which then acted on the abandoned Off. Re-check it once the guard clears.
            self._note_dropped_change(change.event, old_state, new_state, ("state",))
        elif normal_mode_candidate and self._command_in_flight():
            # Issue #1612: the plain mode override below, but a CA command is in flight: re-check once it clears
            # (dropped, CA's next write of its plan undid the occupant's mode with no override or grace).
            self._note_dropped_change(change.event, old_state, new_state, ("state",))
        elif normal_mode_candidate:
            # Mode changed outside of door/window pause to something
            # different from what CA is actively controlling — manual override
            _LOGGER.info(
                "Manual HVAC override detected: %s -> %s (classification wants %s)",
                old_state.state,
                new_state.state,
                cast("DayClassification", self.host.classification).hvac_mode,  # normal_mode_candidate needs one
            )
            self.host.add_override_row()
            self.host.decide_sync(
                self.host.engine.handle_manual_override,
                old_mode=old_state.state,
                new_mode=new_state.state,
                classification_mode=(self.host.classification.hvac_mode if self.host.classification else None),
            )
            mode_override = True
        return mode_override

    def _mode_override_candidates(self, change: ThermostatChange) -> tuple[bool, bool]:
        """A mode change that could replace the active override, and one that could start a new one."""
        old_state, new_state = change.old_state, change.new_state
        # Fix D (Issue #282) candidate: a real mode change, to a DIFFERENT mode than the active override's, that is not
        # CA's own command confirming/echoing. Whether a CA command is in flight decides now vs re-check (#1603).
        supersede_candidate = (
            old_state.state != new_state.state
            and not is_unavailable_state(new_state.state)
            and not change.is_availability_recovery
            and self.host.engine._manual_override_active
            and new_state.state != self.host.engine._manual_override_mode
            and not change.is_expected_confirmation
        )

        # The plain mode-override candidate (no override active); the in-flight guard is applied at the branch.
        normal_mode_candidate = bool(
            old_state.state != new_state.state
            and not is_unavailable_state(new_state.state)
            and not change.is_availability_recovery
            and not self.host.engine._manual_override_active
            and not change.is_expected_confirmation
            # Issue #2155: a heat-only thermostat holding the setpoint Climate Advisor sent, reported as ``auto``
            # (#1756), is the heat it asked for. The mode twin of ``holds_own_setpoint`` (#1397): no time window.
            and self.host.engine.live_mode_aligned_via_setpoint(state=new_state) is not True
            and self.host.classification
            # Issue #618 investigation note: an earlier version of this fix flipped this
            # comparison to check classification.hvac_mode first. Reverted — the full test
            # suite caught test_heat_cool_override.py::test_heat_cool_to_cool_fires_override_
            # when_ca_commanded_heat_cool failing, which documents that comparing against
            # _last_commanded_hvac_mode (not classification.hvac_mode) was itself a deliberate
            # prior fix ("Bug C"): when CA is running heat_cool banding, its actual commanded
            # mode ("heat_cool") legitimately differs from classification's simplified
            # heat/cool/off recommendation, and a user switching away from heat_cool must still
            # be detected as a real override even though the new mode happens to match
            # classification. Flipping priority here silently reintroduced Bug C. The
            # 2026-08-10 incident's 14:20 "Manual override detected" was, on reflection,
            # correct: CA's last real command was genuinely "off" (from the WHF-suppression
            # bug fixed elsewhere in this issue), so a change away from that CA-issued state IS
            # a real, undirected deviation — PATH B's existing self-resolution (10-minute
            # confirm window, no grace started, "transient" notification) is the correct,
            # already-working handling for "turned out to match what CA wants anyway." See the
            # PR discussion for this issue for the full analysis.
            and new_state.state
            != ca_expected_mode(
                self.host.engine._last_commanded_hvac_mode,
                self.host.classification.hvac_mode if self.host.classification else None,
            )
        )
        return supersede_candidate, normal_mode_candidate

    def _supersede_override(
        self,
        old_mode: str,
        new_mode: str,
        *,
        source: str = "normal",
        old_setpoint_f: float | None = None,
        new_setpoint_f: float | None = None,
    ) -> None:
        """Fix D (#282): the occupant changed the thermostat during an override -- supersede it, re-detect.

        A different mode (#201/#1216), or a new setpoint in the override's own mode (``source="setpoint"``, Issue
        #1712): either way it is the occupant's newest action and gets its own confirmation and its own hold.
        """
        ae = self.host.engine
        if source == "setpoint":
            _LOGGER.info(
                "New setpoint during active override grace: %s -> %s F (mode=%s) — restarting (Issue #1712)",
                old_setpoint_f,
                new_setpoint_f,
                new_mode,
            )
        else:
            _LOGGER.info(
                "New mode change during active override grace: %s → was overriding %s — restarting",
                new_mode,
                ae._manual_override_mode,
            )
        # Issue #664: this is the real production trigger for OVERRIDE_SUPERSEDED,
        # not OVERRIDE_CANCELLED — clear_manual_override() here never calls
        # _cancel_grace_timers() (Issue #282's "Fix D" deliberately leaves the
        # still-running grace protecting the NEW override handle_manual_override()
        # is about to (re)detect below), unlike cancel_override()'s real
        # OVERRIDE_CANCELLED behavior which clears both confirm AND grace. Feeding
        # this as OVERRIDE_CANCELLED (as Issue #647 originally did, shadow-only)
        # would have made an authoritative FSM wrongly force grace to NONE here.
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        self.host.decide_sync(
            ae._replace_thermostat_override,
            reason="new_override_during_grace",
            fsm_kind=_OGFEventKind.OVERRIDE_SUPERSEDED,
            clear_fan=False,
        )
        self.host.decide_sync(
            ae.handle_manual_override,
            source=source,
            old_mode=old_mode,
            new_mode=new_mode,
            classification_mode=(self.host.classification.hvac_mode if self.host.classification else None),
            old_setpoint_f=old_setpoint_f,
            new_setpoint_f=new_setpoint_f,
        )

    # ---- the setpoint ----

    async def async_judge_setpoint_change(
        self, change: ThermostatChange, *, fan_turned_off: bool, mode_override: bool
    ) -> bool:
        """Whether an occupant chose another temperature. If so the change is counted and registered as an override."""
        old_state, new_state = change.old_state, change.new_state
        # Detect manual override: temperature changed but not by us
        # In heat_cool mode the thermostat exposes target_temp_high/target_temp_low, not temperature.
        # setpoint_override gates Block 3 (fan_mode): a single thermostat event that
        # includes BOTH a setpoint change AND a fan_mode change must only fire the setpoint path.
        setpoint_override = False
        setpoint_attrs, old_temp, new_temp, setpoint_changed = self._changed_setpoint(old_state, new_state)
        setpoint_candidate = self._is_occupant_setpoint(
            change, setpoint_attrs, setpoint_changed=setpoint_changed, fan_turned_off=fan_turned_off
        )
        ignored_for_whf, ignored_while_off = self._setpoint_change_ignored(
            new_state, old_temp, new_temp, setpoint_candidate=setpoint_candidate
        )
        # Issue #1775: observe-only (automation off) -- Climate Advisor wrote no plan, so a setpoint step (the
        # thermostat's own schedule, an app, the occupant) is not a deviation from anything and is not an override:
        # no confirmation, no grace, no manual_overrides count. One Activity row records it instead.
        _setpoint_observed_only = (
            setpoint_candidate and not ignored_for_whf and not ignored_while_off and not self.host.automation_enabled
        )
        if _setpoint_observed_only:
            setpoint_override = True  # one root cause per event: the fan_mode block below stays suppressed
            self._record_observed_setpoint(change, setpoint_attrs, old_temp, new_temp, mode_override=mode_override)
        elif setpoint_candidate and not ignored_for_whf and not ignored_while_off:
            # Mark setpoint detection as fired so Block 3 (fan_mode) is suppressed for this event.
            # A single event that changes both setpoint and fan_mode has one root cause; two
            # simultaneous grace periods from one event would confuse the automation engine.
            setpoint_override = True
            old_setpoint_f, new_setpoint_f, numeric = self._count_setpoint_override(
                change, setpoint_attrs, old_temp, new_temp
            )
            _LOGGER.debug("Possible manual override detected: %s -> %s", old_temp, new_temp)
            await self.host.save_state()
            self._register_setpoint_override(
                change,
                old_temp,
                new_temp,
                old_setpoint_f=old_setpoint_f,
                new_setpoint_f=new_setpoint_f,
                numeric=numeric,
                mode_override=mode_override,
            )
        elif fan_turned_off and setpoint_changed:
            # Issue #359 Fix A: fan-off echo branch — the thermostat restored its comfort-program
            # setpoint as a side-effect of the fan being turned off (ecobee behavior).  Do NOT start
            # a grace period.  Instead, schedule a re-assertion so CA's intended setpoint wins after
            # the thermostat settles.
            _LOGGER.info(
                "Setpoint override suppressed: fan-off echo detected, scheduling re-assertion (thermostat=%s)",
                new_temp,
            )
            self.host.hass.async_create_task(self.host.reassert_setpoint_after_fan_off())
        return setpoint_override

    def _changed_setpoint(self, old_state: Any, new_state: Any) -> tuple[list[str], Any, Any, bool]:
        """Which setpoint the event is about: its attributes, the old and new value, and whether it changed."""
        if new_state.state == "heat_cool":
            # Issue #1048: heat_cool exposes a low and a high setpoint. Record whichever one(s)
            # actually changed (the larger move when both did); the old code always read the high
            # setpoint, so a low-only change was logged as magnitude 0.
            setpoint_attrs = [
                _a
                for _a in ("target_temp_high", "target_temp_low")
                if new_state.attributes.get(_a) != old_state.attributes.get(_a)
            ]
            setpoint_changed = bool(setpoint_attrs)
            _sp_attr = setpoint_attrs[0] if setpoint_attrs else "target_temp_high"
            new_temp, old_temp = new_state.attributes.get(_sp_attr), old_state.attributes.get(_sp_attr)
        else:
            _sp_attr = "temperature"
            setpoint_attrs = [_sp_attr]
            new_temp = new_state.attributes.get("temperature")
            old_temp = old_state.attributes.get("temperature")
            setpoint_changed = new_temp != old_temp
        return setpoint_attrs, old_temp, new_temp, setpoint_changed

    def _is_occupant_setpoint(
        self, change: ThermostatChange, setpoint_attrs: list[str], *, setpoint_changed: bool, fan_turned_off: bool
    ) -> bool:
        """Whether a setpoint change can be an occupant's, and not an echo of Climate Advisor's own command.

        One that only a command under way hides is judged again later.
        """
        old_state, new_state = change.old_state, change.new_state
        # Issue #1232: a cloud thermostat can report Climate Advisor's own setpoint write 30-120 s after it was sent,
        # past the 30 s recency guards below. Recognise it by Context, else by value (after rounding to the
        # thermostat's step) against the engine's bounded memory of what CA wrote, inside the 180 s echo window.
        # ``is True`` keeps MagicMock-stubbed engines inert. Computed only for a real setpoint change; a recognised
        # echo is consumed from the memory here, whichever other guard would also have suppressed it.
        _own_setpoint_echo = False
        if setpoint_changed and not change.is_availability_recovery:
            _ev_context = getattr(change.event, "context", None)
            _own_setpoint_echo = (
                self.host.engine.recognise_own_setpoint_echo(
                    {_a: new_state.attributes.get(_a) for _a in setpoint_attrs},
                    step=new_state.attributes.get("target_temp_step"),
                    event_context_id=getattr(_ev_context, "id", None),
                    event_context_parent_id=getattr(_ev_context, "parent_id", None),
                    event_context_user_id=getattr(_ev_context, "user_id", None),
                )
                is True
            )
        # Issue #1397: a thermostat reporting a value within 0.5 F of the setpoint CA last wrote to it (a HomeKit
        # thermostat answers 18.0 C, then 17.9 C a minute later) is holding CA's setpoint, not the occupant. No time
        # window; the reference is dropped below once a change is counted as the occupant's.
        _holds_own_setpoint = False
        if setpoint_changed and not change.is_availability_recovery and not _own_setpoint_echo:
            _ev_context = getattr(change.event, "context", None)
            _holds_own_setpoint = (
                self.host.engine.holds_own_setpoint(
                    {_a: new_state.attributes.get(_a) for _a in setpoint_attrs},
                    event_context_user_id=getattr(_ev_context, "user_id", None),
                )
                is True
            )

        _setpoint_judgeable = bool(
            setpoint_changed
            # Issue #1049: a reconnecting thermostat has no prior setpoint — that is a reading
            # appearing, not an occupant changing it. (Only the recovery case: a missing prior
            # setpoint in any other transition keeps its original override semantics.)
            and not change.is_availability_recovery
            and self.host.day_record.record
            and not _own_setpoint_echo  # Issue #1232: CA's own write echoing back late (value/Context match)
            and not _holds_own_setpoint  # Issue #1397: within 0.5 F of CA's own setpoint
            and not fan_turned_off  # Issue #359 Fix A: fan-off echo suppresses grace
        )
        _setpoint_guarded = _setpoint_judgeable and bool(  # guards only for a candidate (short-circuit as before)
            self.host.engine._temp_command_pending
            or self.host.engine._hvac_command_pending
            or self.is_recent_hvac_command(threshold_seconds=30.0)
            or self.is_recent_temp_command(threshold_seconds=30.0)
            or self.host.fan.command_in_flight()
        )
        setpoint_candidate = _setpoint_judgeable and not _setpoint_guarded
        # Issue #1613: dropped only by CA's own setpoint/mode command guards -> re-check once they clear. Not inside a
        # CA fan-command window: a thermostat may restore its program setpoint after a fan command (ecobee, the
        # post-fan verify), which cannot be told from the occupant.
        if _setpoint_judgeable and _setpoint_guarded and not self.host.fan.command_in_flight():
            self._note_dropped_change(change.event, old_state, new_state, setpoint_attrs)
        return setpoint_candidate

    def _setpoint_change_ignored(
        self, new_state: Any, old_temp: Any, new_temp: Any, *, setpoint_candidate: bool
    ) -> tuple[bool, bool]:
        """Whether it means nothing because the whole-house fan holds the HVAC off, or because the thermostat is Off."""
        # Owner decision (2026-10-31, Issue #1133): while the whole-house fan has suppressed HVAC, the
        # thermostat reads Off only because of the fan and a window is open. A temperature-only change then
        # does not stop the fan, does not resume heat/cool (that would heat an open window) and is not a manual
        # override at all -- only a mode change or turning the fan off ends the session. ``is True`` keeps
        # MagicMock-stubbed engines inert.
        ignored_for_whf = setpoint_candidate and self.host.engine.fan_owner.owns_hvac() is True
        if ignored_for_whf:
            _LOGGER.info(
                "Setpoint change ignored: whole-house fan owns HVAC, not a manual override "
                "old_temp=%s new_temp=%s hvac_mode=%s (only a mode change or the fan turning off ends the session)",
                old_temp,
                new_temp,
                new_state.state,
            )
        # Owner ruling (2026-11-04, Issue #1325): a thermostat that is Off takes no setpoint, so a setpoint-only change
        # while its live mode is Off is not a change at all -- no override, no confirmation, no grace. (An occupant's
        # own change TO Off is a mode change and is handled by the mode block, not here.)
        ignored_while_off = setpoint_candidate and new_state.state == "off"
        if ignored_while_off:
            _LOGGER.debug(
                "Setpoint change ignored: thermostat is Off, a setpoint change while Off is not an override "
                "old_temp=%s new_temp=%s",
                old_temp,
                new_temp,
            )
        return ignored_for_whf, ignored_while_off

    def _record_observed_setpoint(
        self, change: ThermostatChange, setpoint_attrs: list[str], old_temp: Any, new_temp: Any, *, mode_override: bool
    ) -> None:
        """Automation is off: record the new setpoint in Activity, without treating it as an override."""
        old_state, new_state = change.old_state, change.new_state
        _obs_unit = self.host.config.get("temp_unit", "fahrenheit")
        _obs_pairs = [
            (read_attribute_temp_f(old_state, _a, _obs_unit)[0], read_attribute_temp_f(new_state, _a, _obs_unit)[0])
            for _a in setpoint_attrs
        ]
        _obs_changed: list[tuple[float | None, float]] = [(o, n) for o, n in _obs_pairs if n is not None]
        if _obs_changed:
            _obs_old, _obs_new = max(_obs_changed, key=lambda _p: abs(_p[1] - _p[0]) if _p[0] is not None else 0.0)
            # As in the counted-override branch: this value is now the thermostat's/occupant's, not CA's last write
            # (a later return to CA's old value must be seen as a change again; no stale reference after re-enable).
            self.host.engine.forget_held_own_setpoint()
            _LOGGER.info(
                "Thermostat setpoint changed while automation is off: %s -> %s (mode=%s) -- recorded, "
                "not an override (Issue #1775)",
                old_temp,
                new_temp,
                new_state.state,
            )
            if not mode_override:  # a mode change in the same event already registered its own record
                self.host.emit_event(
                    "thermostat_setpoint_changed",
                    {
                        "mode": new_state.state,
                        "old_setpoint_f": round(_obs_old, 2) if _obs_old is not None else None,
                        "new_setpoint_f": round(_obs_new, 2),
                    },
                )

    def _count_setpoint_override(
        self, change: ThermostatChange, setpoint_attrs: list[str], old_temp: Any, new_temp: Any
    ) -> tuple[float | None, float | None, bool]:
        """Add the change to today's record.

        Returns the old and new setpoint in °F, and whether it was a real pair of numbers.
        """
        old_state, new_state = change.old_state, change.new_state
        # Issue #1048: override records are stored in internal °F (read through the unit-aware
        # helper), so every consumer converts once at its display boundary.
        _ov_unit = self.host.config.get("temp_unit", "fahrenheit")
        old_val = new_val = None
        old_setpoint_f = new_setpoint_f = None
        numeric = True
        try:
            _pairs: list[tuple[float, float]] = []
            for _a in setpoint_attrs:
                _o = read_attribute_temp_f(old_state, _a, _ov_unit)[0]
                _n = read_attribute_temp_f(new_state, _a, _ov_unit)[0]
                if _o is not None and _n is not None:
                    _pairs.append((round(_o, 2), round(_n, 2)))
            if not _pairs:
                raise ValueError("setpoint not numeric")
            old_val, new_val = max(_pairs, key=lambda _p: abs(_p[1] - _p[0]))
            old_setpoint_f, new_setpoint_f = old_val, new_val
            magnitude = round(new_val - old_val, 2)
            # Issue #583: increment the counter only after the append below is guaranteed
            # to succeed, so manual_overrides and len(override_details) can never diverge.
            _record = cast("DailyRecord", self.host.day_record.record)  # _setpoint_judgeable (above) requires a record
            _record.manual_overrides += 1
            _record.override_details.append(
                {
                    "time": dt_util.now().strftime("%H:%M"),
                    "old_temp": old_val,
                    "new_temp": new_val,
                    "direction": "up" if magnitude > 0 else "down",
                    "magnitude": abs(magnitude),
                }
            )
            # Issue #1397: counted as the occupant's, so CA no longer holds this setpoint (dialling back to CA's
            # value is the occupant again, until CA writes it).
            self.host.engine.forget_held_own_setpoint()
        except ValueError, TypeError:
            # A missing PRIOR setpoint with a readable new one (Sensi reports temperature=null while Off)
            # is a real occupant change and keeps its original override semantics (Issue #1049, pinned by
            # test_missing_prior_setpoint_without_unavailable_...). Only an UNREADABLE NEW value -- the
            # setpoint vanishing, e.g. an HVAC-off transition reporting None (#583) -- registers nothing.
            numeric = any(read_attribute_temp_f(new_state, _a, _ov_unit)[0] is not None for _a in setpoint_attrs)
            if numeric and change.is_expected_confirmation:
                # Issue #1133 L6: the prior setpoint is missing (a thermostat that reports temperature=null
                # while Off) and CA itself commanded this mode within the last 120 s -- this is CA's own
                # restore echoing back late (past the 30 s recency guards), not the occupant. Scoped to the
                # missing-prior case: with a real prior value a quick occupant tweak right after a CA write
                # must still count.
                numeric = False
                _LOGGER.info(
                    "Setpoint change skipped: echo of Climate Advisor's own command (prior setpoint missing) "
                    "new_temp=%s hvac_mode=%s",
                    new_temp,
                    new_state.state,
                )
            # Issue #583: diagnostic evidence for the still-open Phase (b) investigation
            # (leading hypothesis: a WHF-triggered HVAC-off transition producing a None
            # temperature reading outside the ~30s command-recency window). Do NOT count
            # this as an override — old_temp/new_temp isn't a real setpoint pair.
            try:
                _cmd_age = (
                    f"{seconds_since(change.last_cmd_time, now=dt_util.now()):.0f}s ago"
                    if change.last_cmd_time is not None
                    else "None"
                )
            except TypeError, AttributeError:
                _cmd_age = "None"
            _LOGGER.debug(
                "Setpoint override swallowed (non-numeric temp): old_temp=%s new_temp=%s "
                "hvac_mode=%s last_hvac_command=%s",
                old_temp,
                new_temp,
                new_state.state,
                _cmd_age,
            )
        return old_setpoint_f, new_setpoint_f, numeric

    def _register_setpoint_override(
        self,
        change: ThermostatChange,
        old_temp: Any,
        new_temp: Any,
        *,
        old_setpoint_f: float | None,
        new_setpoint_f: float | None,
        numeric: bool,
        mode_override: bool,
    ) -> None:
        """Hand the new setpoint to the engine: a new override, or the newest version of the one it holds."""
        old_state, new_state = change.old_state, change.new_state
        # Setpoint-only override: mode matches what CA is actively controlling.
        # Use _last_commanded_hvac_mode so heat_cool mode is handled (classification.hvac_mode
        # is always "cool"/"heat"/"off" — never "heat_cool" — so the old check missed heat_cool).
        ae = self.host.engine
        _ca_active_mode = ca_expected_mode(
            ae._last_commanded_hvac_mode,
            self.host.classification.hvac_mode if self.host.classification else None,
        )
        if not numeric:
            # Not a real setpoint pair: nothing was counted above, so nothing may be registered as an
            # override either (it used to log and then fall through to handle_manual_override). Only this
            # block is skipped -- the rest of the handler (fan_mode detection, runtime tracking) still has
            # to run for the same event, so this is a guarded skip, not a function return.
            _LOGGER.info("Setpoint change skipped: non-numeric reading, no override registered")
        elif mode_override:
            pass  # the mode block already registered this event's change: one event, one override
        elif ae._manual_override_active and new_state.state == ae._manual_override_mode:
            # Issue #1712: a new setpoint in the held override's own mode is the occupant's newest action. It
            # used to be dropped here, so the FIRST hold's expiry put the plan back over it. Supersede the held
            # override exactly like a second mode change (Fix D, #201/#1216): its grace keeps running until the
            # new change is confirmed and gets its own full hold.
            self._supersede_override(
                old_state.state,
                new_state.state,
                source="setpoint",
                old_setpoint_f=old_setpoint_f,
                new_setpoint_f=new_setpoint_f,
            )
        elif (
            ae._override_confirm_pending
            and not ae._manual_override_active
            and (ae._override_confirm_source == "setpoint" or new_state.state != ae._override_confirm_mode)
        ):
            # Issue #1712 (pending side): a setpoint change inside the confirmation window is the newest change;
            # record it and restart the window from it as a setpoint change. That covers a second setpoint, and a
            # pending mode change the occupant has since switched back from (it would self-resolve and take the
            # new setpoint with it). A pending MODE change still showing confirms against the live thermostat,
            # setpoint included, so it is left to run.
            _LOGGER.info(
                "Setpoint changed again while pending confirmation: %s -> %s (mode=%s) — restarting (Issue #1712)",
                old_temp,
                new_temp,
                new_state.state,
            )
            self.host.decide_sync(
                ae.handle_manual_override,
                source="setpoint",
                old_mode=old_state.state,
                new_mode=new_state.state,
                classification_mode=(self.host.classification.hvac_mode if self.host.classification else None),
                old_setpoint_f=old_setpoint_f,
                new_setpoint_f=new_setpoint_f,
            )
        elif (
            not ae._manual_override_active
            and not ae._override_confirm_pending
            and self.host.classification is not None
            and new_state.state == _ca_active_mode
        ):
            _LOGGER.info(
                "Setpoint-only manual override detected: %s -> %s (mode=%s matches CA active mode)",
                old_temp,
                new_temp,
                new_state.state,
            )
            self.host.decide_sync(
                ae.handle_manual_override,
                source="setpoint",
                old_mode=old_state.state,
                new_mode=new_state.state,
                classification_mode=(self.host.classification.hvac_mode if self.host.classification else None),
                old_setpoint_f=old_setpoint_f,
                new_setpoint_f=new_setpoint_f,
            )

    # ---- the thermostat's fan ----

    def fan_turned_off(self, old_state: Any, new_state: Any) -> bool:
        """Whether the thermostat's fan was switched off in this event."""
        # Issue #359 Fix A: compute fan-cancel flag BEFORE Block 2 so it can guard setpoint
        # override detection.  When an ecobee user turns the fan off, the thermostat simultaneously
        # restores its comfort-program setpoint — Block 2 would otherwise misread that as a manual
        # setpoint override and start a grace period that blocks CA's intended setpoint.
        _b2_old_fan_mode = old_state.attributes.get("fan_mode")
        _b2_new_fan_mode = new_state.attributes.get("fan_mode")
        return (
            _b2_old_fan_mode is not None
            and _b2_new_fan_mode is not None
            and is_thermostat_fan_physically_active(_b2_old_fan_mode, "", profile=self.host.thermostat.fan_profile())
            and not is_thermostat_fan_physically_active(
                _b2_new_fan_mode, "", profile=self.host.thermostat.fan_profile()
            )
        )

    def judge_fan_mode_change(
        self, change: ThermostatChange, *, fan_turned_off: bool, mode_override: bool, setpoint_override: bool
    ) -> None:
        """Whether an occupant switched the thermostat's fan. If so it starts a fan override, or ends one."""
        old_state, new_state = change.old_state, change.new_state
        # Detect manual fan_mode attribute changes on thermostat (Issue #37)
        new_fan_mode = new_state.attributes.get("fan_mode")
        old_fan_mode = old_state.attributes.get("fan_mode")
        _fan_ctl_37 = fan_control_enabled(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
        _fan_cfg_37 = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        _blower_is_ca_fan_37 = thermostat_blower_is_ca_fan(_fan_cfg_37)
        if not _fan_ctl_37 and new_fan_mode is not None and old_fan_mode is not None and new_fan_mode != old_fan_mode:
            _LOGGER.info(
                "HVAC fan_mode changed outside CA control: %s -> %s (fan_mode=disabled)", old_fan_mode, new_fan_mode
            )
        elif (
            _fan_ctl_37
            and not _blower_is_ca_fan_37
            and new_fan_mode is not None
            and old_fan_mode is not None
            and new_fan_mode != old_fan_mode
        ):
            # Issue #1197 (owner decision 2026-11-01): under whole_house_fan the thermostat's blower is the
            # occupant's own equipment, not Climate Advisor's fan -- no override, no grace, no fan-off handling.
            _LOGGER.info(
                "Thermostat blower change ignored: not Climate Advisor's fan (fan_mode=%s) %s -> %s",
                _fan_cfg_37,
                old_fan_mode,
                new_fan_mode,
            )
        _fan_mode_judgeable = bool(
            _fan_ctl_37
            and _blower_is_ca_fan_37
            and new_fan_mode is not None
            and old_fan_mode is not None
            and new_fan_mode != old_fan_mode
            # Issue #774: an active fan override must not block re-detection of the fan
            # turning OFF — that's the override's own defining condition ending, and is
            # exactly what `fan_turned_off` (computed above) identifies. Only an
            # ON-direction re-detection while already overridden is the redundant case this
            # guard exists to skip.
            and (not self.host.engine.fan_owner.override_active or fan_turned_off)
            # a mode change in the same event that confirms CA's own command: its fan_mode may come with it
            and not (change.is_expected_confirmation and old_state.state != new_state.state)
            and not setpoint_override
            # Issue #1133: one thermostat event, one root cause -- a mode-change override wins over a fan-ON press
            # in the same event, but the fan-OFF/cancel direction still has to end a thermostat-fan override.
            and not (mode_override and not fan_turned_off)
        )
        # CA's own mode/setpoint command windows. ``change.is_expected_confirmation`` is, for a fan-mode-only event (the
        # mode unchanged), only the 120 s "thermostat in the mode CA last commanded" window: a time guard too.
        _fan_mode_hvac_guarded = _fan_mode_judgeable and bool(
            self.host.engine._hvac_command_pending
            or self.is_recent_hvac_command(threshold_seconds=30.0)
            or change.is_expected_confirmation
        )
        if _fan_mode_judgeable and _fan_mode_hvac_guarded and not self.host.fan.command_in_flight():
            # Issue #1613: dropped only by CA's own mode/setpoint command guard -> re-check once it clears. Inside a
            # CA fan-command window it may be that command's own echo: never re-checked.
            self._note_dropped_change(change.event, old_state, new_state, ("fan_mode",))
        if _fan_mode_judgeable and not _fan_mode_hvac_guarded and not self.host.fan.command_in_flight():
            self._register_fan_mode_change(change, old_fan_mode, new_fan_mode, fan_turned_off=fan_turned_off)

    def _register_fan_mode_change(
        self, change: ThermostatChange, old_fan_mode: Any, new_fan_mode: Any, *, fan_turned_off: bool
    ) -> None:
        """Hand the occupant's fan choice to the engine."""
        _fan_ct = self.host.engine.fan_owner.command_time
        try:
            _fan_cmd_age = f"{seconds_since(_fan_ct, now=dt_util.now()):.0f}s ago" if _fan_ct is not None else "None"
        except TypeError, AttributeError:
            _fan_cmd_age = "None"
        try:
            _hvac_cmd_age = (
                f"{seconds_since(change.last_cmd_time, now=dt_util.now()):.0f}s ago"
                if change.last_cmd_time is not None
                else "None"
            )
        except TypeError, AttributeError:
            _hvac_cmd_age = "None"
        _LOGGER.info(
            "Manual HVAC fan_mode change detected: %s -> %s (fan_cmd=%s, hvac_cmd=%s, expected_confirmation=%s)",
            old_fan_mode,
            new_fan_mode,
            _fan_cmd_age,
            _hvac_cmd_age,
            change.is_expected_confirmation,
        )
        # Issue #359 Fix B: direction-aware dispatch — fan-off routes to fan_owner.on_fan_turned_off()
        # (clears fan state, gates nat-vent re-activation) instead of fan_owner.handle_fan_manual_override()
        # (which sets the "user turned fan ON" override flag).
        if fan_turned_off:
            self.host.decide_sync(
                self.host.engine.fan_owner.on_fan_turned_off,
                fan_before=str(old_fan_mode),
                fan_after=str(new_fan_mode),
                hvac_fan=True,
            )
        else:
            self.host.decide_sync(
                self.host.engine.fan_owner.handle_fan_manual_override,
                fan_before=str(old_fan_mode),
                fan_after=str(new_fan_mode),
                hvac_fan=True,
            )

    # ---- a change that landed during a command ----

    def _note_dropped_change(self, event: Any, old_state: Any, new_state: Any, keys: Iterable[str]) -> None:
        """Issues #1603/#1612/#1613: an occupant change the in-flight-command guards dropped is judged again later.

        ``keys`` are what the detector dropped: ``"state"`` (the mode) or attribute names (setpoint attributes,
        ``fan_mode``). Only the guards dropped it (each detector already ruled out CA's own echo first). A mode of
        ``fan_only`` is never re-judged: CA never writes it, so it may be a thermostat's side effect of CA's own fan
        command. Drops merge (the first pre-drop value is kept); one re-check runs ``DROPPED_CHANGE_RECHECK_S`` later.
        """
        attempt = int(getattr(event, "recheck_attempt", 0)) + 1
        drop = self._dropped_change
        if drop is None:
            drop = {"before": {}, "after": {}, "context": getattr(event, "context", None)}
        for key in keys:
            after = _state_value(new_state, key)
            if key == "state" and after == "fan_only":
                _LOGGER.debug("Mode change to fan_only during a CA command not re-checked: may be its side effect")
                continue
            drop["before"].setdefault(key, _state_value(old_state, key))
            drop["after"][key] = after
        if not drop["after"]:
            return
        if attempt > DROPPED_CHANGE_RECHECK_MAX_ATTEMPTS:
            _LOGGER.warning(
                "Thermostat change %s not re-checked: Climate Advisor commands kept the guard set (Issue #1603)",
                drop["after"],
            )
            self._dropped_change = None
            return
        drop["attempt"] = attempt
        self._dropped_change = drop
        prev = self._recheck_cancel
        if prev is not None:
            with contextlib.suppress(Exception):
                prev()
        try:
            self._recheck_cancel = self.host.call_later(
                DROPPED_CHANGE_RECHECK_S, self.host.scoped(self._async_recheck_dropped_change)
            )
        except Exception:  # noqa: BLE001 - a scheduling problem must never break the listener
            self._recheck_cancel = None
            _LOGGER.debug("dropped thermostat-change re-check not scheduled", exc_info=True)

    async def _async_recheck_dropped_change(self, _now: Any = None) -> None:
        """Re-run the SAME thermostat-change detection for what is still showing of a dropped change.

        The synthetic event is the live state with only the dropped keys set back to their pre-drop values in
        ``old_state``; a key no longer showing its dropped value (a later change, an echo of a later CA write
        included, was judged by the listener itself) is left out. Bookkeeping that belongs to the real event
        (promise reading, equipment/runtime edges, swing and observation samples) is not repeated.
        """
        self._recheck_cancel = None
        drop, self._dropped_change = self._dropped_change, None
        if drop is None or self.host.shut_down:
            return
        live = self.host.hass.states.get(self.host.controlled_thermostat())
        if live is None:
            return
        keys = [k for k, v in drop["after"].items() if _state_value(live, k) == v and drop["before"][k] != v]
        if not keys:
            return
        old_value = {k: drop["before"][k] for k in keys}
        old_attrs = {**live.attributes, **{k: v for k, v in old_value.items() if k != "state"}}
        old = _RecheckState(old_value.get("state", live.state), old_attrs)
        new = _RecheckState(live.state, dict(live.attributes))
        _LOGGER.info("Re-checking a thermostat change that landed during a CA command: %s (Issue #1603)", keys)
        await self.host.thermostat_changed(
            cast("Event", _RecheckEvent({"old_state": old, "new_state": new}, drop["context"], drop["attempt"])),
            recheck=True,
        )

    # ---- a grace period that went wrong ----

    def check_stuck_grace(self) -> None:
        """Force-clear an override whose grace ended with no timer left (Issue #321; no weather needed, #1337)."""
        # Bug 2 (Issue #321): Detect stuck grace — override active but timer callback
        # never fired. Force-clear so automation resumes on this cycle.
        _ae = self.host.engine
        if _ae._manual_override_active and not _ae._grace_active and _ae._grace_end_time is not None:
            _stuck_end = dt_util.parse_datetime(_ae._grace_end_time)
            if _stuck_end is not None and dt_util.now() > _stuck_end:
                _LOGGER.error(
                    "Stuck grace detected: manual_override_active=True but grace_end_time"
                    " %s is in the past and no grace timer is active. Force-clearing"
                    " override (Issue #321).",
                    _ae._grace_end_time,
                )
                _stale_mode = _ae._manual_override_mode
                _stale_since = _ae._manual_override_time
                self.host.decide_sync(_ae.clear_manual_override, reason="stuck_grace_recovery")
                self.host.emit_event(
                    "stuck_grace_recovered",
                    {
                        "grace_end_time": _ae._grace_end_time,
                        "stale_mode": _stale_mode,
                        "stale_since": _stale_since,
                    },
                )

    def check_orphaned_grace(self) -> None:
        """Self-heal a grace period left active with no override to protect (Issue #508).

        Mirror of the Issue #321 stuck-grace check (grace_end_time in the past while
        grace_active=False) but the opposite shape: here grace_end_time is typically still in
        the future — the timer would fire correctly on its own — but no override (thermostat or
        fan) is currently active to justify keeping it. Defense-in-depth for anything that clears
        an override without going through AutomationEngine.cancel_override() (e.g. an exception
        mid-cancel, or a future third endpoint that bypasses it). Runs once per coordinator update
        (the 30-min interval plus on-demand refreshes: the 5-min revisit, sensor and fan events), so a
        residual inconsistency self-heals at the next update instead of persisting for hours.

        Scoped via ``ae._grace_protects_override`` (Issue #530): only grace periods started for
        a real override (``_start_grace_period(trigger=...)`` with a trigger in
        ``automation._GRACE_TRIGGERS_PROTECTING_OVERRIDE``) can be "orphaned" in the sense this
        check means. Fan-off cooldown, physical-drift-correction, window-close-resume, and
        nat-vent-exit-resume grace never set an override flag in the first place — checking only
        flag-absence (pre-#530) misread every one of those as orphaned and killed them within
        about one event-loop tick of starting, defeating Issue #359's fan-off protection almost
        universally. This does not weaken the original Issue #508 protection: every trigger that
        genuinely represents an override-confirmation grace is still covered.
        """
        from .override_orphaned_grace import decide_orphaned_grace

        ae = self.host.engine
        # Issue #1216: the one predicate (it also exempts a change still awaiting confirmation -- see its docstring).
        if not decide_orphaned_grace(
            grace_active=bool(ae._grace_active),
            grace_protects_override=bool(getattr(ae, "_grace_protects_override", False)),
            manual_override_active=bool(ae._manual_override_active),
            fan_override_active=bool(ae.fan_owner.override_active),
            override_confirm_pending=bool(ae._override_confirm_pending),
        ):
            return
        _LOGGER.error(
            "Stuck grace detected: grace_active=True but no override is active — force-cancelling grace (Issue #508)."
        )
        _grace_end = ae._grace_end_time
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        # Issue #664: this clears `_grace_active` directly, not via `clear_manual_override()`/
        # `_on_grace_expired()` — confirm was never involved here (Issue #647's own comment:
        # "not via clear_manual_override()"), so only the grace half is dispatched. Closest
        # semantic match is GRACE_TIMER_EXPIRED (grace ending with nothing left to protect).
        # Resolve BEFORE the cancel, so the FSM sees the grace being ended (same order as
        # AutomationEngine._on_grace_expired()'s keep branch).
        self.host.decide_sync(ae._resolve_override_grace_fsm_state, kind=_OGFEventKind.GRACE_TIMER_EXPIRED)
        ae._cancel_grace_timers_action()
        # Issue #679: derive_door_window_lifecycle_state() also takes grace_active as an
        # input; this method used to also re-notify the door/window shadow FSM here
        # (Issue #679's own comment) — that call and the door/window shadow-comparison
        # axis it fed were both removed in Issue #757 Phase 6 Step 4 once door/window's
        # dispatcher became unconditionally FSM-authoritative in production (no shadow
        # replica left to resync).
        self.host.emit_event(
            "stuck_grace_recovered",
            {"grace_end_time": _grace_end, "reason": "grace_without_override"},
        )
