"""When the fan may not run: humid outdoor air, outdoor air the household calls unsuitable, no indoor reading.

Every fan start asks here first; a refusal is reported once per spell. A session Climate Advisor started is ended when
the household's "Outdoor air not suitable" entity turns on, or once the indoor temperature has been unreadable for too
long (the owner is told first). A fan the occupant started is never touched.
Spec: ``docs/08-COMPUTATION-REFERENCE.md``.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from homeassistant.util import dt as dt_util

from . import i18n
from .confirmed_transition import is_confirmed as _is_transition_confirmed
from .confirmed_transition import resolve_candidate_since as _resolve_candidate_since
from .const import (
    CONF_FAN_MODE,
    CONF_OUTDOOR_AIR_BLOCK_ENTITY,
    FAN_MODE_DISABLED,
    FAN_MODE_WHOLE_HOUSE,
    INDOOR_BLIND_EPISODE_GAP_S,
    INDOOR_BLIND_FAN_STOP_S,
    INDOOR_BLIND_PUSH_DEBOUNCE_S,
)
from .engine_inputs import EngineFacts
from .engine_part import EngineHost, EnginePart
from .fan_owner import (
    FanCommandResult,
    FanOwner,
    _fan_device_label,
    _fan_transition_text,
)
from .humidity_facts import (
    HUMID_AIR_REASON_CEILING,
    HumidAirVerdict,
    fmt_dp_log,
    humid_air_ceiling_from_config,
    humid_air_verdict_from_facts,
)
from .nat_vent_gate import fan_available_for_nat_vent
from .natural_ventilation import NaturalVentilation
from .record_text import _R
from .time_utils import instant_after, seconds_since
from .window_cooling import WindowCooling

if TYPE_CHECKING:
    from .automation import AutomationEngine

_LOGGER = logging.getLogger(__name__)


class FanLimitsHost(EngineHost):
    """What these limits may ask of the engine besides."""

    @property
    def emit_event(self) -> Any | None:
        return self._engine._emit_event_callback

    def facts(self, now: datetime) -> EngineFacts:
        return self._engine._facts(now)

    @property
    def fan(self) -> FanOwner:
        return self._engine.fan_owner

    def indoor_temp_f(self) -> float | None:
        return self._engine._get_indoor_temp_f()

    @property
    def last_outdoor_temp(self) -> float | None:
        return getattr(self._engine, "_last_outdoor_temp", None)

    @property
    def natural_vent(self) -> NaturalVentilation:
        return self._engine.natural_vent

    async def notify(self, message: str | i18n.Msg, title: str | i18n.Msg, notification_type: str) -> None:
        await self._engine._notify(message, title, notification_type)

    @property
    def request_refresh(self) -> Any | None:
        return self._engine._request_refresh_callback

    @property
    def window_cooling(self) -> WindowCooling:
        return self._engine.window_cooling


class FanLimits(EnginePart):
    """What keeps the fan from starting, and what ends a session because of the air or a missing reading."""

    host: FanLimitsHost

    def __init__(self, engine: AutomationEngine) -> None:
        super().__init__(engine)
        self.host = FanLimitsHost(engine)
        # Issue #1037: blind-fan episode (indoor temperature unreadable while a CA-owned
        # fan session runs). Keyed on the OUTAGE, not the session: cleared only when indoor
        # reads again (note_indoor_available) or when the episode goes stale
        # (INDOOR_BLIND_EPISODE_GAP_S without an evaluation), so a second session inside one
        # outage neither re-alerts nor restarts the 30-minute clock. Not persisted across
        # restarts (matches natural_vent._nat_vent_exit_candidate_since / natural_vent.outdoor_exit_time):
        # fan_owner.reconcile already ends a blind WHF session within ~5 minutes of a
        # restart because the nat-vent gate fails closed on indoor None.
        self._indoor_blind_since: datetime | None = None
        self._indoor_blind_last_seen: datetime | None = None
        self._indoor_blind_session: str | None = None
        self._indoor_blind_alerted: bool = False
        self._indoor_blind_alert_pushed: bool = False  # the episode's alert push actually went out (not debounced)
        self._indoor_blind_last_alert_push: datetime | None = None  # push debounce clock; survives episodes
        self._indoor_blind_stopped: bool = False
        self._indoor_blind_stop_deferred_logged: bool = False
        # Issue #1691 (#1507 H1): a humid-air start refusal was reported (Activity row + INFO line) for the current
        # humid spell; cleared when a start decision finds the air no longer humid, so one spell = one row.
        self._humid_skip_reported: bool = False
        # Issue #1867: a fan start refused because the "Outdoor air not suitable" entity is on was reported (INFO
        # line) for the current spell; cleared by ``note_outdoor_air_clear`` when the entity turns off.
        self._outdoor_air_skip_reported: bool = False

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        """The zone's facts for one call into this part (``engine_inputs.decide`` asks the object it calls)."""
        return self.host.decision_facts(facts)

    # ------------------------------------------------------------------
    # Issue #1691 (#1507 H1): the humid-air guard on every fan start
    # ------------------------------------------------------------------

    def humid_air_verdict(self, now: datetime | None = None) -> HumidAirVerdict:
        """The humid-air guard's answer right now (pure read): the facts' dew points and latches, the option."""
        return humid_air_verdict_from_facts(
            self.host.facts(now if now is not None else dt_util.now()), humid_air_ceiling_from_config(self.host.config)
        )

    def humid_air_status_verdict(self, now: datetime | None = None) -> HumidAirVerdict | None:
        """The verdict for the Status line (Issue #1691, review A4/B5, W2A-C N1): only while the guard would refuse a
        fan start that could happen, i.e. a fan exists for ventilation. The day type does not matter: natural
        ventilation is also asked on heating days (a house warmer than its floor may vent), so the line shows
        whenever the verdict blocks on an install with a fan. None otherwise, so the page never claims a fan was
        refused on a fan-less install."""
        if not fan_available_for_nat_vent(str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))):
            return None
        verdict = self.humid_air_verdict(now)
        return verdict if verdict.blocks else None

    def note_humid_spell_over(self) -> None:
        """The coordinator's 5-minute dew-point tick found no H1 latch on: the humid spell is over, so the next
        refused fan start writes its Activity row again (one row per spell). The one reset site (review B1): it runs
        on the same tick as the latch, whether or not any start decision ran (windows shut all day)."""
        self._humid_skip_reported = False

    def humid_air_blocks_fan_start(self, *, starter: str) -> bool:
        """The humid-air guard for the fan starts outside the nat-vent start chain (Issue #1691): the economizer,
        the mid-session cycling-on and the whole-house-fan min-runtime cycle. True = do not start the fan now
        (reported once per humid spell); unknown humidity or the guard Off = False (today's behaviour)."""
        verdict = self.humid_air_verdict()
        if not verdict.blocks:
            return False
        self.report_humid_air_skip(
            verdict.reason, verdict.indoor_dp_f, verdict.outdoor_dp_f, verdict.ceiling_f, starter
        )
        return True

    def report_humid_air_skip(
        self,
        reason: str | None,
        indoor_dp_f: float | None,
        outdoor_dp_f: float | None,
        ceiling_f: float | None,
        starter: str,
    ) -> None:
        """INFO line and ``nat_vent_humid_skip`` Activity row once per humid spell; DEBUG on the repeats."""
        indoor_s, outdoor_s = fmt_dp_log(indoor_dp_f), fmt_dp_log(outdoor_dp_f)
        ceiling_s = f"{ceiling_f:.1f}" if ceiling_f is not None else "off"
        if self._humid_skip_reported:
            _LOGGER.debug(
                "Fan start skipped (still humid): starter=%s reason=%s outdoor_dew_point_f=%s indoor_dew_point_f=%s",
                starter,
                reason,
                outdoor_s,
                indoor_s,
            )
            return
        self._humid_skip_reported = True
        _LOGGER.info(
            "Fan start skipped: humid outdoor air (%s) starter=%s outdoor_dew_point_f=%s indoor_dew_point_f=%s"
            " ceiling_f=%s -- the fan is not started",
            "at or above the ceiling" if reason == HUMID_AIR_REASON_CEILING else "wetter than the house",
            starter,
            outdoor_s,
            indoor_s,
            ceiling_s,
        )
        if self.host.emit_event:
            self.host.emit_event(
                "nat_vent_humid_skip",
                {
                    "reason": reason,
                    "outdoor_dew_point": round(outdoor_dp_f, 1) if outdoor_dp_f is not None else None,
                    "indoor_dew_point": round(indoor_dp_f, 1) if indoor_dp_f is not None else None,
                    "ceiling": round(ceiling_f, 1) if ceiling_f is not None else None,
                    "starter": starter,
                    "fan_device": _fan_device_label(self.host.config),
                },
            )

    # ------------------------------------------------------------------
    # Issue #1867: the user's "Outdoor air not suitable" entity
    # ------------------------------------------------------------------

    def outdoor_air_entity(self) -> str | None:
        """The zone's "Outdoor air not suitable" entity (Issue #1867), or None when the setting is not used."""
        entity = self.host.config.get(CONF_OUTDOOR_AIR_BLOCK_ENTITY)
        return entity if isinstance(entity, str) and entity else None

    def outdoor_air_blocked(self) -> bool:
        """Whether the "Outdoor air not suitable" entity reads on right now (Issue #1867, pure read).

        Only the state ``on`` blocks. Unset, off, unavailable, unknown or a missing entity read as not blocking
        (owner decision: an unreadable entity never blocks; entity health reports it). Never raises."""
        entity = self.outdoor_air_entity()
        if entity is None:
            return False
        try:
            state = self.host.hass.states.get(entity)
        except Exception:  # noqa: BLE001 - a state read never breaks a decision; unreadable = not blocking
            return False
        return getattr(state, "state", None) == "on"

    def outdoor_air_status(self) -> dict[str, bool] | None:
        """The Status line's facts while the entity blocks (Issue #1867): ``{"fan": ...}`` (a fan exists for
        ventilation, so the line also says no fan was started), None while it does not block."""
        if not self.outdoor_air_blocked():
            return None
        return {"fan": fan_available_for_nat_vent(str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)))}

    def note_outdoor_air_clear(self) -> None:
        """The entity turned off (Issue #1867): the next refused fan start is logged at INFO again."""
        self._outdoor_air_skip_reported = False

    def outdoor_air_blocks_fan_start(self, *, starter: str) -> bool:
        """Issue #1867: the "Outdoor air not suitable" guard for the fan starts outside the nat-vent start chain (the
        economizer, the mid-session cycling-on and the whole-house-fan min-runtime cycle), next to the humid-air
        guard. True = do not start now (INFO once per spell, DEBUG on repeats)."""
        if not self.outdoor_air_blocked():
            return False
        self.report_outdoor_air_skip(starter)
        return True

    def report_outdoor_air_skip(self, starter: str) -> None:
        """INFO once per "outdoor air not suitable" spell, DEBUG on the repeats (Issue #1867)."""
        if self._outdoor_air_skip_reported:
            _LOGGER.debug("Fan start skipped (outdoor air still not suitable): starter=%s", starter)
            return
        self._outdoor_air_skip_reported = True
        _LOGGER.info(
            "Fan start skipped: outdoor air not suitable starter=%s fan_mode=%s -- the fan is not started",
            starter,
            self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
        )

    async def stop_fan_for_outdoor_air(self) -> bool:
        """The "Outdoor air not suitable" entity is on: end the fan or window-cooling session Climate Advisor started
        (Issue #1867). True when one was running.

        Owner decision: a nat-vent session (whole-house fan or blower), an economizer session (with or without a fan)
        and a whole-house-fan min-runtime cycle are Climate Advisor's own and are stopped through their own exits
        (``natural_vent.exit_nat_vent``: an open window then pauses HVAC, rule 3). A fan the occupant started (an
        override) is never touched. A blower min-runtime cycle runs with the windows shut and only recirculates indoor
        air, so it is left alone (the same scope as the humid-air guard). Idempotent: nothing running, nothing done.
        """
        reason = _R("reason_outdoor_air_fan_stop")
        if self.host.fan.override_active:
            _LOGGER.info("Outdoor air not suitable: the occupant's fan is left alone (override active)")
            return False
        if self.host.natural_vent.active:
            _LOGGER.info("Outdoor air not suitable: ending Climate Advisor's ventilation session")
            await self.host.natural_vent.exit_nat_vent(reason=reason)
            return True
        if self.host.window_cooling.session_active:
            _LOGGER.info("Outdoor air not suitable: ending Climate Advisor's window-cooling session")
            outdoor = self.host.last_outdoor_temp  # for the exit's log line only
            await self.host.window_cooling.end(float(outdoor) if outdoor is not None else 0.0, reason=reason)
            return True
        if (
            self.host.fan.active
            and self.host.fan.min_runtime_active
            and self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_WHOLE_HOUSE
        ):
            _LOGGER.info("Outdoor air not suitable: stopping Climate Advisor's whole-house fan cycle")
            await self.host.fan.deactivate(reason=reason)
            return True
        return False

    def fan_start_blind(self) -> bool:
        """True when Climate Advisor cannot read the indoor temperature, so it must not START a fan (Issue #1370, P5).

        The one definition behind ``fan_owner.activate()``'s start refusal. The promise stamps each command with the
        coordinator's ``readings.indoor_temp()``; both resolve through ``resolve_indoor_temp_f()``, so they cannot
        disagree.
        """
        return self.host.indoor_temp_f() is None

    # ------------------------------------------------------------------
    # Blind-fan safety (Issue #1037)
    # ------------------------------------------------------------------
    # Occupant experience: if the indoor temperature becomes unreadable overnight while a
    # ventilation fan is running, every indoor-dependent exit (comfort floor, away ceiling,
    # outdoor-rise) goes blind and the fan keeps pulling cold air in until the sensor
    # returns. The owner is told once, and a CA-owned nat-vent session is ended after
    # INDOOR_BLIND_FAN_STOP_S. Manual / RF-remote overrides are alert-only (revealed
    # preference); economizer fans are alert-only (known limit, #1042).
    # Known limit: this runs from the thermostatic backstop, which is armed only for
    # CA-activated fans — a manual/RF-timer fan with no CA session behind it has no
    # backstop, so it is not covered.

    def _indoor_blind_session_kind(self) -> str | None:
        """Which fan session (if any) is exposed to an indoor outage right now.

        ``"nat_vent"`` (CA-owned; will be stopped), ``"override"`` (manual/RF — alert only),
        ``"economizer"`` (alert only) or None. A min-runtime-only cycle is deliberately None:
        it is indoor-independent by design (desired_state.py), so an outage changes nothing
        about it and stopping it would break the configured circulation.
        """
        if self.host.natural_vent.active:
            return "override" if self.host.fan.override_active else "nat_vent"
        if self.host.fan.active:
            if self.host.fan.override_active:
                return "override"
            if self.host.window_cooling.session_active:
                return "economizer"
        return None

    def _reset_indoor_blind_episode(self) -> None:
        """Clear every blind-episode field (episode ended or went stale).

        ``_indoor_blind_last_alert_push`` is deliberately NOT cleared: it is the push debounce
        clock and must survive episodes, or a flapping sensor would re-alert every cycle.
        """
        self._indoor_blind_since = None
        self._indoor_blind_last_seen = None
        self._indoor_blind_session = None
        self._indoor_blind_alerted = False
        self._indoor_blind_alert_pushed = False
        self._indoor_blind_stopped = False
        self._indoor_blind_stop_deferred_logged = False

    @property
    def indoor_blind_info(self) -> dict[str, Any] | None:
        """The one authoritative read of an active blind episode for display (Issue #1037).

        None unless an alerted episode is live with a fan session still running. ``stop_at`` is
        None for alert-only sessions (override/economizer). The coordinator's Fan-card suffix
        reads this directly rather than recomputing a deadline (Issues #625/#860/#677: one
        number, one owner).
        """
        since = self._indoor_blind_since
        last_seen = self._indoor_blind_last_seen
        if since is None or last_seen is None or not self._indoor_blind_alerted or self._indoor_blind_stopped:
            return None
        if self._indoor_blind_session_kind() is None:
            return None
        if seconds_since(last_seen, now=dt_util.now()) > INDOOR_BLIND_EPISODE_GAP_S:
            return None  # stale episode — nothing is evaluating it any more
        will_stop = self._indoor_blind_session == "nat_vent"
        return {
            "since": since,
            "session": self._indoor_blind_session,
            # Issue #1244: a true (UTC) instant, the same one indoor_blind_check() stops at (#1199 rule).
            "stop_at": instant_after(INDOOR_BLIND_FAN_STOP_S, now=since) if will_stop else None,
        }

    def _request_indoor_blind_refresh(self) -> None:
        """Refresh coordinator data so the Fan-card suffix reflects a blind-fan transition now
        instead of at the next 30-minute poll (the same reason _request_refresh_callback
        exists, Issue #290 Fix 1). Event emission stays at each call site, as elsewhere."""
        if self.host.request_refresh:
            self.host.request_refresh()

    def _notify_indoor_blind(self, title: str | i18n.Msg, message: str | i18n.Msg) -> None:
        """Fire-and-forget owner push (task, so a notify failure can never kill the backstop chain)."""

        async def _send() -> None:
            try:
                await self.host.notify(message, title, "indoor_blind_fan")
            except Exception:
                _LOGGER.warning("Blind-fan notification failed: title=%s", i18n.render_en(title), exc_info=True)

        self.host.hass.async_create_task(_send())

    def _push_indoor_blind_alert(self, title: str | i18n.Msg, message: str | i18n.Msg, *, force: bool = False) -> bool:
        """Send the episode's alert push unless one went out within INDOOR_BLIND_PUSH_DEBOUNCE_S.

        A flapping sensor would otherwise produce an alert + recovery pair every 5-10 minutes
        all night. The log line and Activity Log event are never debounced — only the push.
        ``force`` bypasses the debounce for a message whose content changed materially (a fan
        restarted after a stop, or Climate Advisor taking over a fan it had said it would not
        stop). The stop push is safety-critical and never goes through here.
        """
        now = dt_util.now()
        last = self._indoor_blind_last_alert_push
        if not force and last is not None and seconds_since(last, now=now) < INDOOR_BLIND_PUSH_DEBOUNCE_S:
            _LOGGER.info(
                "Blind-fan alert push suppressed: reason=debounce since_last_s=%.0f window_s=%.0f",
                seconds_since(last, now=now),
                INDOOR_BLIND_PUSH_DEBOUNCE_S,
            )
            return False
        self._indoor_blind_last_alert_push = now
        self._notify_indoor_blind(title, message)
        return True

    async def indoor_blind_check(self, indoor: float | None) -> None:
        """Time an indoor-temperature outage against a running fan session (Issue #1037).

        Called from ``fan_owner._thermo_backstop_task`` with the engine's own freshly-resolved indoor
        reading. ``indoor`` is taken once as a parameter and never re-read after an ``await``
        (Issue #1036). A non-None reading ends any episode (``note_indoor_available``).
        """
        if indoor is not None:
            self.note_indoor_available(indoor)
            return
        session = self._indoor_blind_session_kind()
        if session is None:
            return
        now = dt_util.now()
        last_seen = self._indoor_blind_last_seen
        previous_session = self._indoor_blind_session
        force_push = False
        if self._indoor_blind_stopped:
            # The owner was told "ventilation fan turned off" and a fan is running blind again
            # inside the same outage (e.g. the economizer, which fails open on indoor None —
            # #1042). Start a fresh, fully-alerted episode instead of staying silent.
            _LOGGER.warning("Fan running blind again after a blind stop: session=%s", session)
            self._reset_indoor_blind_episode()
            force_push = True
        elif (
            self._indoor_blind_since is None
            or last_seen is None
            or seconds_since(last_seen, now=now) > INDOOR_BLIND_EPISODE_GAP_S
        ):
            # No live episode, or the previous one was last evaluated too long ago to trust
            # (e.g. a stale "since" from before the fan stopped being backstopped).
            self._reset_indoor_blind_episode()
        elif previous_session is not None and previous_session != session and session == "nat_vent":
            # Climate Advisor now owns a fan it had told the owner it would NOT stop (a manual /
            # economizer session ended while the nat-vent session stayed): restart the deadline
            # from now and send a fresh alert, so the owner is never told "won't turn it off"
            # and then surprised by a stop with no warning.
            _LOGGER.info(
                "Blind-fan session handed to Climate Advisor: previous=%s session=%s restarting_deadline=true",
                previous_session,
                session,
            )
            self._indoor_blind_since = None
            self._indoor_blind_alerted = False
            self._indoor_blind_alert_pushed = False
            force_push = True
        # Never None here: the candidate is "blind", and it only equals the previous candidate when a ``since`` exists.
        since = cast(
            datetime,
            _resolve_candidate_since(
                candidate="blind",
                previous_candidate="blind" if self._indoor_blind_since is not None else None,
                previous_since=self._indoor_blind_since,
                now=now,
            ),
        )
        self._indoor_blind_since = since
        self._indoor_blind_last_seen = now
        self._indoor_blind_session = session
        will_stop = session == "nat_vent"
        stop_at = instant_after(INDOOR_BLIND_FAN_STOP_S, now=since)  # Issue #1244: a true instant (UTC)
        blind_s = seconds_since(since, now=now)

        if not self._indoor_blind_alerted:
            self._indoor_blind_alerted = True
            _LOGGER.warning(
                "Fan running blind: indoor temperature unavailable session=%s will_stop=%s stop_at=%s",
                session,
                will_stop,
                dt_util.as_local(stop_at).strftime("%H:%M") if will_stop else "none",
            )
            if self.host.emit_event:
                self.host.emit_event(
                    "fan_blind_started",
                    {
                        "session": session,
                        "will_stop": will_stop,
                        "stop_at": stop_at.isoformat() if will_stop else None,
                        "fan_device": _fan_device_label(self.host.config),
                    },
                )
            self._request_indoor_blind_refresh()
            outcome = "will_stop" if will_stop else ("override" if session == "override" else "other")
            self._indoor_blind_alert_pushed = self._push_indoor_blind_alert(
                i18n.Msg("notify.title.blind_alert"),
                i18n.Msg("notify.blind_alert", outcome=outcome, time=i18n.Time(dt_util.as_local(stop_at))),
                force=force_push,
            )
        else:
            _LOGGER.debug(
                "Fan still blind: session=%s blind_s=%.0f remaining_s=%s",
                session,
                blind_s,
                f"{max(0.0, INDOOR_BLIND_FAN_STOP_S - blind_s):.0f}" if will_stop else "n/a",
            )

        if not will_stop:
            return
        if not _is_transition_confirmed(
            candidate="blind",
            candidate_since=since,
            now=now,
            sustain_seconds=INDOOR_BLIND_FAN_STOP_S,
        ):
            return
        await self._indoor_blind_stop(blind_s)

    async def _indoor_blind_stop(self, blind_s: float) -> None:
        """End the CA-owned nat-vent session once the outage has lasted INDOOR_BLIND_FAN_STOP_S."""
        minutes = int(blind_s // 60)
        # No set_outdoor_exit_time: this exit is not outdoor-driven, so there is no flip-flop
        # against the instant reactivation gate to lock out, and nat-vent should be free to
        # resume the moment indoor reads again and conditions allow (registered as exempt in
        # tests/test_nat_vent_exit_lockout_coverage.py). Re-entry while still blind is
        # impossible: decide_nat_vent_gate fails closed on indoor None.
        result = await self.host.natural_vent.exit_nat_vent(
            reason=_R("reason_indoor_blind_stop_fan", minutes=minutes),
            event_type="fan_blind_stopped",
            event_payload={
                "session": "nat_vent",
                "minutes_blind": minutes,
                "fan_device": _fan_device_label(self.host.config),
                "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
            },
        )
        if result is FanCommandResult.DRY_RUN:
            # Issue #1304: observe-only sent no stop -- the fan runs on and the session is kept; not "stopped".
            _log = _LOGGER.debug if self._indoor_blind_stop_deferred_logged else _LOGGER.info
            _log("[DRY RUN] Fan stop for the indoor blind timeout not sent (observe-only) — session kept")
            self._indoor_blind_stop_deferred_logged = True
            return
        if result in (FanCommandResult.RATE_LIMITED_NEW, FanCommandResult.RATE_LIMITED_DUP):
            # Session preserved by natural_vent.end_nat_vent_session(); retried on the next backstop tick.
            _log = _LOGGER.debug if self._indoor_blind_stop_deferred_logged else _LOGGER.warning
            _log("Fan stop deferred: indoor blind timeout result=%s retry=next_tick", result.name)
            self._indoor_blind_stop_deferred_logged = True
            return
        self._indoor_blind_stopped = True
        _LOGGER.warning("Fan stopped: indoor blind timeout minutes_blind=%d result=%s", minutes, result.name)
        # clear the Fan-card suffix now (natural_vent.exit_nat_vent emitted the event)
        self._request_indoor_blind_refresh()
        self._notify_indoor_blind(
            i18n.Msg("notify.title.blind_stopped"),
            i18n.Msg("notify.blind_stopped", minutes=minutes),
        )

    def note_indoor_available(self, indoor: float) -> None:
        """Indoor reads again: end any blind episode and report recovery (Issue #1037).

        Synchronous and cheap (an early return when no episode is live) so the coordinator
        can call it on every temperature tick. After a blind stop the backstop is cancelled,
        so a coordinator-driven call (its 5-minute tick and its healthy-reading path) is the
        only thing that can notice the sensor returning — the #1033 funnel must not call into
        the engine. Mirrors ``indoor_blind_check``'s stale-episode guard: an episode nobody has
        evaluated for INDOOR_BLIND_EPISODE_GAP_S, or one the timeout already stopped, reports
        its duration as a lower bound from the last blind sighting, never "now".
        """
        since = self._indoor_blind_since
        if since is None:
            return
        now = dt_util.now()
        alerted = self._indoor_blind_alerted
        alert_pushed = self._indoor_blind_alert_pushed
        stopped = self._indoor_blind_stopped
        session = self._indoor_blind_session
        last_seen = self._indoor_blind_last_seen
        stale = last_seen is None or seconds_since(last_seen, now=now) > INDOOR_BLIND_EPISODE_GAP_S
        lower_bound = stopped or stale
        end = last_seen if lower_bound and last_seen is not None else now
        minutes = int(seconds_since(since, now=end) // 60)
        fan_running = self._indoor_blind_session_kind() is not None
        self._reset_indoor_blind_episode()
        if not alerted:
            return
        _LOGGER.info(
            "Fan blind episode ended: recovered minutes_blind=%d lower_bound=%s stopped=%s fan_running=%s "
            "session=%s indoor=%.1f",
            minutes,
            lower_bound,
            stopped,
            fan_running,
            session,
            indoor,
        )
        if self.host.emit_event:
            self.host.emit_event(
                "fan_blind_recovered",
                {
                    "session": session,
                    "minutes_blind": minutes,
                    "lower_bound": lower_bound,
                    "stopped": stopped,
                    "fan_running": fan_running,
                    "indoor_f": indoor,
                },
            )
        self._request_indoor_blind_refresh()
        if not alert_pushed:
            return  # the alert push was debounced, so its recovery push is too (no orphan "it's back")
        tail = "stopped" if stopped else ("running" if fan_running else "off")
        if lower_bound and minutes < 5:
            when = "short"
        elif lower_bound:
            when = "at_least"
        else:
            when = "about"
        self._notify_indoor_blind(
            i18n.Msg("notify.title.blind_recovered"),
            i18n.Msg("notify.blind_recovered", when=when, tail=tail, minutes=minutes),
        )
