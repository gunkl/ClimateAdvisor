"""The whole-house fan's wall remote in the running zone (Issues #486, #519, #1198; docs/fan-remote-spec.md).

Occupant view: press a speed or a timer on the wall remote and Climate Advisor leaves the fan running for as long as you
chose. This part listens to the remote's event entity, combines the packets of one press, waits for the fan to confirm
it and hands the press to the engine as a manual change. It also reads the timer and the speed for the fan's card.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from homeassistant.core import Event, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    CONF_FAN_REMOTE_ENTITY,
    REMOTE_BURST_WINDOW_SECONDS,
    REMOTE_CONFIRM_SECONDS,
    REMOTE_EVENT_MAX_AGE_SECONDS,
    REMOTE_SPEED_SENSOR_OBJECT_ID_HINTS,
    is_availability_recovery,
    is_unavailable_state,
)
from .fan_status import parse_remote_speed_event, parse_remote_timer_event, remote_event_is_echo_of
from .whf_safety_live import check_after_call
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass
class PendingPress:
    """Accumulates a single physical QuietCool remote interaction's speed/timer fields
    (Issue #519) so they flush as ONE decision instead of two — a speed confirmation and a
    timer confirmation from one interaction arrive as separate packets moments apart (see
    docs/remote-capture-protocol.md in gunkl/quietcool-house-fan).

    ``was_running_before`` is snapshotted exactly ONCE, when the burst opens (the first
    speed/timer event of a new interaction) — critically NOT re-read at flush time, since by
    then the fan has typically already turned on and a post-hoc read would answer "yes" for
    nearly every case, including genuine off->on overrides. See
    ``FanRemoteLive._async_flush_burst()`` for how this drives the
    override-vs-comfort-only classification.
    """

    speed: str | None = None
    timer_hours: float | None = None
    has_timer: bool = False
    was_running_before: bool | None = None


class FanRemoteLive(ZonePart):
    """One zone's wall remote. Event loop only; nothing is saved."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self._unsub: Callable[[], None] | None = None
        # Issue #495: last QuietCool RF remote event.* state (== the event's own timestamp)
        # that was actually acted on — dedups a stale unavailable->restore re-announcing an
        # old event as if it were a fresh press. Not persisted: a stale restore right after
        # restart is already covered by ``host.starting_up``.
        self._last_event_ts: str | None = None
        # Issue #519: pending burst accumulator for combining a single physical remote
        # interaction (e.g. speed + timer confirmed as separate packets moments apart) into
        # one decision. None when no burst is pending. Session-only, never persisted.
        self._burst: PendingPress | None = None
        self._burst_cancel: Callable[[], None] | None = None
        # Issue #1198: a flushed press whose fan still reads off waits REMOTE_CONFIRM_SECONDS for the
        # fan to report on before it is recorded as an override. One slot, last press wins.
        self._pending_press: PendingPress | None = None
        self._pending_cancel: Callable[[], None] | None = None
        # Issue #519: resolved sibling ambient-speed sensor entity_id (via entity/device
        # registry, keyed off CONF_FAN_REMOTE_ENTITY). Cached once found; a miss is NEVER
        # cached (the registry can populate asynchronously at startup — see
        # _speed_sensor()).
        self._speed_sensor_id: str | None = None

    # ---- life cycle ----

    async def async_start(self) -> None:
        """Listen to the remote (Issue #486). Optional: without a remote entity there is no subscription.

        See docs/fan-remote-spec.md for the firmware event contract.
        """
        fan_remote_entity = self.host.config.get(CONF_FAN_REMOTE_ENTITY)
        if fan_remote_entity:
            # Issue #1198: seed the last-seen event timestamp from the entity's current state, so a
            # later unavailable -> restored re-announcement of the SAME press is a duplicate even if
            # no event was acted on since this coordinator started (memory-only; never persisted).
            _remote_now = self.host.hass.states.get(fan_remote_entity)
            if _remote_now is not None and not is_unavailable_state(_remote_now.state):
                self._last_event_ts = _remote_now.state
            self._unsub = async_track_state_change_event(
                self.host.hass,
                fan_remote_entity,
                self.host.scoped(self.async_remote_changed),
            )

    def stop(self) -> None:
        self.cancel_burst(reason="shutdown")
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    # ---- a press ----

    @property
    def press_pending(self) -> bool:
        """A press was taken and waits for the fan to report that it runs."""
        return self._pending_press is not None

    @property
    def burst_open(self) -> bool:
        """The packets of one press are still being combined."""
        return self._burst is not None

    async def async_remote_changed(self, event: Event) -> None:
        """Handle a QuietCool RF wall remote event (Issue #486, extended by Issue #519).

        `event` is a state-changed event for the configured ``fan_remote_entity`` (an
        HA ``event.*`` entity — each remote press fires as a state change to a new
        timestamp, with the decoded command in ``attributes['event_type']``). See
        docs/fan-remote-spec.md for the firmware contract
        (gunkl/quietcool-house-fan).

        Issue #519: timer AND speed tokens are now both acted on (previously only timer);
        `on` is only meaningful as context within an already-open burst (a bare `on` with
        nothing else pending is NOT actionable on its own — physical fan-entity detection
        already covers plain on/off, see fan-remote-spec.md); `off` cancels any pending
        burst outright. Speed/timer events accumulate into a short-lived burst
        (`_arm_burst`/`_async_flush_burst`) instead of triggering
        `fan_owner.handle_fan_manual_override()` directly, so a single physical interaction that
        touches both fields (common — see docs/remote-capture-protocol.md) produces ONE
        decision, not two.
        """
        new_state = event.data.get("new_state")
        if not new_state or is_unavailable_state(new_state.state):
            return

        # Issue #1198: remember the timestamp of EVERY event this listener sees (acted on or not:
        # suppressed by startup coalescing or the echo guard, off, bare on, unknown tokens), so
        # the same timestamp re-announced later is always recognised as a duplicate. Recording only
        # acted-on events let a stale restore after an ESPHome reconnect through as a new press.
        previous_event_ts = self._last_event_ts
        self._last_event_ts = new_state.state

        # Issue #495: dedup on the event's own timestamp (the entity's `state` field IS the
        # firmware event timestamp — confirmed via live history: e.g. state=
        # "2026-07-13T03:48:40.960+00:00"). The QuietCool event.* entity flaps to
        # `unavailable` at arbitrary times (observed independent of restart — 08:13, 08:46,
        # 16:58, 17:40, 18:03, 19:05 in one day) and restores its STALE last event_type with
        # the SAME timestamp. Without this guard, that restore is processed as a fresh press:
        # confirmed live — a phantom 2h override (`fan_manual_override
        # {remote_timer_hours: 2.0}`) fired at 16:58:02 with zero user action, exactly when
        # the entity restored to its stale timer_2h (frozen since 06:41). This generalizes
        # Issue #491's restart-only stale-event guard to every unavailable->restore flap.
        if new_state.state == previous_event_ts:
            if is_availability_recovery(event.data.get("old_state")):
                # Issue #1198: the device reconnected and re-announced its last press.
                _LOGGER.info(
                    "Fan remote event ignored: re-announced after reconnect (ts=%s, event_type=%s)",
                    new_state.state,
                    new_state.attributes.get("event_type"),
                )
            else:
                _LOGGER.debug(
                    "Fan RF remote event ignored — already seen this event (ts=%s, repeat state write)",
                    new_state.state,
                )
            return

        # Issue #1198: a timestamp we have not seen but that is old is still a re-announcement (the
        # first one after a restart where the entity was unavailable, so nothing could be seeded).
        # A real press is stamped when the device's event reaches HA, seconds at most before now.
        event_age_s = self._event_age_seconds(new_state.state)
        if event_age_s is not None and event_age_s > REMOTE_EVENT_MAX_AGE_SECONDS:
            _LOGGER.info(
                "Fan remote event ignored: stale event time, restored on reconnect"
                " (age=%.0fs max=%.0fs ts=%s event_type=%s)",
                event_age_s,
                REMOTE_EVENT_MAX_AGE_SECONDS,
                new_state.state,
                new_state.attributes.get("event_type"),
            )
            return

        event_type = new_state.attributes.get("event_type")

        # Issue #491: suppress during startup coalescing — the QuietCool remote's event.*
        # entity can re-announce its last retained event_type (a stale timer press) while
        # HA is still settling right after restart, indistinguishable from a fresh press.
        if self.host.starting_up(f"fan remote event_type={event_type}"):
            return

        # Issue #567: echo guard — the QuietCool device transmits AND receives on the same
        # RF channel (see fan-remote-spec.md), so a CA-issued fan command can be heard back
        # by this same receive-side entity and misread as a fresh manual press. Mirrors the
        # existing echo guard in fan.async_entity_changed() (see the sibling-site list at
        # fan.is_recent_command()'s definition) — event.context matching isn't available
        # here since CA never calls a service on this receive-only entity.
        if self.host.fan.is_recent_command(threshold_seconds=30.0):
            # Issue #1215: type-aware. An echo is the same kind of event as the command it echoes; a timer / speed /
            # on press after CA's turn_off is the occupant (15:07: timer_1h, 22 s after CA's stop, was dropped and
            # he got the 180 minute default instead of one hour).
            _direction = self.host.engine.fan_owner.last_whf_command_direction(30.0)
            if remote_event_is_echo_of(_direction, event_type):
                _LOGGER.debug(
                    "Fan RF remote event ignored — recent CA-issued fan command (echo guard), event_type=%s"
                    " ca_command=%s",
                    event_type,
                    _direction,
                )
                return
            _LOGGER.info(
                "Fan RF remote event processed: cannot be an echo of CA's last command event_type=%s ca_command=%s",
                event_type,
                _direction,
            )

        # Issue #1215: a remote event that is not an echo is the occupant at the fan (see
        # fan_owner.note_occupant_fan_action).
        self.host.engine.fan_owner.note_occupant_fan_action()
        is_timer, hours = parse_remote_timer_event(event_type)
        speed = parse_remote_speed_event(event_type)

        if is_timer or speed is not None:
            is_new_burst = self._burst is None
            burst = self._burst or PendingPress()
            if is_new_burst:
                # Snapshot "was it already running" exactly once, right now, before
                # anything in THIS interaction has had a chance to change the fan's state —
                # Part 2's override-vs-comfort decision needs the PRE-interaction state, not
                # a later re-read (see _async_flush_burst()'s docstring for why).
                physical_on = self.host.fan.physical_state()
                burst.was_running_before = physical_on if physical_on is not None else self.host.engine.fan_owner.active
            if speed is not None:
                burst.speed = speed
            if is_timer:
                burst.timer_hours = hours
                burst.has_timer = True
            self._burst = burst
            self._arm_burst()
            _LOGGER.info(
                "Fan remote burst %s: speed=%s timer_hours=%s was_running_before=%s",
                "started" if is_new_burst else "extended",
                burst.speed,
                burst.timer_hours,
                burst.was_running_before,
            )
        elif event_type == "off":
            self.cancel_burst()  # supersedes any not-yet-applied override intent
        # else: unknown/ignored token, or a bare "on" with no open burst — unchanged behavior.

    def _event_age_seconds(self, timestamp: str) -> float | None:
        """Age of a remote event's state time (HA's receive time of the press) vs now, or None (Issue #1198).

        Never raises: an unparseable or timezone-mismatched value degrades to None, which the caller
        treats as "cannot judge" (the event is then processed as before).
        """
        try:
            stamp = dt_util.parse_datetime(timestamp)
            if not isinstance(stamp, datetime):
                return None
            return float((dt_util.now() - stamp).total_seconds())
        except Exception:
            return None

    def _arm_burst(self) -> None:
        """(Re-)arm the burst-combining window (Issue #519).

        Cancels any in-flight timer and starts a fresh one — called on every new
        speed/timer event within an open burst, so the window extends (rather than
        flushing twice) as long as related events keep arriving.
        """
        if self._burst_cancel is not None:
            self._burst_cancel()

        @callback
        def _burst_window_elapsed(_now: Any) -> None:
            self._burst_cancel = None
            self.host.hass.async_create_task(self._async_flush_burst())

        self._burst_cancel = self.host.call_later(
            REMOTE_BURST_WINDOW_SECONDS, self.host.scoped_sync(_burst_window_elapsed)
        )

    def cancel_burst(self, reason: str = "off received") -> None:
        """Cancel any pending fan-remote burst without flushing it (Issue #519).

        Called when `off` arrives — turning the fan off supersedes any not-yet-applied
        override/comfort intent from a burst still being combined — and from
        async_shutdown() (Issue #1102), so the burst timer cannot fire on a dead instance.
        """
        burst_cancel = self._burst_cancel
        if burst_cancel is not None:
            burst_cancel()
            self._burst_cancel = None
        if self._burst is not None:
            _LOGGER.info("Fan remote burst cancelled — %s", reason)
            self._burst = None
        # Issue #1198: a press still waiting for the fan to confirm is superseded the same way.
        confirm_cancel = self._pending_cancel
        if confirm_cancel is not None:
            confirm_cancel()
            self._pending_cancel = None
        if self._pending_press is not None:
            _LOGGER.info("Fan remote press awaiting confirmation cancelled — %s", reason)
            self._pending_press = None

    @check_after_call("rf_burst")
    async def _async_flush_burst(self) -> None:
        """Apply the accumulated burst's decision once the combining window elapses (Issue #519).

        Classification (see Part 2 of the #519 design):
        1. A timer selection (with or without speed) is ALWAYS an override — an explicit
           timer press is always manual intent, matching the pre-#519 behavior exactly.
        2. A bare speed press (no timer) is an override only if the fan was NOT already
           running before this interaction started (``was_running_before``, snapshotted at
           burst-open time in ``async_remote_changed`` — see that snapshot's own
           comment for why it must NOT be re-read here at flush time: by now the fan has
           typically already turned on, which would make a fresh read say "yes" for nearly
           every case, including genuine off->on overrides, silently misclassifying them as
           comfort-only). If the fan was already running, this is a comfort-only speed
           adjustment — record it via ``fan_owner.handle_fan_speed_observed()`` without arming an
           override/grace/HVAC-suppression.
        """
        burst = self._burst
        self._burst = None
        self._burst_cancel = None
        if burst is None:
            return

        if burst.has_timer:
            is_override = True
            reason = "timer selected"
        elif burst.speed is not None:
            is_override = not bool(burst.was_running_before)
            reason = (
                "fan was off/unknown before this press" if is_override else "fan already running, speed-only change"
            )
        else:
            return  # nothing actionable accumulated (shouldn't normally happen)

        _LOGGER.info(
            "Fan remote burst flushed: outcome=%s speed=%s timer_hours=%s has_timer=%s was_running_before=%s reason=%s",
            "override" if is_override else "comfort-only",
            burst.speed,
            burst.timer_hours,
            burst.has_timer,
            burst.was_running_before,
            reason,
        )
        if is_override:
            # Issue #1198 ground-truth gate: a press the fan does not act on is not a manual override.
            # False only when state feedback exists and the fan reads off; None (command-only install,
            # unavailable entity) cannot be checked and keeps the pre-#1198 behaviour of trusting the press.
            if self.host.fan.physical_state() is False:
                self._defer_press(burst)
                return
            self.apply_press(burst)
        else:
            # Not an override means no timer and a speed was accumulated (see the classification above).
            self.host.engine.fan_owner.handle_fan_speed_observed(cast(str, burst.speed), is_remote_event=True)
        await self.host.request_refresh()

    def apply_press(self, burst: PendingPress) -> None:
        """Record a flushed remote press as a manual fan override (the pre-#1198 flush body)."""
        duration_seconds = burst.timer_hours * 3600 if burst.timer_hours is not None else None
        self.host.decide_sync(
            self.host.engine.fan_owner.handle_fan_manual_override,
            fan_before="?",
            fan_after="on",
            duration_override=duration_seconds,
            remote_timer_hours=burst.timer_hours if burst.has_timer else None,
            remote_speed=burst.speed,
            is_remote_event=True,
        )

    def _defer_press(self, burst: PendingPress) -> None:
        """Hold a press the fan has not yet confirmed; re-check after REMOTE_CONFIRM_SECONDS (Issue #1198).

        The burst flushes ~1.5 s after the last packet, but a real fan's state entity can lag the RF
        command by several seconds, so a single check at flush time would drop genuine presses.
        """
        if self._pending_cancel is not None:
            self._pending_cancel()  # a newer press replaces the pending one (last wins)
        self._pending_press = burst
        _LOGGER.info(
            "Fan remote press awaiting fan confirmation: fan reads off, giving up in %.0fs (timer_hours=%s speed=%s)",
            REMOTE_CONFIRM_SECONDS,
            burst.timer_hours,
            burst.speed,
        )

        @callback
        def _confirm_window_elapsed(_now: Any) -> None:
            self._pending_cancel = None
            pending = self._pending_press
            if pending is not None:
                self.host.spawn(self._async_confirm_press(pending))

        self._pending_cancel = self.host.call_later(
            REMOTE_CONFIRM_SECONDS, self.host.scoped_sync(_confirm_window_elapsed)
        )

    def take_pending_press(self) -> PendingPress | None:
        """Claim the press awaiting fan confirmation (cancelling its give-up timer), or None (Issue #1198)."""
        burst = self._pending_press
        confirm_cancel = self._pending_cancel
        if confirm_cancel is not None:
            confirm_cancel()
            self._pending_cancel = None
        self._pending_press = None
        return burst

    @check_after_call("rf_burst")
    async def _async_confirm_press(self, burst: PendingPress | None) -> None:
        """Decide a deferred remote press once the fan has had time to report (Issue #1198)."""
        if burst is None or burst is not self._pending_press:
            return  # superseded, cancelled, or already applied by the fan listener
        self._pending_press = None
        if self.host.fan.physical_state() is False:
            engine = self.host.engine
            if engine.fan_owner.override_active or engine._grace_active:
                outcome = (
                    "the press itself recorded nothing, but a fan override/grace is already active from another"
                    f" source (fan_override_active={engine.fan_owner.override_active}"
                    f" grace_active={engine._grace_active})"
                )
            else:
                outcome = "no override, grace or HVAC suppression recorded"
            _LOGGER.warning(
                "Fan remote press not confirmed by the fan: %s"
                " (fan still reads off %.0fs after the press, timer_hours=%s speed=%s)",
                outcome,
                REMOTE_CONFIRM_SECONDS,
                burst.timer_hours,
                burst.speed,
            )
            return
        _LOGGER.info("Fan remote press confirmed by the fan: recording override")
        self.apply_press(burst)
        await self.host.request_refresh()

    # ---- the timer and the speed ----

    def _speed_sensor(self) -> str | None:
        """Resolve the sibling ambient-speed `text_sensor` on the same ESPHome device as
        `fan_remote_entity`, via HA's entity/device registry (Issue #519).

        No new user-facing config: keyed entirely off the already-configured
        `CONF_FAN_REMOTE_ENTITY`. Caches the resolved entity_id once found (registry
        relationships don't change during a running session); NEVER caches a negative
        result — HA's entity/device registry can populate asynchronously at startup, so a
        too-early miss must self-correct on a later call rather than permanently disabling
        the feature for the rest of the session.

        Returns None if `fan_remote_entity` is unset, unregistered, has no device, or no
        sibling `sensor.*` entity matches `REMOTE_SPEED_SENSOR_OBJECT_ID_HINTS` — in every
        case, the caller (`speed`) degrades to "speed unknown," which IS
        the auto-detect + fallback mechanism for installs without the new firmware feature.
        """
        if self._speed_sensor_id is not None:
            return self._speed_sensor_id
        remote_entity_id = self.host.config.get(CONF_FAN_REMOTE_ENTITY)
        if not remote_entity_id:
            return None
        ent_reg = er.async_get(self.host.hass)
        entry = ent_reg.async_get(remote_entity_id)
        if entry is None or entry.device_id is None:
            return None
        for sibling in er.async_entries_for_device(ent_reg, entry.device_id, include_disabled_entities=False):
            if sibling.domain != "sensor":
                continue
            object_id = sibling.entity_id.split(".", 1)[-1]
            if any(hint in object_id for hint in REMOTE_SPEED_SENSOR_OBJECT_ID_HINTS):
                _LOGGER.info("Fan remote ambient speed sensor discovered: %s", sibling.entity_id)
                self._speed_sensor_id = sibling.entity_id
                return sibling.entity_id
        return None

    def speed(self) -> str | None:
        """Live, stateless read of the ambient current-speed sensor (Issue #519).

        Mirrors the existing `_get_thermostat_capabilities()` precedent (automation.py): a
        fresh capability/value read every call, degrading to None on anything missing —
        NOT an accumulated "have we ever seen a speed event" persisted boolean. This
        live-read-degrades-to-None behavior IS the auto-detect + fallback mechanism: no
        sibling sensor (older/un-updated firmware) or an unknown/unavailable state both
        resolve to None, identical to today's behavior for installs without this feature.
        """
        entity_id = self._speed_sensor()
        if not entity_id:
            return None
        state = self.host.hass.states.get(entity_id)
        if state is None or is_unavailable_state(state.state):
            return None
        return state.state

    def running_timer(self) -> tuple[float, float] | None:
        """Read the QuietCool RF remote's live re-announced timer state at restart (Issue #677).

        The clean-slate restart policy (#282/#327) never persists CA's own
        ``fan_owner.remote_timer_hours``/``_grace_active``/``fan_owner.timer_boundary_settle_until`` —
        deliberately unchanged here, this reads nothing new into ``climate_advisor_state.json``.
        (Issue #1045 adds a second, independent provenance source for a manual turn-on with NO
        RF timer token: the engine's persisted ``fan_manual_override`` grace end time — see
        ``fan_owner._stash_fan_manual_override_rearm``. A live RF token still wins.)
        But the ``fan_remote_entity`` (the same ``event.*`` entity ``async_remote_changed()``
        listens to) independently re-announces its last retained ``event_type`` as the ESPHome
        device reconnects after restart (see docs/fan-remote-spec.md § Restart Behavior, already
        relied on by Issue #491's startup-coalescing suppression). This is a LIVE read of that
        re-announcement — the same category of live-entity read ``_do_startup_coalesce()``
        already performs for the thermostat mode/fan mode — not new persisted state.

        Without this, when the physical hardware timer naturally shuts the fan off hours after
        a restart wiped CA's in-memory timer bookkeeping, ``fan_owner.on_fan_turned_off()`` starts a fresh
        3-hour "manual" grace period with no memory this was expected, blocking nat-vent
        reactivation for hours despite favorable outdoor air (Issue #677).

        Returns ``(remaining_seconds, token_hours)`` if a genuine, still-unexpired timer token
        is currently retained by the entity, else ``None`` — mirrors ``speed()``'s
        "returns None on anything not applicable" convention. Never raises: any parse failure or
        missing data degrades to None rather than affecting startup.
        """
        try:
            remote_entity_id = self.host.config.get(CONF_FAN_REMOTE_ENTITY)
            if not remote_entity_id:
                return None
            state = self.host.hass.states.get(remote_entity_id)
            if state is None or is_unavailable_state(state.state):
                _LOGGER.debug(
                    "RF timer provenance: fan_remote_entity %s unavailable at startup — nothing to resume",
                    remote_entity_id,
                )
                return None
            event_type = state.attributes.get("event_type")
            is_timer, token_hours = parse_remote_timer_event(event_type)
            if not is_timer or token_hours is None:
                # Not a timer token, or `timer_none` (no fixed duration to resume from) —
                # both degrade to "nothing to resume", matching parse_remote_timer_event()'s
                # own contract.
                _LOGGER.debug(
                    "RF timer provenance: event_type=%s is not a resumable timer token — nothing to resume",
                    event_type,
                )
                return None
            press_time = dt_util.parse_datetime(state.state)
            if press_time is None:
                _LOGGER.debug("RF timer provenance: could not parse press timestamp %r", state.state)
                return None
            expires_at = press_time + timedelta(hours=token_hours)
            now = dt_util.now()
            if now >= expires_at:
                # The timer's own natural end already passed — this is what makes a long
                # power outage self-resolving; no separate TTL constant needed.
                _LOGGER.info(
                    "RF timer provenance: %sh timer pressed at %s already expired before restart — nothing to resume",
                    token_hours,
                    state.state,
                )
                return None
            remaining_seconds = (expires_at - now).total_seconds()
            _LOGGER.info(
                "RF timer provenance: live re-announced %sh timer still has %.0fs remaining at"
                " restart — will re-arm on reconcile if fan is still physically running",
                token_hours,
                remaining_seconds,
            )
            return remaining_seconds, token_hours
        except Exception:
            _LOGGER.debug(
                "RF timer provenance read failed — treating as no active timer",
                exc_info=True,
            )
            return None

    def status_fields(self) -> dict[str, Any]:
        """Return the QuietCool RF remote's timer/speed status-display fields (Issue #519).

        Single source of truth for `fan_remote_timer_hours`/`fan_remote_timer_ends`/
        `fan_remote_speed` — extracted so `_async_update_data_impl()` (the real path
        `coordinator.data` and the dashboard actually read) and `debug.state()` (debug
        endpoint + diagnostics download only) can't drift apart, following the exact
        precedent `target_band.nat_vent_cycling_band()` set for this same class of bug
        (Issue #400/#402: fix one duplicate implementation, miss the sibling). Before this
        extraction, these fields existed only inside `debug.state()` and never reached
        `coordinator.data` at all, so the dashboard's WHF card never showed a remote speed
        (Issue #524).
        """
        ae = self.host.engine
        return {
            # Issue #486: QuietCool RF remote timer selection, for status-card display only.
            "fan_remote_timer_hours": ae.fan_owner.remote_timer_hours,
            "fan_remote_timer_ends": (ae._grace_end_time if ae.fan_owner.remote_timer_hours is not None else None),
            # Issue #519: live ambient speed read wins (always current); falls back to the
            # engine's last press-derived value so the card isn't blank between beacons on
            # installs where the ambient sensor isn't discoverable (older firmware).
            "fan_remote_speed": self.speed() or ae.fan_owner.remote_speed,
        }
