"""The fan in the running zone: the whole-house fan and the thermostat's own fan (Issues #37, #359, #361, #510).

Occupant view: turn the fan on or off by hand and Climate Advisor leaves it that way for the grace period; it never
takes its own command for yours, and a fan that nobody accounts for gets an owner or is stopped.

This part listens to the fan's entities and tells a person's change from the echo of a command, keeps the bookkeeping
true to the physical fan, and says on Status what the fan does. Starting and stopping the fan is decided in the engine;
the only command sent from here re-asserts a fan that gives no feedback (``_async_command_entity``). Related parts:
``fan_remote`` (the wall remote) and ``whf_safety`` (never in a sealed house, never beside the AC).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import i18n
from .const import (
    BLOWER_LEAD_IN_DEFER_S,
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    CONF_FAN_STATE_ENTITY,
    CONF_FAN_STATE_FEEDBACK,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    is_availability_recovery,
)
from .fan_mode_resolver import is_thermostat_fan_physically_active
from .fan_status import (
    FAN_STATUS_FIREPLACE,
    FAN_STATUS_THERMOSTAT,
    fan_entity_on,
    fan_transition_is_echo_of,
    is_ca_fan_running,
    is_dual_entity_transmitter_event,
    resolve_untracked_fan_status,
)
from .hvac_action import is_hvac_compressor_active
from .status_text import CodedText, fan_status_coded, fan_status_compound, fan_status_text
from .time_utils import seconds_since
from .whf_safety_live import check_after_event
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .coordinator import ClimateAdvisorCoordinator
    from .fan_remote_live import PendingPress
    from .thermostat_profile import FanProfile

_LOGGER = logging.getLogger(__name__)

_NO_FAN_MODES: Final = ("", "none", None, FAN_MODE_DISABLED)  # what ``fan_mode`` holds in a zone without a fan


def _after_fan_event(fan: FanLive, event: Any) -> None:
    fan.host.whf_safety.request_check("fan_entity")


class FanHost(ZoneHost):
    """What only this part asks of its zone."""

    @property
    def automation_enabled(self) -> bool:
        """Automation is switched on (off: Climate Advisor only watches)."""
        return self._c._automation_enabled

    def fan_profile(self) -> FanProfile:
        """What each fan mode of the thermostat does."""
        return self._c.thermostat.fan_profile()

    @property
    def last_compressor_start(self) -> float | None:
        """When heating or cooling last started (epoch seconds), None before the first start."""
        return self._c.day_record.last_compressor_start_ts

    def blower_balance_running(self) -> bool:
        """A blower balancing test or run has the blower on."""
        return self._c.blower_balance_trial_running()

    def record_promise_reading(self) -> None:
        """Take a reading for the promise check (evidence only)."""
        self._c.watch.record_reading()

    def observe_command(self, domain: str, service: str, data: dict[str, Any], source: str) -> None:
        """Tell the promise check about a command that does not go through the engine."""
        self._c.watch.observe_command(domain, service, data, source)

    def reassert_setpoint(self, reason: str) -> Coroutine[Any, Any, None]:
        """Send today's plan to the thermostat again."""
        return self._c._async_reassert_setpoint_now(reason)


class FanLive(ZonePart):
    """One zone's fan: who runs it and what it does. Event loop only."""

    host: FanHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = FanHost(coordinator)
        self._unsub: list[Callable[[], None]] = []
        self._untracked_noted: bool = False  # Issue #331 follow-up: entry/exit dedup for fan_running_untracked
        self._state_entity_warned: bool = False  # Issue #359: WHF Type 2 fallback warning dedup
        self._last_commanded: bool | None = None  # Issue #361: command-only mode — last on/off commanded
        self._lead_in_cancel: Callable[[], None] | None = None  # Issue #1535: the lead-in fan re-check
        self._release_cancel: Callable[[], None] | None = None  # Issue #1215
        # Issue #874: dedup window for the "WHF _fan_active=True but physical state=off"
        # stale-flag warning, shared by both whf_status() and status()
        # so the same real drift condition logs at most once per 60s regardless of which
        # function (or how many times either function) is called per update cycle.
        self._stale_flag_warned_at: datetime | None = None
        # Issue #988: dedup window for the HVAC-fan-mode sibling of the warning above
        # ("HVAC fan _fan_active=True but thermostat reports fan off"). Kept as its own field,
        # not shared with _stale_flag_warned_at, because FAN_MODE_BOTH can have both
        # conditions live at the same time and one must not suppress logging the other.
        self._hvac_stale_flag_warned_at: datetime | None = None

    # ---- life cycle ----

    async def async_start(self) -> None:
        """Listen to the fan (for detecting manual fan overrides)."""
        fan_entity = self.host.config.get(CONF_FAN_ENTITY)
        if fan_entity:
            self._unsub.append(
                async_track_state_change_event(
                    self.host.hass,
                    fan_entity,
                    self.host.scoped(self.async_entity_changed),
                )
            )

        # Fan state entity (Issue #359: WHF Type 2 dual-entity support)
        # When a separate physical-state entity is configured and differs from the command entity,
        # register an additional listener so physical on/off transitions are detected.
        _fan_state_entity = self.host.config.get(CONF_FAN_STATE_ENTITY)
        if _fan_state_entity and _fan_state_entity != fan_entity:
            self._unsub.append(
                async_track_state_change_event(
                    self.host.hass,
                    _fan_state_entity,
                    self.host.scoped(self.async_entity_changed),
                )
            )

        # Issue #361: log fan control mode (state-feedback vs command-only) at startup
        _fan_mode_cfg = self.host.config.get(CONF_FAN_MODE, "")
        if _fan_mode_cfg not in _NO_FAN_MODES:
            _feedback_mode = "state-feedback" if self.state_feedback() else "command-only"
            _LOGGER.info(
                "Fan control mode: %s (fan_entity=%s, fan_state_entity=%s, fan_state_feedback=%s)",
                _feedback_mode,
                self.host.config.get(CONF_FAN_ENTITY, ""),
                self.host.config.get(CONF_FAN_STATE_ENTITY, ""),
                self.state_feedback(),
            )

    def stop(self) -> None:
        if self._lead_in_cancel is not None:  # Issue #1535
            self._lead_in_cancel()
            self._lead_in_cancel = None
        if self._release_cancel is not None:  # Issue #1215
            self._release_cancel()
            self._release_cancel = None
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    # ---- the fan's state ----

    def state_feedback(self) -> bool:
        """Return True if the fan entity provides reliable physical-state feedback (Issue #361)."""
        return bool(self.host.config.get(CONF_FAN_STATE_FEEDBACK, False))

    def physical_state(self) -> bool | None:
        """Return whether the fan is physically running, or None if feedback is disabled (Issue #361).

        When ``fan_state_feedback`` is False (command-only mode), returns None — the entity
        state only echoes the last command and cannot be used for override detection.

        When ``CONF_FAN_STATE_ENTITY`` is configured and feedback is enabled, reads that entity's
        state for physical on/off detection.  Falls back to ``CONF_FAN_ENTITY`` state if the
        state entity is unavailable or not configured.  Logs a WARNING (once per unavailability)
        when falling back.

        Returns:
            True/False if the fan is physically running (feedback mode). None means UNKNOWN and
            must never be read as off (Issue #1050, #1048 change 21): command-only mode, an
            unavailable/unknown/missing command entity, an ``assumed_state`` entity, or no fan
            entity configured at all.
        """
        if not self.state_feedback():
            _LOGGER.debug("_get_fan_physical_state: returning None — fan_state_feedback=False (command-only mode)")
            return None
        fan_state_entity_id = self.host.config.get(CONF_FAN_STATE_ENTITY)
        if fan_state_entity_id:
            state = self.host.hass.states.get(fan_state_entity_id)
            state_on = fan_entity_on(state)
            if state_on is not None:
                self._state_entity_warned = False  # reset on success
                return state_on
            # Unavailable or missing — warn once then fall back
            if not self._state_entity_warned:
                _LOGGER.warning(
                    "Fan state entity %s is unavailable — falling back to fan command entity for physical state",
                    fan_state_entity_id,
                )
                self._state_entity_warned = True
        # Fallback: read the fan command entity
        fan_entity_id = self.host.config.get(CONF_FAN_ENTITY)
        if fan_entity_id:
            return fan_entity_on(self.host.hass.states.get(fan_entity_id))
        return None

    # ---- Climate Advisor's own commands ----

    def is_recent_command(self, threshold_seconds: float = 30.0) -> bool:
        """Check if a fan command was issued recently (race guard).

        Adding a new fan-state listener (physical entity, RF remote, or otherwise)?
        This is the shared echo-suppression primitive — call it before treating any
        transition/event as external. Current call sites: the coordinator's
        _async_thermostat_changed (see the Issue #417 sibling list there), async_entity_changed,
        and fan_remote.async_remote_changed (Issue #567). Missing this guard on a new listener
        has shipped as a production bug twice (#417, #567) — don't add a third.
        """
        cmd_time = self.host.engine.fan_owner.command_time
        if cmd_time is None:
            return False
        return seconds_since(cmd_time, now=dt_util.now()) < threshold_seconds

    def command_in_flight(self) -> bool:
        """A CA fan command is in flight or under 30 s old: a thermostat side effect of it cannot be told apart."""
        return bool(self.host.engine.fan_owner.command_pending or self.is_recent_command(threshold_seconds=30.0))

    async def _async_command_entity(self, *, on: bool) -> bool:
        """Issue a turn_on or turn_off service call to the configured WHF fan entity (Issue #361).

        Used by command-only reconciliation; reuses the same domain-split pattern as
        automation.py ``fan_owner.activate()`` / ``fan_owner.deactivate()``.

        Issue #589: this is the automation's only action choke point that did not honor
        ``_automation_enabled``/``dry_run`` — disabling automation left this specific
        fan-reconciliation path free to keep issuing real hardware commands. Gated here,
        matching the "[DRY RUN] Would ..." convention used by automation.py's other
        choke points (``fan_owner.activate``/``fan_owner.deactivate``/``_set_hvac_mode``/etc.).

        Returns True if a real service call was issued, False if skipped (no fan entity
        configured, or automation disabled).
        """
        fan_entity_id = self.host.config.get(CONF_FAN_ENTITY)
        if not fan_entity_id:
            _LOGGER.debug("_async_command_fan_entity: no fan_entity configured — skipping")
            return False
        domain = fan_entity_id.split(".")[0]  # fan, switch or input_boolean
        service = "turn_on" if on else "turn_off"
        if self.host.refuse_if_shut_down(f"call {domain}.{service} {fan_entity_id}"):
            return False
        if not self.host.automation_enabled:
            _LOGGER.info(
                "[DRY RUN] Would command fan entity %s.%s entity_id=%s (automation disabled)",
                domain,
                service,
                fan_entity_id,
            )
            return False
        _LOGGER.debug(
            "_async_command_fan_entity: %s.%s entity_id=%s",
            domain,
            service,
            fan_entity_id,
        )
        # Issue #1128: this is the one command path that does not go through the engine's choke
        # point, so it reports to the promise journal itself (Issue #1129: no Context, by design --
        # it only runs in command-only mode where fan-entity echoes are never read as overrides).
        self.host.observe_command(domain, service, {"entity_id": fan_entity_id}, "fan")
        await self.host.hass.services.async_call(domain, service, {"entity_id": fan_entity_id})
        return True

    # ---- a change of the fan's entity: ours or theirs ----

    @check_after_event(_after_fan_event)
    async def async_entity_changed(self, event: Event) -> None:
        """Detect manual fan entity state changes (Issue #37), then re-check WHF safety (Issue #1144).

        The safety check (decorator) runs AFTER the override handling and regardless of any of its early
        returns (command-only skip, startup coalescing, override already active, the 30 s echo guard): those
        guards exist to avoid mis-attributing a change, but the safety rule is about the fan's physical
        state, not about who caused it. Running after the override is recorded also avoids re-creating
        the #1130 refresh race.
        """
        # Issue #1215: take a promise reading AT the transition (evidence first, before every early return), so the
        # whole-house-fan sealed-house promise (P9) sees when a run starts and when it ends, not only the last
        # periodic sample inside it (on 2026-11-01 it reported 87 s for a fan that ran 177 s).
        self.host.record_promise_reading()
        self.host.cycles.flags()  # Issue #1512: a fan run is an exclusion flag on the open cycles
        # Issue #361: command-only mode — entity state changes are command echoes, not physical signals.
        if not self.state_feedback():
            _LOGGER.debug(
                "fan_entity state change ignored — fan_state_feedback=False"
                " (command echo only, not a physical override signal)"
            )
            return

        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return

        # Issue #1178: the fan entity waking from unavailable/unknown stamps a fresh last_changed that nobody
        # pressed -- the same reconnect filter the thermostat listener applies (Issue #1049). Recorded before every
        # early return so the ground-truth occupant stamp can tell the wake-up from an occupant turning the fan on.
        # Only a wake-up INTO on matters: a reconnect to off must not keep a later real turn-on from its stamp.
        if is_availability_recovery(old_state) and new_state.state == "on":
            _reconnected_at = getattr(new_state, "last_changed", None)
            if isinstance(_reconnected_at, datetime):
                self.host.whf_safety.note_reconnected(_reconnected_at)
                _LOGGER.info(
                    "Fan entity reconnected (%s -> %s): not an occupant action for the safety-rule stamp",
                    old_state.state,
                    new_state.state,
                )

        # Issue #491: suppress fan-entity override detection during startup coalescing —
        # a real WHF entity can report a transient state blip while HA is still settling
        # right after restart, which was previously misread as a fresh manual override.
        if self.host.starting_up(f"fan override detection for {new_state.state}"):
            return

        if new_state.state == old_state.state:
            return

        # Issue #1215: on a dual-entity install the TRANSMITTER (control) entity is not a witness of what the
        # occupant did. The QuietCool firmware flips it on its own (a remote press sets it at once, and it corrects
        # itself from the power reading after a lag: off at 90 s for a start that never produced power, or a brief
        # "on" when an off lags past 25 s), none of which is a person at the fan. Occupant on/off detection comes
        # only from the POWER entity (below) and the RF remote events (fan_remote.async_remote_changed). Everything else
        # the transmitter fed stays: the promise reading above, the reconnect stamp above, and the WHF safety
        # re-check (decorator), which keys on the physical reading anyway. No display refresh here: it would run
        # before the press was classified (the #1130 race).
        if is_dual_entity_transmitter_event(
            self.host.config.get(CONF_FAN_ENTITY),
            self.host.config.get(CONF_FAN_STATE_ENTITY),
            self.state_feedback(),
            event.data.get("entity_id"),
        ):
            # Not an override, but still the occupant's start on its way (HomeKit / HA UI flips the transmitter now,
            # the power reading follows): mark it so CA's own start does not read the lag as #449 drift.
            _ctx = event.context
            if (
                not self.host.engine.fan_owner.command_pending
                and not self.host.engine.fan_owner.fan_command_context_matches(
                    getattr(_ctx, "id", None), getattr(_ctx, "parent_id", None)
                )
            ):
                self.host.engine.fan_owner.note_occupant_fan_action()
            _LOGGER.info(
                "Fan transmitter entity change ignored for override detection: %s -> %s"
                " (dual-entity install: only the power entity and RF remote events detect the occupant)",
                old_state.state,
                new_state.state,
            )
            return

        # Issue #510: refresh immediately on every genuine physical transition, regardless of
        # whether an override is currently active or what caused it -- so the displayed status
        # never waits on the next scheduled coordinator poll (up to 30 min) to reflect reality.
        # Display-only: does not affect the override-detection/decision logic. Previously
        # this refresh only fired from inside the "override already active" branch,
        # leaving the display stale whenever a physical transition happened with NO override
        # active (the exact mechanism behind Issue #510's reported staleness). Mirrors the
        # identical Issue #489 pattern already used for door/window.
        #
        # Issue #1130: the refresh is requested only AFTER the transition has been classified
        # (override / grace recorded), never before. HA starts the refresh task eagerly and the
        # debouncer runs it immediately, so scheduling it first let _async_update_data()'s
        # untracked-fan backstop switch off a fan the occupant had just turned on (and, for an
        # off press, let nat-vent re-engage before the grace period started). `finally` keeps
        # the display refresh on every exit path of the classification, as before.
        _LOGGER.debug(
            "fan_entity physical transition %s -> %s — requesting refresh (after override detection)"
            " so displayed status stays live",
            old_state.state,
            new_state.state,
        )
        try:
            # Issue #482: HA attaches the originating service call's Context to every
            # state-changed Event. When CA itself issued the fan command (via
            # automation.py's fan_owner._call_fan_service_with_context), it records that Context's id.
            # If this event's own context.id (or its parent_id, for cases where the target
            # integration wraps CA's context in a child context) matches a recently-issued
            # CA command, that is an authoritative "CA caused this" signal — logged here on
            # EVERY change (matched or not) so a future investigation has direct evidence
            # instead of needing cross-source timestamp archaeology (the gap this issue
            # closes).
            #
            # Issue #561: matches against a short-lived set of recently-issued command
            # contexts (fan_owner.fan_command_context_matches()) rather than a
            # single last-write-wins id — two fan commands issued in close succession (e.g.
            # a duplicate reactivation attempt from a since-fixed reentrancy gap) could
            # otherwise have the second command's context overwrite the first's before this
            # listener evaluated the first command's resulting event, misattributing CA's
            # own action to the user.
            #
            # This is treated as an ADDITIONAL/corroborating signal alongside the
            # existing fan_owner.command_pending/timing checks below, not a replacement for
            # them: context propagation through third-party fan/switch integrations
            # (especially a one-way RF transmitter entity with no feedback of its own)
            # is not guaranteed reliable by HA core, so a non-match here does not prove
            # the change was external — it only fails to prove it was CA's. A match,
            # however, is conclusive.
            event_context = getattr(event, "context", None)
            event_context_id = getattr(event_context, "id", None) if event_context is not None else None
            event_context_parent_id = getattr(event_context, "parent_id", None) if event_context is not None else None
            # Issue #561: matches against a short-lived set of recently-issued CA command
            # contexts rather than a single last-write-wins id — a second overlapping fan
            # command could otherwise overwrite the first's id before this listener saw the
            # first command's resulting event, causing CA's own action to be misattributed
            # as a manual override.
            context_confirms_ca = self.host.engine.fan_owner.fan_command_context_matches(
                event_context_id, event_context_parent_id
            )
            _LOGGER.debug(
                "fan_entity state change provenance: %s -> %s event_context_id=%s"
                " event_context_parent_id=%s context_confirms_ca=%s",
                old_state.state,
                new_state.state,
                event_context_id,
                event_context_parent_id,
                context_confirms_ca,
            )

            # Skip if this change was initiated by us — either the transient
            # command-pending bookkeeping (existing guard) or a confirmed event.context
            # match (Issue #482, additional signal).
            if self.host.engine.fan_owner.command_pending or context_confirms_ca:
                if context_confirms_ca and not self.host.engine.fan_owner.command_pending:
                    _LOGGER.info(
                        "Fan entity change attributed to CA via event.context match (id=%s) —"
                        " suppressing (would otherwise have been evaluated as external)",
                        event_context_id,
                    )
                return

            # Issue #787: `unavailable` on this entity can reflect a transient connectivity/API
            # dropout (e.g. an ESPHome encryption-handshake hiccup between Home Assistant and the
            # device) rather than a real physical change. The sibling remote listener
            # (fan_remote.async_remote_changed, Issue #495) already guards `unavailable` for the same
            # physical device family; this listener never had the equivalent treatment, so a brief
            # connectivity blip was misread as a manual override (going unavailable->on) followed
            # immediately by a manual cancel (on->unavailable), each starting its own bogus grace
            # period. Cross-check the ground-truth fan_state_entity (when fan_state_feedback is
            # enabled) before trusting either direction of an `unavailable` transition.
            if new_state.state == "unavailable" or old_state.state == "unavailable":
                ground_truth_on = self.physical_state()
                if ground_truth_on is not None:
                    # Use the ground-truth reading in place of the (possibly bogus) raw
                    # entity state for the dispatch decision below. The existing dispatch
                    # conditions already produce "no dispatch" whenever this matches what
                    # CA currently believes (fan_owner.active) — no separate early-return needed
                    # here, and none should be added: an `unavailable->on` recovery must
                    # still correctly dispatch fan_owner.handle_fan_manual_override() if ground truth
                    # shows a real state CA doesn't already expect (e.g. a genuine override
                    # that happens to coincide with a connectivity blip).
                    _LOGGER.info(
                        "Fan entity availability blip (%s -> %s) — using ground truth"
                        " (fan_state_entity) instead of the raw transition: physically %s",
                        old_state.state,
                        new_state.state,
                        "on" if ground_truth_on else "off",
                    )
                    is_on = ground_truth_on
                else:
                    # No ground-truth fan_state_entity configured (Type-1 install) — there is no
                    # way to confidently distinguish a connectivity blip from a real physical
                    # change here. Do not dispatch a manual override/cancel off an `unavailable`
                    # transition with no corroborating signal; a debounce-based mitigation for
                    # this case is tracked as a follow-up (see Issue #787).
                    _LOGGER.warning(
                        "Fan entity unavailable transition (%s -> %s) with no fan_state_entity"
                        " configured — cannot confirm this is a real change; skipping"
                        " override/cancel classification",
                        old_state.state,
                        new_state.state,
                    )
                    return
            else:
                is_on = new_state.state in {"on"}

            # Issue #1198: a remote press is waiting for the fan to report on. The configured state entity
            # (a power detector) lags the RF press by 8-15 s, so the press is applied HERE, the moment the
            # fan's ground truth reads on, rather than at a fixed deadline. While it still reads off, the
            # command entity's echo of the same press must not record its own separate (token-less)
            # override: that would defeat the gate and double-record the press.
            _remote_pending = self.host.fan_remote.press_pending
            _remote_burst_open = self.host.fan_remote.burst_open
            if is_on and (_remote_pending or _remote_burst_open):
                _ground_truth = self.physical_state()
                if _ground_truth is True and _remote_pending:
                    pending = self.host.fan_remote.take_pending_press()
                    _LOGGER.info(
                        "Fan remote press confirmed by the fan (%s -> %s): recording override",
                        old_state.state,
                        new_state.state,
                    )
                    # _remote_pending (read just above) means a confirm burst is waiting, so the take returns it.
                    self.host.fan_remote.apply_press(cast("PendingPress", pending))
                    return
                if _remote_pending or _ground_truth is False:
                    # Dual-entity installs: the transmitter (command entity) echoes the press within ~1-2 s,
                    # before the burst flushes and long before the detector reports. The remote press owns
                    # this turn-on; recording a token-less override here would hold HVAC off for the default
                    # grace even if the fan never runs.
                    _LOGGER.info(
                        "Fan entity on deferred to the remote press (%s -> %s): waiting for the fan to report running",
                        old_state.state,
                        new_state.state,
                    )
                    return
                # Burst open and the fan already reads running: fall through to the normal path.

            # Skip if fan override is already active AND this is not the fan turning off — the
            # display refresh is requested in the finally below, after this classification (Issue #510); an "on"
            # transition here is a redundant re-announcement, already accounted for. An "off"
            # transition, however, is the override's own defining condition ending and must not
            # be swallowed here (Issue #774) — it falls through to the direction-aware dispatch
            # below instead of returning.
            if self.host.engine.fan_owner.override_active and is_on:
                _LOGGER.info(
                    "Fan/state entity changed while override already active (%s -> %s) — "
                    "skipping override re-detection (display refresh follows in the finally below)",
                    old_state.state,
                    new_state.state,
                )
                return

            # Skip if a fan command was issued recently (cloud thermostat echo guard). Issue #1215: only a transition
            # the same way as CA's last WHF command can be its lagging echo; the fan turning ON seconds after CA's
            # stop is the occupant at the remote (the sibling of the RF-event guard in fan_remote.async_remote_changed).
            if self.is_recent_command(threshold_seconds=30.0):
                _direction = self.host.engine.fan_owner.last_whf_command_direction(30.0)
                if fan_transition_is_echo_of(_direction, is_on):
                    return
                _LOGGER.info(
                    "Fan transition processed: cannot be an echo of CA's last command is_on=%s ca_command=%s",
                    is_on,
                    _direction,
                )

            if is_on and not self.host.engine.fan_owner.active:
                # Fan turned on externally — manual override
                _LOGGER.info(
                    "Manual fan override detected: %s -> %s (integration expected fan off)",
                    old_state.state,
                    new_state.state,
                )
                self.host.decide_sync(
                    self.host.engine.fan_owner.handle_fan_manual_override,
                    fan_before=str(old_state.state),
                    fan_after=str(new_state.state),
                    event_context_id=event_context_id,
                )
            elif not is_on and (self.host.engine.fan_owner.active or self.host.engine.fan_owner.override_active):
                # Fan turned off externally — route to fan_owner.on_fan_turned_off() to clear fan state and
                # gate nat-vent re-activation (Issue #359 Fix C).  fan_owner.handle_fan_manual_override() is
                # the "user turned fan ON" path and must NOT be called here.
                #
                # Issue #774: the `fan_owner.override_active` half of this condition matters when an
                # active fan override (user turned the fan on, CA backed off) ends because the
                # fan turns back off — `fan_owner.active` stays False for the whole life of an override
                # (CA never "owns" that run), so checking `fan_owner.active` alone would silently drop
                # this dispatch for exactly the case an override protects.
                _LOGGER.info(
                    "Fan turned off externally: %s -> %s (integration expected fan on)",
                    old_state.state,
                    new_state.state,
                )
                self.host.decide_sync(
                    self.host.engine.fan_owner.on_fan_turned_off,
                    fan_before=str(old_state.state),
                    fan_after=str(new_state.state),
                    event_context_id=event_context_id,
                )
        finally:
            self.host.hass.async_create_task(self.host.request_refresh())

    # ---- who owns a running fan ----

    def self_heal_ownership(self) -> None:
        """Quiet ownership invariant (Issues #1103/#1104).

        CA claims a fan it commanded, but the blower is physically off and nothing explains it.
        """
        ae = self.host.engine
        if not ae.fan_owner.active:
            return
        if (
            ae.natural_vent.active
            or ae.fan_owner.min_runtime_active
            or ae.fan_owner.override_active
            or ae.fan_owner.command_pending
            or self.is_recent_command(threshold_seconds=30.0)
        ):
            return
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode == FAN_MODE_WHOLE_HOUSE:
            return  # separate physical device; the drift check owns it
        cs = self.host.hass.states.get(self.host.controlled_thermostat())
        if cs is None:
            return
        if is_thermostat_fan_physically_active(
            str(cs.attributes.get("fan_mode", "")),
            str(cs.attributes.get("hvac_action", "")).lower(),
            profile=self.host.fan_profile(),
        ):
            return
        if fan_mode == FAN_MODE_BOTH and self.physical_state() is not False:
            return
        _LOGGER.info("Self-heal: cleared stale fan ownership (fan_mode=%s, blower physically off)", fan_mode)
        self.host.emit_event(
            "fan_ownership_self_healed",
            {
                "was_on_since": ae.fan_owner.on_since,
                "reason": i18n.Msg("activity.reason_fan_ownership_self_healed"),
                "fan_mode_config": fan_mode,
            },
        )
        ae.fan_owner.clear_stale_fan_ownership()

    def running_for_reconcile(self, *, fan_mode_attr: str, hvac_action_attr: str) -> bool:
        """Archetype-aware 'is a fan running' signal for fan_owner.reconcile() (Issue #423).

        Every caller of fan_owner.reconcile() previously derived this signal purely from
        the thermostat's own fan_mode/hvac_action attributes, regardless of configured fan_mode.
        That's correct for FAN_MODE_HVAC (the thermostat's own blower IS the fan), but wrong for
        FAN_MODE_WHOLE_HOUSE — a physically separate switch/relay whose real state the
        thermostat's attributes say nothing about. A thermostat-internal fan-schedule blip could
        (and did — Issue #423) cause reconcile to "adopt" a whole-house fan that was never
        actually turned on, permanently wedging fan_owner.active=True with no physical entity state
        ever changing to trigger the normal async_entity_changed() self-correction.

        FAN_MODE_HVAC: thermostat attributes ARE the fan — trust them, unchanged.
        FAN_MODE_WHOLE_HOUSE: use physical_state() (the real configured WHF entity)
            when fan_state_feedback is enabled. With no physical reading (command-only mode, or
            an unreadable entity) use Climate Advisor's own record of the fan (fan_owner.active), the
            only reading it has and the one the fan cards use (Issue #1500). The thermostat
            signal says nothing about a whole-house fan: under whole_house_fan the blower is the
            occupant's equipment, not CA's fan (#1197). Reading it here made every AC/heat cycle
            that ended with the blower "on" look like an unwarranted whole-house fan, so CA sent
            a needless turn-off, logged a nat-vent exit and armed the #790 lockout (and, in
            observe-only, left a stale "running" flag, Issue #1499).
        FAN_MODE_BOTH: ORs both signals. This is a strict superset of the old (wrong) behavior,
            not a true per-device model — the WHF and HVAC blower can genuinely be in different
            states and a single boolean can't represent that. Tracked as a known gap in a
            separate follow-up issue; do not treat this as a full BOTH-archetype fix.
        """
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        thermostat_signal = is_thermostat_fan_physically_active(
            fan_mode_attr, hvac_action_attr, profile=self.host.fan_profile()
        )
        if fan_mode == FAN_MODE_HVAC:
            return thermostat_signal
        if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            physical = self.physical_state()
            if physical is not None:
                return physical if fan_mode == FAN_MODE_WHOLE_HOUSE else (physical or thermostat_signal)
            if fan_mode == FAN_MODE_WHOLE_HOUSE:
                # Issue #1500: CA's own record, never the blower -- a run CA started or the occupant's recorded run
                # (live, or persisted across a restart and waiting to be re-armed by this reconcile, #1045).
                ae = self.host.engine
                return bool(
                    ae.fan_owner.active
                    or ae.fan_owner.override_active
                    or ae.fan_owner.pending_override_rearm_end is not None
                )
            return thermostat_signal  # unsupported `both` (#1175): unchanged
        return thermostat_signal

    def should_run_backstop(self, is_untracked: bool) -> bool:
        """Whether the periodic ``backstop_30min`` untracked-fan reconcile should fire now.

        Issue #627: previously this was an inline condition that checked only
        ``fan_owner.override_active``/``_grace_active`` — not ``_startup_coalesce_active``, unlike
        every sibling override-detection check in this file. That let the backstop fire on
        the very first ``_async_update_data()`` cycle after a restart, before
        ``restore_state()``'s Issue #263/#327 clean-slate settle window (300s) had elapsed,
        using a flag (``fan_owner.override_active``) that clean-slate had just wiped. It
        misclassified a whole-house fan still legitimately running under a pre-restart
        RF-remote timer as "unwarranted," turned it off, and released ``fan_owner.pre_fan_hvac_mode``
        (the flag ``fan_owner.owns_hvac()`` depends on) — letting ``apply_classification()``
        commit the thermostat to Cool mode moments later with nothing left to stop it (a
        real AC/whole-house-fan mutex violation). Extracted to its own method so this exact
        predicate can be unit tested directly.
        """
        return (
            is_untracked
            and not self.host.settling
            and not self.host.engine.fan_owner.override_active
            and not self.host.engine._grace_active
            # Issue #1545: the running blower is Climate Advisor's own fireplace circulation (Issue #1587: or a blower
            # balancing test)
            and self.host.engine.fan_owner.ca_circulation_owns_blower() is not True
        )

    async def async_reconcile_blower(
        self,
        fan_mode_attr: str,
        hvac_action_attr: str,
        *,
        recent_hvac_session_ended: bool,
        thermostat_blower_phase: bool,
    ) -> None:
        """The #347 reconcile of a thermostat blower CA does not own (adopt as nat-vent, turn off, or observe)."""
        await self.host.decide(
            self.host.engine.fan_owner.reconcile,
            indoor=self.host.indoor_temp(),
            outdoor=self.host.outdoor_temp,
            # Issue #423: this is the exact site that could misfire on a WHF config —
            # hvac_action transitioning to "fan" is a thermostat-internal event unrelated
            # to a physically separate whole-house fan. Archetype-aware derivation checks
            # the real fan entity's state instead of assuming this transition means it.
            thermostat_fan_running=self.running_for_reconcile(
                fan_mode_attr=fan_mode_attr, hvac_action_attr=hvac_action_attr
            ),
            any_sensor_open=self.host.any_sensor_open(),
            trigger="thermostat_state_change",
            recent_hvac_session_ended=recent_hvac_session_ended,
            # only when set, so the ordinary call is unchanged
            **({"thermostat_blower_phase": True} if thermostat_blower_phase else {}),
        )

    def defer_blower_reconcile(self, fan_start_ts: float) -> None:
        """Re-check an unowned ``idle -> fan`` after BLOWER_LEAD_IN_DEFER_S (Issue #1535), heat and cool alike."""

        async def _later(_now: Any) -> None:
            self._lead_in_cancel = None
            if self.host.shut_down:
                return
            started = self.host.last_compressor_start
            if isinstance(started, int | float) and started >= fan_start_ts - 1.0:
                _LOGGER.info("The thermostat's fan was the blower's lead-in before a run: not adopted (Issue #1535)")
                return
            state = self.host.hass.states.get(self.host.controlled_thermostat())
            ae = self.host.engine
            if (
                state is None
                or str(state.attributes.get("hvac_action", "")).lower() != "fan"
                or ae.fan_owner.active
                or ae.natural_vent.active
                or ae.fan_owner.override_active
                or ae.fan_owner.command_pending
                or self.is_recent_command(threshold_seconds=30.0)
            ):
                return
            await self.async_reconcile_blower(
                str(state.attributes.get("fan_mode", "")),
                "fan",
                recent_hvac_session_ended=False,
                thermostat_blower_phase=False,
            )

        prev = self._lead_in_cancel
        if prev is not None:  # a newer fan start replaces the pending re-check
            with contextlib.suppress(Exception):
                prev()
        try:
            self._lead_in_cancel = self.host.call_later(BLOWER_LEAD_IN_DEFER_S, self.host.scoped(_later))
        except Exception:  # noqa: BLE001 - a scheduling problem must never break the listener
            self._lead_in_cancel = None
            _LOGGER.debug("lead-in fan re-check not scheduled", exc_info=True)

    def _note_untracked(self, status: str, _is_untracked: bool) -> None:
        """The Activity events of a fan nobody accounts for."""
        # Issue #331 follow-up: surface an UNTRACKED fan (the thermostat running its own
        # blower/fan that CA did not command) in the event log so it is not invisible.
        # Deduped entry/exit: emit once when the fan enters the untracked-running state and
        # once when it clears — never per cooling-cycle. Classify the inferred source.
        _untracked_logged = self._untracked_noted
        if _is_untracked and not _untracked_logged:
            _cs2 = self.host.hass.states.get(self.host.controlled_thermostat())
            _t_mode = _cs2.state if _cs2 else "unknown"
            _t_action = str(_cs2.attributes.get("hvac_action", "")) if _cs2 else ""
            _t_fan = str(_cs2.attributes.get("fan_mode", "")) if _cs2 else ""
            # Issue #1664: ``source_code`` (``blower_during_cycle`` / ``fan_schedule``) is what the Activity Log renders
            # in the viewer's language; ``source`` keeps the English record (older rows carry only that).
            _source_code = "blower_during_cycle" if _t_mode in ("cool", "heat", "heat_cool") else "fan_schedule"
            _source = (
                f"thermostat blower during {_t_mode} cycle"
                if _source_code == "blower_during_cycle"
                else "thermostat fan schedule/circulation"
            )
            _fan_mode_val = self.host.engine.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            _fan_device = (
                "whf"
                if _fan_mode_val == FAN_MODE_WHOLE_HOUSE
                else "hvac_fan"
                if _fan_mode_val == FAN_MODE_HVAC
                else "both"
                if _fan_mode_val == FAN_MODE_BOTH
                else "none"
            )
            self.host.emit_event(
                "fan_running_untracked",
                {
                    "hvac_action": _t_action,
                    "fan_mode": _t_fan,
                    "thermostat_mode": _t_mode,
                    "source": _source,
                    "source_code": _source_code,
                    "fan_device": _fan_device,
                },
            )
            self._untracked_noted = True
        elif not _is_untracked and _untracked_logged and not is_ca_fan_running(status):
            # Genuinely stopped (or disabled) — not just reclassified to a different active
            # status (e.g. an override/reconcile now owning the same still-running fan).
            _fan_mode_clr = self.host.engine.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            _fan_device_clr = (
                "whf"
                if _fan_mode_clr == FAN_MODE_WHOLE_HOUSE
                else "hvac_fan"
                if _fan_mode_clr == FAN_MODE_HVAC
                else "both"
                if _fan_mode_clr == FAN_MODE_BOTH
                else "none"
            )
            self.host.emit_event("fan_untracked_cleared", {"fan_device": _fan_device_clr})
            self._untracked_noted = False
        elif not _is_untracked and _untracked_logged:
            # Issue #774: the fan is still running — status() just started
            # explaining it via a different active status (override, active, nat-vent) in
            # this same cycle. That is a reclassification, not a stop; don't emit a
            # misleading "Fan stopped" event for it, but do clear our own tracking flag
            # since it is no longer "untracked" by any definition.
            self._untracked_noted = False

    async def async_reconcile_untracked(self, status: str) -> None:
        """Each planning cycle, with its ``status()``: name a fan nobody accounts for in Activity, then give it an
        owner or stop it."""
        is_untracked = status == "running (untracked)"
        self._note_untracked(status, is_untracked)
        # Issue #359 Fix D: periodic backstop — reconcile an untracked fan at each 30-min cycle.
        # The one-shot trigger in _async_thermostat_changed is guarded by
        # not fan_owner.override_active, but that flag may already be True from Block 3 in the same
        # event, leaving the untracked fan permanently unresolved.  This backstop catches it.
        #
        # Issue #571: this backstop no longer fires in the few seconds right after CA's own
        # nat-vent exit commands the fan off — is_untracked is derived from
        # status(), and that function's ground-truth fallbacks now route through
        # resolve_untracked_fan_status(), which returns "inactive" (not "running (untracked)")
        # while a very recent CA-issued off-command's propagation to the physical entity is
        # still pending. Previously every legitimate exit briefly looked externally-owned to
        # this backstop, triggering a spurious fan_owner.reconcile() adopt/re-exit right
        # after the real exit already happened.
        #
        # Issue #510 0.2: this backstop now ALSO catches the mirror-direction drift bug
        # (a stale natural_vent.active flag masking a physically-running WHF) with zero
        # additional code — is_untracked is derived from status(), and 0.1b's
        # fix in that function makes the nat-vent-stale case resolve to "running (untracked)"
        # too (previously it resolved to "nat-vent (session active, fan idle)", which this
        # backstop's `is_untracked` check never matched). A separate 2-tick-confirm pure
        # decision function was drafted for this direction and then deliberately discarded
        # once this was discovered — reusing this already-shipped, already-tested mechanism
        # is strictly simpler and lower-risk than adding a parallel one that does the same
        # job. The ~30-min cadence here (vs. the primary direction's ~10-min 2-tick confirm)
        # is acceptable for this direction: it's an automation-ownership bookkeeping concern,
        # not a display concern (0.1a/0.1b already fix display immediately and independently).
        #
        # Issue #955: 0.1b's "resolve to running (untracked)" above was itself unconditional —
        # a mid-session nat-vent cycle-off (natural_vent.active stays True) had no OFF-direction
        # recency guard the way the ground-truth fallback got under #571, so a very recent
        # CA-issued cycle-off could still misread as externally-owned here for a ~30s window.
        # Fixed by routing 0.1b's branch through the same resolve_untracked_fan_status() guard.
        # Issue #627: gate this backstop behind the startup-coalescing window, the same
        # idiom every sibling override-detection check in this file already uses (see the
        # "Startup coalescing active — suppressing X detection" log lines below). Without
        # this gate, this backstop fires on the very first _async_update_data() cycle after
        # restart — before restore_state()'s Issue #263/#327 clean-slate settle window has
        # had any chance to elapse — and its only gate (fan_owner.override_active) is exactly the
        # flag that clean-slate just wiped to False. That let it misread a whole-house fan
        # still legitimately running under a pre-restart RF-remote timer as "unwarranted,"
        # turn it off, and release fan_owner.pre_fan_hvac_mode (the flag fan_owner.owns_hvac() depends on)
        # — which then let apply_classification() commit the thermostat to Cool mode moments
        # later with nothing left to stop it (a real AC/whole-house-fan mutex violation). The
        # premature correction also armed the 5-minute correction cooldown, silently
        # suppressing the properly-designed _do_startup_coalesce() -> fan_owner.reconcile
        # (trigger="ha_restart") call at the real 300s coalescing boundary from ever
        # re-evaluating. Delaying this backstop until the window closes costs nothing in
        # steady-state operation (_startup_coalesce_active is False the rest of the time) and
        # lets the intended ha_restart-triggered reconcile make the first real decision.
        if self.should_run_backstop(is_untracked):
            _LOGGER.info("Fan running untracked with no active override/grace — triggering periodic reconciliation")
            _cs_bst = self.host.hass.states.get(self.host.controlled_thermostat())
            _bst_fan_mode = str(_cs_bst.attributes.get("fan_mode", "")) if _cs_bst else ""
            _bst_hvac_action = str(_cs_bst.attributes.get("hvac_action", "")).lower() if _cs_bst else ""
            if not is_hvac_compressor_active(_bst_hvac_action):
                await self.host.decide(
                    self.host.engine.fan_owner.reconcile,
                    indoor=self.host.indoor_temp(),
                    outdoor=self.host.outdoor_temp,
                    # Issue #423: archetype-aware — WHF mode checks the real fan entity's
                    # physical state instead of always trusting the thermostat's attributes.
                    thermostat_fan_running=self.running_for_reconcile(
                        fan_mode_attr=_bst_fan_mode,
                        hvac_action_attr=_bst_hvac_action,
                    ),
                    any_sensor_open=self.host.any_sensor_open(),
                    trigger="backstop_30min",
                )
            else:
                _LOGGER.warning(
                    "Periodic reconciliation skipped: HVAC actively %s — fan is thermostat blower",
                    _bst_hvac_action,
                )
        elif is_untracked and self.host.settling:
            _LOGGER.debug("Startup coalescing active — suppressing untracked-fan backstop reconciliation")

    async def async_assert_command_only(self) -> None:
        """Each planning cycle: send a fan without state feedback the wanted state again when it may differ."""
        # Issue #361: command-only fan reconciliation (fan_state_feedback=False).
        # When the fan entity only echoes the last command, we cannot detect physical overrides
        # via state changes.  Instead, assert the desired state idempotently each 30-min cycle.
        _ae_cmd = self.host.engine
        if not self.state_feedback() and _ae_cmd is not None:
            _fan_mode_cmd = self.host.config.get(CONF_FAN_MODE, "")
            if _fan_mode_cmd not in _NO_FAN_MODES:
                _desired_on = bool(_ae_cmd.fan_owner.active)
                _grace_on = bool(_ae_cmd._grace_active)
                _override_on = bool(_ae_cmd.fan_owner.override_active)
                _last_cmd = self._last_commanded
                # Issue #1370 (P5): no on-command while the indoor reading is unreadable. This path bypasses
                # fan_owner.activate(), so it needs its own refusal; for a command-only fan the re-send is a real
                # start whenever someone switched the fan off at the wall. The off assert is never refused.
                _blind = self.host.indoor_temp() is None
                if _desired_on and _last_cmd is not True and not _grace_on and not _override_on and _blind:
                    _LOGGER.info(
                        "Fan command-only assert: desired=on skipped — indoor temperature unreadable (fan_entity=%s)",
                        self.host.config.get(CONF_FAN_ENTITY, ""),
                    )
                elif _desired_on and _last_cmd is not True and not _grace_on and not _override_on:
                    _LOGGER.info(
                        "Fan command-only assert: desired=on last_commanded=%s → issuing on command (fan_entity=%s)",
                        _last_cmd,
                        self.host.config.get(CONF_FAN_ENTITY, ""),
                    )
                    if await self._async_command_entity(on=True):
                        self._last_commanded = True
                elif not _desired_on and _last_cmd is not False and not _grace_on and not _override_on:
                    _LOGGER.info(
                        "Fan command-only assert: desired=off last_commanded=%s → issuing off command (fan_entity=%s)",
                        _last_cmd,
                        self.host.config.get(CONF_FAN_ENTITY, ""),
                    )
                    if await self._async_command_entity(on=False):
                        self._last_commanded = False
                else:
                    _LOGGER.debug(
                        "Fan command-only assert: desired=%s last_commanded=%s — no command needed",
                        "on" if _desired_on else "off",
                        _last_cmd,
                    )

    # ---- asked by the engine ----

    @callback
    def on_grace_ended(self) -> None:
        """Called by automation engine after any grace period expires (Issue #359 Fix D).

        Schedules a fan-reconciliation check so an untracked fan is caught as soon as
        grace clears rather than waiting for the next 30-min coordinator cycle.
        """
        self.host.hass.async_create_task(self._async_reconcile_after_grace())

    @callback
    def on_deferred_reconcile(self) -> None:
        """Called by the engine when a reconcile turn-off the 5-minute floor deferred can land (Issue #1390)."""
        self.host.spawn(self._async_reconcile_after_grace(trigger="deferred_retry"))

    async def _async_reconcile_after_grace(self, trigger: str = "post_grace_expiry") -> None:
        """Check if the fan is still running and reconcile if needed (Issue #359 Fix D).

        After a grace period expires (``post_grace_expiry``), or when a reconcile turn-off deferred by the
        5-minute toggle floor can land (``deferred_retry``, Issue #1390).
        """
        # Issue #361: command-only mode — no physical-state entity to read.
        # Reset last_commanded so the next _async_update_data() cycle re-asserts the desired state.
        if not self.state_feedback():
            cmd_only_ae = self.host.engine
            if cmd_only_ae is not None:
                desired = bool(cmd_only_ae.fan_owner.active)
                _LOGGER.info(
                    "Post-grace fan reconcile (command-only): asserting desired_state=%s"
                    " (feedback unavailable — will re-assert on next cycle)",
                    "on" if desired else "off",
                )
                self._last_commanded = None
            return

        ae: AutomationEngine | None = self.host.engine  # None on a partially built coordinator (tests)
        if ae is None:
            return
        _cs_pg = self.host.hass.states.get(self.host.controlled_thermostat())
        if _cs_pg is None:
            return
        fan_mode = str(_cs_pg.attributes.get("fan_mode", ""))
        hvac_action = str(_cs_pg.attributes.get("hvac_action", "")).lower()
        # Issue #510 0.3: the outer gate previously used the THERMOSTAT's own fan_mode/
        # hvac_action directly (fan_mode == "on" or hvac_action == "fan"), unconditionally —
        # correct for FAN_MODE_HVAC (thermostat blower IS the fan) but wrong for a WHF
        # install where the fan is a physically separate device: the thermostat's own fan
        # attributes normally show no activity there, so the gate was always False and
        # fan_owner.reconcile() below never ran for WHF-only installs, even though the
        # archetype-aware value was ALREADY being computed correctly (just only as an inner
        # call argument, never consulted for the gate itself). Fixed by computing the
        # archetype-aware value once and using it for both the gate and the call — also
        # removes a redundant duplicate computation of "is the fan running" (previously
        # computed once wrong, once right).
        archetype_fan_running = self.running_for_reconcile(
            fan_mode_attr=fan_mode,
            hvac_action_attr=hvac_action,
        )
        _LOGGER.info(
            "Post-grace fan check: fan_mode=%s hvac_action=%s archetype_fan_running=%s",
            fan_mode,
            hvac_action,
            archetype_fan_running,
        )
        if archetype_fan_running and not is_hvac_compressor_active(hvac_action):
            await self.host.decide(
                ae.fan_owner.reconcile,
                indoor=self.host.indoor_temp(),
                outdoor=self.host.outdoor_temp,
                thermostat_fan_running=archetype_fan_running,
                any_sensor_open=self.host.any_sensor_open(),
                trigger=trigger,
            )

    def on_release_reclassify(self, reason: str = "WHF release") -> None:
        """Called by the engine when a manual/remote WHF session releases HVAC suppression
        (Issue #495, ``fan_owner.release_hvac_and_reclassify``).

        Reuses ``_async_reassert_setpoint_after_fan_off`` (Issue #359 Fix A) rather than a
        separate reclassify path — both scenarios are "a WHF-related HVAC suppression just
        ended, push CA's current classification back to the thermostat" and share the same
        5s-settle-then-reclassify mechanics.

        Deliberately NOT ``@callback``-decorated (Issue #1215): it is a plain synchronous method the engine calls
        from the event loop, and under the test stubs ``@callback`` replaces the method with a mock, which made the
        whole release-reclassify invisible to the harness.
        """
        # Issue #1215: the 5 s settle runs on Home Assistant's own timer (cancelled on unload), not as a sleep inside a
        # task, so it is visible to the time-stepped harness and a reload cannot leave it running on a dead instance.
        _LOGGER.info("WHF release reclassify armed: settle_s=5 reason=%s", reason)
        _previous = self._release_cancel
        if _previous is not None:
            _previous()

        @callback
        def _settled(_now: Any) -> None:
            self._release_cancel = None
            self.host.spawn(self.host.reassert_setpoint(reason))

        self._release_cancel = self.host.call_later(5, self.host.scoped_sync(_settled))

    # ---- Status ----

    def is_running(self, _status: str | None = None) -> bool:
        """Return True if the fan is running for any reason.

        Covers CA-activated, manual override, and untracked states so that
        chart_log entries correctly reflect fan activity even when CA's own
        fan_owner.active flag is False (e.g. post-heat blowdown still in progress).

        Issue #510 0.4: accepts an optional pre-computed status string so a caller that
        already invoked ``status()`` this cycle (e.g. ``_async_update_data_impl``,
        which calls it repeatedly and was producing duplicate WARNING log lines) can pass it
        through instead of triggering another full recomputation. Defaults to None (computes
        fresh, exactly as before) — every other caller is unaffected.
        """
        status = _status if _status is not None else self.status()
        return status not in {"inactive", "disabled"}

    def physically_running(self, _status: str | None = None) -> bool:
        """Return True iff the fan is physically spinning right now.

        Differs from is_running() by excluding the
        'nat-vent (session active, fan idle)' state — nat-vent armed but
        between cycles means the session is active but the blower is not on.

        Used for the chart_log ``fan_running`` field so the frontend can
        distinguish a spinning fan from a merely armed nat-vent session.

        Issue #510 0.4: see is_running()'s docstring — same optional-cache pattern.
        """
        status = _status if _status is not None else self.status()
        return status in {
            "active",
            "running (manual override)",
            "running (untracked)",
            FAN_STATUS_THERMOSTAT,
        }

    @fan_status_coded
    def status(self) -> str:
        """Compute the current fan status string (returned as a ``CodedText``: the token, its code and its message).

        Priority order:
        1. CA-activated fan (fan_owner.active=True) → "active" (or "active (unconfirmed)" briefly,
           see Issue #510 0.1c below)
        2. Manual override → "running (manual override)" / "off (manual override)"
        3. Ground-truth fallback: physical WHF entity, then thermostat fan_mode/hvac_action —
           catches post-restart state, user/Ecobee-initiated fan runs that CA didn't command.
        4. "inactive"

        Issue #510: ground truth (the physical WHF entity, when configured with
        fan_state_feedback) now wins over CA's own internal session flags wherever it's
        available, rather than being consulted only as a last resort — see 0.1b (nat-vent
        branch) and 0.1c (active-unconfirmed settling) below.

        Issue #571: the ground-truth fallbacks (WHF and HVAC/BOTH) route through
        ``resolve_untracked_fan_status()`` — the OFF-direction mirror of 0.1c's ON-direction
        guard. When CA has just cleared its own ownership flags and commanded the fan off,
        the physical/thermostat signal may not have caught up yet; without this guard that
        brief propagation window was misread as an externally-owned fan and force-corrected
        by the ``backstop_30min`` reconcile (see that block's comment below).

        Issue #955: the nat-vent branch (0.1b) gained the identical OFF-direction guard —
        it was left out of #571's scope even though a mid-session nat-vent cycle-off
        (``natural_vent.active`` stays True) hits that branch, not the ground-truth
        fallback, and needs the same propagation grace window.
        """
        ae = self.host.engine
        fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode == FAN_MODE_DISABLED:
            return "disabled"
        # Issue #510 0.1b: read ground truth at most once, reused by every branch below that
        # needs it (including the nat-vent session-flag branch, which previously never
        # consulted it at all) — but still lazily, exactly like the pre-#510 code: the
        # override_active+fan_active=True fast path below must NOT trigger a physical-state
        # read at all (an existing, deliberate property this codebase already tests for).
        _physical_on_cache: list[bool | None] = []

        def _physical_on() -> bool | None:
            if not _physical_on_cache:
                _physical_on_cache.append(
                    self.physical_state() if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH) else None
                )
            return _physical_on_cache[0]

        if ae.fan_owner.override_active:
            if ae.fan_owner.active:
                return "running (manual override)"
            # fan_owner.active=False: check physical state to distinguish
            # "user is running it" from "user turned it on then off"
            if _physical_on() is True:
                return "running (manual override)"
            return "off (manual override)"
        if ae.fan_owner.active:
            if _physical_on() is False:
                # Issue #510 0.1c: a brand-new CA command hasn't had time to propagate to the
                # physical entity yet — that's expected and NOT the bug; only treat this as a
                # stale flag once enough time has passed that ground truth should be trusted.
                if self.is_recent_command(threshold_seconds=30.0):
                    return "active (unconfirmed)"
                _stale_now = dt_util.now()
                _stale_last = self._stale_flag_warned_at
                if _stale_last is None or (_stale_now - _stale_last).total_seconds() >= 60:
                    _LOGGER.warning(
                        "WHF _fan_active=True but physical state=off — possible stale flag after manual stop"
                    )
                    self._stale_flag_warned_at = _stale_now
                return "inactive"
            return "active"
        # Issue #510 0.1b: nat-vent session flag can go stale (still "active" between cycles,
        # or after an external change CA hasn't reconciled) while the fan is genuinely running
        # for an unrelated reason — trust confirmed ground truth over the session flag.
        # Issue #955: also gate this through the same OFF-direction recency guard Issue #571
        # added to the ground-truth-fallback branch below — a mid-session nat-vent cycle-off
        # (natural_vent.active stays True) hits THIS branch, not that one, and a very recent
        # CA-issued off-command needs the identical propagation grace window here too.
        if ae.natural_vent.active:
            if _physical_on() is True:
                _nv_status = resolve_untracked_fan_status(
                    recent_fan_command=self.is_recent_command(threshold_seconds=30.0),
                    idle_status="nat-vent (session active, fan idle)",
                )
                if _nv_status == "running (untracked)":
                    _LOGGER.info(
                        "WHF nat-vent session flag stale but physical state confirms running — "
                        "displaying running (untracked) instead of trusting the session flag"
                    )
                return _nv_status
            return "nat-vent (session active, fan idle)"
        # WHF ground-truth fallback: reads fan_state_entity (Type 2) or fan_entity (Type 1).
        # Catches post-restart and externally-run WHF when CA's internal flags are all clear.
        if _physical_on() is True:
            return resolve_untracked_fan_status(recent_fan_command=self.is_recent_command(threshold_seconds=30.0))
        # Ground-truth fallback: CA's flag says inactive, but check what the
        # thermostat is actually doing. Catches post-restart and externally-run fan.
        if fan_mode in (FAN_MODE_HVAC, FAN_MODE_BOTH):
            climate_entity_id = self.host.controlled_thermostat()
            cs = self.host.hass.states.get(climate_entity_id) if climate_entity_id else None
            if cs is not None:
                thermostat_fan_mode = cs.attributes.get("fan_mode", "")
                thermostat_hvac_action = str(cs.attributes.get("hvac_action", "")).lower()
                if is_thermostat_fan_physically_active(
                    thermostat_fan_mode, thermostat_hvac_action, profile=self.host.fan_profile()
                ):
                    if self.host.blower_balance_running():
                        return "active"  # Issue #1587: Climate Advisor's blower balancing test or run
                    if ae.fan_owner.is_thermostat_schedule_blower():
                        return FAN_STATUS_THERMOSTAT
                    return resolve_untracked_fan_status(
                        recent_fan_command=self.is_recent_command(threshold_seconds=30.0)
                    )
        return "inactive"

    def whf_status(self) -> CodedText | None:
        """The WHF status (token + any rate-limit note) as a ``CodedText``, or None when WHF is not configured."""
        token, rate = self._whf_status_parts()
        if token is None:
            return None
        return fan_status_compound(fan_status_text(token), rate=rate)

    def _whf_status_parts(self) -> tuple[str | None, str | CodedText]:
        """Return WHF-specific status, or None when WHF is not configured.

        Issue #510: same ground-truth-first priority as status() — see that
        method's docstring and 0.1b/0.1c below for the rationale.

        Issue #874: the stale-flag WARNING below is deduped with a short windowed check
        (same shape as the WINDOWED — not permanent — content-keyed dedup used elsewhere
        in this codebase, e.g. AutomationEngine._recent_duplicate()/Issue #591) so that
        repeated reads of this same real condition within one update cycle (multiple
        consumers reading ATTR_WHF_STATUS, or this function being called more than once
        for the same instant) log the warning once, not once per read.
        """
        ae = self.host.engine
        fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return None, ""
        physical_on = self.physical_state()
        if ae.fan_owner.override_active:
            status = (
                "running (manual override)" if ae.fan_owner.active or physical_on is True else "off (manual override)"
            )
        elif ae.fan_owner.active:
            if physical_on is False:
                if self.is_recent_command(threshold_seconds=30.0):
                    status = "active (unconfirmed)"
                else:
                    _whf_stale_now = dt_util.now()
                    _whf_stale_last = self._stale_flag_warned_at
                    if _whf_stale_last is None or (_whf_stale_now - _whf_stale_last).total_seconds() >= 60:
                        _LOGGER.warning(
                            "WHF _fan_active=True but physical state=off — possible stale flag after manual stop"
                        )
                        self._stale_flag_warned_at = _whf_stale_now
                    status = "inactive"
            else:
                status = "active"
        elif ae.natural_vent.active:
            # Issue #955: same OFF-direction recency guard as status()'s
            # mirror branch above — a mid-session nat-vent cycle-off stays in this
            # branch (not the ground-truth fallback below) and needs the identical
            # propagation grace window.
            if physical_on is True:
                status = resolve_untracked_fan_status(
                    recent_fan_command=self.is_recent_command(threshold_seconds=30.0),
                    idle_status="nat-vent (session active, fan idle)",
                )
                if status == "running (untracked)":
                    _LOGGER.info(
                        "WHF nat-vent session flag stale but physical state confirms running — "
                        "displaying running (untracked) instead of trusting the session flag"
                    )
            else:
                status = "nat-vent (session active, fan idle)"
        elif physical_on is True:
            status = resolve_untracked_fan_status(recent_fan_command=self.is_recent_command(threshold_seconds=30.0))
        else:
            status = "inactive"
        return status, self._rate_limit_note(ae)

    def _rate_limit_note(self, ae: AutomationEngine) -> str | CodedText:
        """Append '(<direction> pending — 5-min floor, applies at HH:MM:SS)' to the WHF
        status while a toggle is still deferred by the Issue #641 cooldown — Status Card
        Ontology rule: extend the existing card's value string, don't add a new one.
        Returns "" once the cooldown has elapsed; never raises on a mocked/partial engine
        (isinstance guard, matching StatusLive._grace_remaining()'s existing defensive pattern
        for the same reason).

        Issue #649: reworded from the original "(rate-limited Xs ago)", which didn't say
        what was pending or when it would resolve — this names the direction (using the
        same "activate"/"deactivate" strings the fan FSM path already tracks)
        and the exact clock time the deferred toggle will apply.
        """
        until = getattr(ae.fan_owner, "rate_limited_until", None)
        if not isinstance(until, datetime):
            return ""
        remaining = (until - dt_util.now()).total_seconds()
        if remaining <= 0:
            return ""
        direction = getattr(ae.fan_owner, "rate_limited_direction", None)
        pending = "on" if direction == "activate" else "off"
        return CodedText(
            "rate_limit", i18n.Msg("status.part.rate_limit", pending=pending, t=i18n.Time(dt_util.as_local(until)))
        )

    def with_blind_note(self, status: str | None, *, card: str) -> str | None:
        """Append the blind-fan note to a Fan (WHF)/(HVAC) card value (Issue #1037).

        Status Card Ontology: extends the existing fan card's value string (no new card), and
        the Status card says nothing about it. Reads the engine's single authoritative
        ``fan_limits.indoor_blind_info`` — never recomputes a deadline (Issues #625/#860/#677). Returns the
        status unchanged for None, for no live episode, and for a mocked/partial engine
        (non-dict ``fan_limits.indoor_blind_info``), matching _rate_limit_note()'s defensive shape.

        ``card`` is ``"whf"`` or ``"hvac"``. In FAN_MODE_BOTH one session narrated on both cards
        would be the same fact twice (Status Card Ontology), so only the WHF card carries it.
        """
        if status is None:
            return None
        if card == "hvac" and self.host.engine.config.get(CONF_FAN_MODE) == FAN_MODE_BOTH:
            return status
        info = getattr(getattr(self.host.engine, "fan_limits", None), "indoor_blind_info", None)
        if not isinstance(info, dict):
            return status
        stop_at = info.get("stop_at")
        if isinstance(stop_at, datetime):
            now = dt_util.now()
            if isinstance(now, datetime) and stop_at <= now:
                # Deadline passed but the stop has not landed (e.g. the Issue #641 rate limiter
                # deferred the fan-off): never advertise a time that is already in the past.
                note = i18n.Msg("status.part.blind_stop_pending")
            else:
                note = i18n.Msg("status.part.blind_stops", t=i18n.Time(dt_util.as_local(stop_at)))
        else:
            note = i18n.Msg("status.part.blind_no_stop")
        return fan_status_compound(status, blind=note)

    @fan_status_coded
    def hvac_status(self) -> str | None:
        """Return HVAC-fan-blower-specific status (a ``CodedText``), or None when HVAC fan is not configured.

        Issue #571: mirrors whf_status()'s ground-truth-first shape — including
        the ON-direction "active (unconfirmed)"/stale-flag guard, which this function never
        had until now (unlike its two siblings, which gained it under Issue #510). Reads the
        thermostat fan_mode/hvac_action ground truth via a memoized closure so it's computed
        at most once per call, shared between the ON-direction guard and the OFF-direction
        fallback below.

        Issue #988: brought three more siblings-had-it-first gaps into parity with
        whf_status()/status() — the stale-flag WARNING now dedupes on
        the same 60s window as Issue #874's WHF fix (own field, not shared, since FAN_MODE_BOTH
        can have both conditions live at once), and the override-active/nat-vent-idle branches
        now consult _thermostat_fan_on() the same way their WHF counterparts consult
        _physical_on() (Issue #510), instead of trusting a possibly-stale flag unconditionally.
        """
        ae = self.host.engine
        fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_HVAC, FAN_MODE_BOTH):
            return None

        _thermostat_on_cache: list[bool | None] = []

        def _thermostat_fan_on() -> bool | None:
            if not _thermostat_on_cache:
                climate_entity_id = self.host.controlled_thermostat()
                cs = self.host.hass.states.get(climate_entity_id) if climate_entity_id else None
                if cs is None:
                    _thermostat_on_cache.append(None)
                else:
                    thermostat_fan_mode = cs.attributes.get("fan_mode", "")
                    thermostat_hvac_action = str(cs.attributes.get("hvac_action", "")).lower()
                    _thermostat_on_cache.append(
                        is_thermostat_fan_physically_active(
                            thermostat_fan_mode, thermostat_hvac_action, profile=self.host.fan_profile()
                        )
                    )
            return _thermostat_on_cache[0]

        if ae.fan_owner.override_active:
            if ae.fan_owner.active:
                return "running (manual override)"
            # fan_owner.active=False: check ground truth to distinguish
            # "user is running it" from "user turned it on then off" (Issue #988,
            # mirroring whf_status()'s equivalent branch).
            if _thermostat_fan_on() is True:
                return "running (manual override)"
            return "off (manual override)"
        if ae.fan_owner.active:
            if _thermostat_fan_on() is False:
                if self.is_recent_command(threshold_seconds=30.0):
                    return "active (unconfirmed)"
                _hvac_stale_now = dt_util.now()
                _hvac_stale_last = self._hvac_stale_flag_warned_at
                if _hvac_stale_last is None or (_hvac_stale_now - _hvac_stale_last).total_seconds() >= 60:
                    _LOGGER.warning(
                        "HVAC fan _fan_active=True but thermostat reports fan off — possible"
                        " stale flag after manual stop"
                    )
                    self._hvac_stale_flag_warned_at = _hvac_stale_now
                return "inactive"
            return "active"
        # Issue #988: nat-vent session flag can go stale the same way WHF's can (Issue #510
        # 0.1b) — trust confirmed ground truth over the session flag here too.
        if ae.natural_vent.active:
            if _thermostat_fan_on() is True:
                _nv_status = resolve_untracked_fan_status(
                    recent_fan_command=self.is_recent_command(threshold_seconds=30.0),
                    idle_status="nat-vent (session active, fan idle)",
                )
                if _nv_status == "running (untracked)":
                    _LOGGER.info(
                        "HVAC fan nat-vent session flag stale but thermostat confirms running — "
                        "displaying running (untracked) instead of trusting the session flag"
                    )
                return _nv_status
            return "nat-vent (session active, fan idle)"
        if _thermostat_fan_on() is True:
            if self.host.fireplace.circulating:
                return FAN_STATUS_FIREPLACE  # Issue #1545: Climate Advisor's fireplace circulation
            if self.host.blower_balance_running():
                return "active"  # Issue #1587: Climate Advisor's blower balancing test or run
            if ae.fan_owner.is_thermostat_schedule_blower():
                return FAN_STATUS_THERMOSTAT
            return resolve_untracked_fan_status(recent_fan_command=self.is_recent_command(threshold_seconds=30.0))
        return "inactive"

    def occupant_requests_text(self, ae: AutomationEngine, trigger: str) -> str | CodedText:
        """Issue #1205: name the occupant's fan request that outlives the running grace (owner decision 2026-11-01).

        "Fan off" and "fan on" are separate requests from a thermostat change; once the thermostat override's grace
        replaces the grace that carried them, the card would otherwise show only the override while CA still keeps
        the fan off (or leaves the occupant's fan running) until the request's own deadline. isinstance guards: tests
        stub the engine as a bare MagicMock.
        """
        now_raw: object = dt_util.now()  # object: tests stub the clock
        if not isinstance(now_raw, datetime):
            return ""
        now = now_raw

        def _at(value: Any) -> i18n.Time | None:
            if not isinstance(value, datetime):
                return None
            try:
                if value <= now:
                    return None
            except TypeError:
                return None
            return i18n.Time(dt_util.as_local(value))

        hold_msg: i18n.Msg | str = ""
        run_msg: i18n.Msg | str = ""
        hold_at = _at(getattr(ae.fan_owner, "off_hold_until", None))
        if hold_at is not None and trigger != "fan_off":
            hold_msg = i18n.Msg("status.part.fan_hold", t=hold_at)
        run_at = _at(getattr(ae.fan_owner, "override_until", None))
        if (
            run_at is not None
            and trigger != "fan_manual_override"
            and getattr(ae.fan_owner, "override_active", False) is True
        ):
            run_msg = i18n.Msg("status.part.fan_run", t=run_at)
        if not hold_msg and not run_msg:
            return ""
        return CodedText("fan_requests", i18n.Msg("status.part.fan_requests", hold=hold_msg, run=run_msg))

    def nat_vent_held_by(self) -> str | None:
        """Why a live window-cooling session's fan is off although the room is at or above the cycling on-point, or
        None when the cycling rule itself is what keeps it off (Issue #1876 review A-F4). Pure read, never raises.

        The Status fan line says "window cooling ready, fan starts at X" only when that is true (None); otherwise it
        names the block: ``humid_air`` (#1691), ``outdoor_air`` (#1867), ``fireplace`` (#1545), ``fan_off_hold``
        (#1205), ``outdoor_warmer`` (outdoor at or above indoor), ``toggle_floor`` (the 5-minute switch floor), or
        ``other``.
        """
        try:
            ae = self.host.engine
            if ae is None or not ae.natural_vent.active or ae.fan_owner.active:
                return None
            indoor = ae._get_indoor_temp_f()
            if indoor is None or indoor < ae.natural_vent.nat_vent_band_now().on:
                return None
            if getattr(ae, "_fireplace_lock", False):
                return "fireplace"
            if ae.fan_owner.off_hold_active():
                return "fan_off_hold"
            if ae.fan_limits.outdoor_air_blocked():
                return "outdoor_air"
            if getattr(self.host.decide_sync(ae.fan_limits.humid_air_verdict), "blocks", False):
                return "humid_air"
            outdoor = self.host.outdoor_temp
            if outdoor is not None and outdoor >= indoor:
                return "outdoor_warmer"
            if isinstance(ae.fan_owner.rate_limited_until, datetime):
                return "toggle_floor"
            return "other"
        except Exception:  # noqa: BLE001 - a display read
            return None

    def command_fields(self) -> dict[str, Any]:
        """Issue #361: WHF command-only mode status fields."""
        ae = self.host.engine
        return {
            "whf_mode": (
                "disabled"
                if self.host.config.get(CONF_FAN_MODE, "") in _NO_FAN_MODES
                else ("state-feedback" if self.state_feedback() else "command-only")
            ),
            "whf_last_commanded": (
                "on" if self._last_commanded is True else "off" if self._last_commanded is False else None
            ),
            "whf_desired": bool(ae.fan_owner.active) if ae else None,
        }
