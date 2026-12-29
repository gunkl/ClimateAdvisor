"""The daily briefing of the running zone: when it is written, sent and written again (Issues #817, #847, #1341).

Occupant view: every morning Climate Advisor says what it will do today and why, as a short push and a full email. When
the day turns out differently (the forecast, the window plan, a high-cost period, humid air), the briefing shown in
Home Assistant is written again without another message.

The words are in ``briefing.py``; this is the live side: the daily timer, the facts the text was written from, and the
sending. The planning step that comes before a send is the coordinator's (``BriefingHost.plan_day``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, time
from typing import TYPE_CHECKING, Any, cast

from homeassistant.helpers.event import async_track_time_change

from . import i18n, log_capture
from .automation import CurrentHold
from .briefing import (
    BriefingHumidity,
    briefing_display,
    briefing_msg_wire,
    generate_briefing,
    restore_briefing_text,
)
from .classifier import DayClassification
from .comfort_periods import live_periods, saved_config
from .const import (
    ATTR_BRIEFING,
    ATTR_BRIEFING_SHORT,
    ATTR_OUTDOOR_TEMP,
    BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES,
    BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F,
    CONF_AUTOMATION_GRACE_PERIOD,
    CONF_AWAKE_SCHEDULE_ENTITY,
    CONF_BRIEFING_NOTIFICATIONS_ENABLED,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_SENSOR_DEBOUNCE,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    DAY_TYPE_WARM,
    DEFAULT_AUTOMATION_GRACE_SECONDS,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
)
from .humidity_facts import SIGNAL_INDOOR, SIGNAL_OUTDOOR
from .safety_hold import away_delay_minutes
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from . import zone_capability as zc
    from .awake_schedule_live import AwakeScheduleLive
    from .coordinator import ClimateAdvisorCoordinator
    from .window_advice_live import WindowAdviceLive

_LOGGER = logging.getLogger(__name__)


def _tou_bank_key(hold: Any) -> tuple | None:
    """(schedule, end, target, mode) of the bank a ``CurrentHold`` carries, or None (Issue #1404, briefing drift)."""
    bank = hold.bank if isinstance(hold, CurrentHold) else None
    if bank is None:
        return None
    return (bank.schedule_id, bank.ends.isoformat(), round(bank.target, 1), bank.mode)


class BriefingHost(ZoneHost):
    """What only the briefing asks of its zone: the day's plan, and the facts it tells."""

    # ---- the plan ----

    async def plan_day(self, now: datetime) -> DayClassification | None:
        """Bring the day's plan up to date before the briefing is written; None without a forecast."""
        return await self._c._async_plan_day_for_briefing(now)

    def timeline(self) -> Any:
        """The plan of the coming hours, None without one. Read only."""
        return self._c._surface_timeline()

    @property
    def window_advice(self) -> WindowAdviceLive:
        return self._c.window_advice

    @property
    def awake(self) -> AwakeScheduleLive | None:
        return self._c.awake

    def next_event_time(self, key: str, default: str) -> time:
        """The wake-up time or bedtime that its next event will use."""
        from .coordinator import _parse_time

        return _parse_time(self._c._schedule_time_for_next_event(key, default))

    def day_zone_service(self) -> zc.ZoneService:
        """Which of heating and cooling the zone serves today."""
        from .coordinator import ClimateAdvisorCoordinator

        return ClimateAdvisorCoordinator.day_zone_service(self._c)

    # ---- the house ----

    @property
    def automation_enabled(self) -> bool:
        return self._c._automation_enabled

    def hvac_ran_today(self) -> bool:
        """Whether heating or cooling ran since midnight, the run under way included."""
        return self._c.get_hvac_runtime_today() > 0

    def shown_outdoor_temp(self) -> Any:
        """The outdoor temperature the last planning cycle published."""
        return self._c.data.get(ATTR_OUTDOOR_TEMP) if self._c.data else None

    def humidity_display(self) -> dict[str, Any]:
        """The house's and the outside air's moisture as the decisions see it."""
        return self._c.humidity_display()

    def humid_decisions_today(self) -> dict[str, int]:
        """How often humid air changed a decision today."""
        return self._c.humid_decisions_today()

    # ---- learning ----

    def learning_health(self) -> dict[str, Any]:
        return self._c.observations.learning_health()

    def decision_rates(self, learned: dict[str, Any]) -> dict[str, Any] | None:
        """``learned`` as the prediction engine in charge lets decisions read it."""
        return self._c.control_thermal_model(learned)

    def note_suggestions_sent(self) -> None:
        """Today's record remembers which suggestions the briefing carries."""
        if self._c._today_record:
            self._c._today_record.suggestion_sent = self._c.learning.get_last_suggestion_keys()


class BriefingLive(ZonePart):
    """The daily briefing of one zone.

    Saved in ``briefing_state``. The coordinator calls ``restore`` and ``to_state`` at their own places instead of
    through ``state_key``: a briefing counts for its own day only, so it is taken over after the check that the saved
    state is from today.
    """

    host: BriefingHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = BriefingHost(coordinator)
        self._unsub_daily: Callable[[], None] | None = None
        self._sent_today = False
        self._full: str = ""
        self._short: str = ""
        self._day_type: str | None = None
        # today_high baked into the last-generated briefing text, tracked
        # alongside _day_type so the mid-day regen gate can also
        # fire on a meaningful value drift, not just a category change.
        self._today_high: float | None = None
        # Issue #1211: the classifier's windows answer baked into the last briefing text (drift trigger #4).
        self._windows_recommended: bool | None = None
        # nat_vent_cutoff/reason baked into the last-generated briefing text (Issue #847,
        # extended to HOT days and evening_open_time by Issue #876) — tracked alongside
        # _day_type/_today_high so the mid-day regen gate can also fire
        # when the HOT/WARM/MILD-day window-close or evening-open time (or the close
        # reason) has drifted, even when day_type/today_high haven't moved.
        self._nat_vent_cutoff: datetime | None = None
        self._nat_vent_cutoff_reason: str | None = None
        self._evening_open_time: datetime | None = None
        # Issue #1404: the time-of-use bank baked into the briefing text (drift trigger: the bank opened or ended).
        self._tou_bank: tuple | None = None
        self._humid_blocking: bool | None = None  # Issue #1692: the humid-air guard as the text was written
        # Issue #1867: the "Outdoor air not suitable" entity as the briefing text was written.
        self._outdoor_air_blocking: bool | None = None

    # ---- what others read ----

    @property
    def sent_today(self) -> bool:
        """Today's briefing was written (and sent, unless its notifications are off)."""
        return self._sent_today

    @property
    def full(self) -> str:
        """The last full briefing, in English (a ``BriefingText`` also carries its message)."""
        return self._full

    @property
    def short(self) -> str:
        """The last short briefing, in English."""
        return self._short

    def short_en(self) -> str:
        """Today's short daily briefing in English ("" before the first one): the assistant's ``describe_zone``
        (Issue #1943). Read-only; ``_short`` is the English string (``briefing_display``)."""
        return str(self._short or "")

    def sensor_data(self) -> dict[str, Any]:
        """What the briefing sensor and the dashboard read from ``coordinator.data``."""
        return {
            # Issue #1341: prose in the backend language (hass.config.language) + the message wire sibling.
            ATTR_BRIEFING: briefing_display(self.host.hass, self._full),
            ATTR_BRIEFING_SHORT: briefing_display(self.host.hass, self._short),
            "briefing_msg": briefing_msg_wire(self._full),
            "briefing_short_msg": briefing_msg_wire(self._short),
        }

    # ---- saved state ----

    def restore(self, raw: Any) -> None:
        """Take over today's saved briefing. Not guarded here: the caller drops what cannot be read."""
        self._sent_today = raw.get("sent_today", False)
        # Issue #1341: the stored English plus (new in this version) the message it was rendered from, so the text
        # re-renders in the current language. A state saved before this has no message: it shows its stored English.
        self._full = restore_briefing_text(raw.get("last_text", ""), raw.get("last_msg"))
        self._short = restore_briefing_text(raw.get("last_text_short", ""), raw.get("last_msg_short"))
        self._day_type = raw.get("briefing_day_type")
        self._today_high = raw.get("briefing_today_high")
        self._windows_recommended = raw.get("briefing_windows_recommended")
        # Issue #1692: missing (a state saved before 0.9.76) = written while not blocking
        self._humid_blocking = bool(raw.get("briefing_humid_blocking", False))
        # Issue #1867: missing (a state saved before 1.0.29) = written while not blocking
        self._outdoor_air_blocking = bool(raw.get("briefing_outdoor_air_blocking", False))
        _restored_nat_vent_cutoff = raw.get("briefing_nat_vent_cutoff")
        try:
            self._nat_vent_cutoff = (
                datetime.fromisoformat(_restored_nat_vent_cutoff) if _restored_nat_vent_cutoff else None
            )
        except TypeError, ValueError:
            self._nat_vent_cutoff = None
        self._nat_vent_cutoff_reason = raw.get("briefing_nat_vent_cutoff_reason")
        _restored_evening_open_time = raw.get("briefing_evening_open_time")
        try:
            self._evening_open_time = (
                datetime.fromisoformat(_restored_evening_open_time) if _restored_evening_open_time else None
            )
        except TypeError, ValueError:
            self._evening_open_time = None

    def to_state(self) -> dict[str, Any]:
        nat_vent_cutoff = self._nat_vent_cutoff
        evening_open_time = self._evening_open_time
        return {
            "sent_today": self._sent_today,
            "last_text": str(self._full),
            "last_text_short": str(self._short),
            # Issue #1341: the message wire (None for a plain string), the language-neutral original.
            "last_msg": briefing_msg_wire(self._full),
            "last_msg_short": briefing_msg_wire(self._short),
            "briefing_day_type": self._day_type,
            "briefing_today_high": self._today_high,
            "briefing_windows_recommended": self._windows_recommended,
            "briefing_humid_blocking": self._humid_blocking,
            "briefing_outdoor_air_blocking": self._outdoor_air_blocking,  # #1867
            "briefing_nat_vent_cutoff": (nat_vent_cutoff.isoformat() if nat_vent_cutoff else None),
            "briefing_nat_vent_cutoff_reason": self._nat_vent_cutoff_reason,
            "briefing_evening_open_time": (evening_open_time.isoformat() if evening_open_time else None),
        }

    # ---- the day ----

    def schedule_daily(self, at: time) -> None:
        """Arm the daily briefing. The coordinator calls it first in ``async_setup``, not with ``async_start``: the
        timer stays ahead of the wake-up timer, which may be set to the same minute."""
        self._unsub_daily = async_track_time_change(
            self.host.hass,
            self._send_scheduled,
            hour=at.hour,
            minute=at.minute,
            second=0,
        )

    def stop(self) -> None:
        if self._unsub_daily is not None:
            self._unsub_daily()
            self._unsub_daily = None

    def new_day(self) -> None:
        """End of the day: tomorrow's briefing is still to be sent. The text stays until then."""
        self._sent_today = False
        self._day_type = None
        self._today_high = None
        self._windows_recommended = None
        self._nat_vent_cutoff = None
        self._nat_vent_cutoff_reason = None
        self._evening_open_time = None
        self._tou_bank = None
        self._humid_blocking = None
        self._outdoor_air_blocking = None

    async def _send_scheduled(self, now: datetime) -> None:
        """Scheduled ``briefing_time`` trigger — the one call site that respects this zone's mute.

        Issue #817 Part 3: registered with ``async_track_time_change`` instead of
        ``send`` directly, so the automatic daily trigger (the actual source of
        cross-zone notification spam) is the only caller that opts into
        ``respect_notification_mute=True``. Manual invocations (both dashboard buttons, via
        ``api.py``) go through ``resend`` and never set this — see ``send``'s
        docstring for why.
        """
        await self.send(now, respect_notification_mute=True)

    async def resend(self, now: datetime, *, send_notifications: bool = True) -> None:
        """Write today's briefing again on request, also when it was already sent."""
        self._sent_today = False
        await self.send(now, send_notifications=send_notifications)

    async def send(
        self,
        now: datetime,
        *,
        send_notifications: bool = True,
        respect_notification_mute: bool = False,
    ) -> None:
        """Generate and send the daily briefing.

        Issue #812: the entire body runs inside ``log_capture.zone_scope()``
        so every ``_LOGGER`` call reached from here is tagged with this
        coordinator's zone in the log_capture ring buffer. Purely additive —
        no change to control flow, return value, or exception propagation
        below.

        Issue #817 Part 3/4 — two independent gates, shared by every caller (one
        pipeline, not a forked copy per caller):

        - ``send_notifications``: when False, briefing text is generated/cached exactly as
          normal but zero ``notify.*`` service calls are made. Used by the dashboard's
          Regenerate button — the user is already looking at the screen, so a real push/email
          is unnecessary. Default True (every other caller: the debug tab's Send Briefing
          button, and — see below — the scheduled daily trigger).
        - ``respect_notification_mute``: when True, notifications are further gated by this
          zone's own ``CONF_BRIEFING_NOTIFICATIONS_ENABLED`` config (see
          ``zone_registry.default_briefing_notifications_enabled`` and the v19->v20 migration)
          — on a multi-zone install, only the designated zone sends. Default False, so a
          manual button press always means what it says regardless of this zone's mute state
          (deliberate — a manual "Send Briefing" from the debug tab on a muted zone is a real
          test action, not the unattended daily spam this mute exists to prevent). Only the
          scheduled ``briefing_time`` trigger (``_send_scheduled``) passes
          True.

        Issue #1102: a shut-down instance refuses up front. The scheduled trigger is
        registered without ``_zone_scoped`` (so F11 does not reach it), and the push and
        email below are raw ``notify`` calls.
        """
        if self.host.refuse_if_shut_down("send the daily briefing"):
            return
        with log_capture.zone_scope(self.host.label):
            if self._sent_today:
                return

            classification = await self.host.plan_day(now)
            if classification is None:
                return

            # Generate briefing text and track which suggestions were sent
            suggestions = self.host.learning.generate_suggestion_msgs()
            self.host.note_suggestions_sent()

            self._full, self._short = self.build_text(classification, suggestions=suggestions)
            self._day_type = classification.day_type
            self._today_high = classification.today_high
            self._windows_recommended = classification.forecast_windows_recommended
            # Issue #847 (extended to evening_open_time by #876): bake in this cycle's
            # nat_vent_cutoff/reason/evening_open_time alongside day_type/today_high so
            # regenerate_if_stale()'s drift triggers have a correct
            # starting point to compare against.
            _plan_at_generation = self.host.window_advice.plan or {}
            self._nat_vent_cutoff = _plan_at_generation.get("nat_vent_cutoff")
            self._nat_vent_cutoff_reason = _plan_at_generation.get("nat_vent_cutoff_reason")
            self._evening_open_time = _plan_at_generation.get("evening_open_time")
            self._tou_bank = _tou_bank_key(self.host.current_hold())
            self._humid_blocking = self.host.humid_blocks() is not None
            self._outdoor_air_blocking = self.host.outdoor_air_blocked()  # Issue #1867

            # In observe-only mode, skip sending the notification
            if not self.host.automation_enabled:
                _LOGGER.info("[DRY RUN] Briefing generated but notification skipped (automation disabled)")
                self._sent_today = True
                await self.host.save_state()
                return

            # Issue #817 Part 3/4: combine this call's own request (send_notifications — False
            # for Regenerate) with the zone-mute gate (only checked when the caller opts in via
            # respect_notification_mute — the scheduled trigger only). One boolean, computed
            # once, applied uniformly to both the push and email blocks below.
            _zone_muted = respect_notification_mute and not self.host.config.get(
                CONF_BRIEFING_NOTIFICATIONS_ENABLED, True
            )
            _should_notify = send_notifications and not _zone_muted
            if not _should_notify:
                _LOGGER.info(
                    "Briefing generated but notification skipped (%s)",
                    "zone not the designated notifier" if _zone_muted else "notify=False (regenerate)",
                )
            else:
                # Send push notification — short TLDR summary
                _notify_svc = self.host.config["notify_service"]
                _notify_name = _notify_svc.split(".")[-1] if "." in _notify_svc else _notify_svc
                # Issue #1341: title and text in the language HA uses (hass.config.language).
                _title = i18n.render(i18n.Msg("briefing.title"), i18n.hass_language(self.host.hass))
                if self.host.config.get("push_briefing", True):
                    await self.host.hass.services.async_call(
                        "notify",
                        _notify_name,
                        {"message": briefing_display(self.host.hass, self._short), "title": _title},
                    )
                # Send email — full briefing
                if self.host.config.get("email_briefing", True):
                    await self.host.hass.services.async_call(
                        "notify",
                        "send_email",
                        {"message": briefing_display(self.host.hass, self._full), "title": _title},
                    )
                _LOGGER.info("Daily briefing sent — day type: %s", classification.day_type)

            self._sent_today = True
            await self.host.save_state()

    # ---- the text ----

    def regenerate_if_stale(self) -> bool:
        """Regenerate the briefing text in place if it's gone stale mid-day.

        Three independent triggers, any one is sufficient:
        - the classified day_type category changed (Issue #78's original check)
        - today_high has drifted >= BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F from
          what's baked into the currently-displayed briefing text, even within
          the same category (added after a live report showed a stale
          today_high for hours — the category-only check never caught this,
          since day_type had stayed "warm" the whole time).
        - Issue #847: on a WARM/MILD day, the live window_advice.plan's
          nat_vent_cutoff has drifted >= BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES
          from what's baked into the briefing text, or nat_vent_cutoff_reason has
          flipped (e.g. comfort_floor -> outdoor_rise) — without this, a briefing
          generated early in the day can bake in a comfort_floor cutoff/reason that
          the live window_advice.plan (read every cycle by the "Next Automation"
          card) has long since moved past, producing the exact briefing-vs-card
          contradiction this issue reported (8 AM "hold the heat in" vs. 11 AM
          "outdoor will stop helping" for the same underlying event).

        Does not send notifications — only updates self._full/
        self._short/self._day_type/self._today_high/
        self._nat_vent_cutoff/self._nat_vent_cutoff_reason in place.
        Returns True if it regenerated (caller is then responsible for persisting
        state), False otherwise (including when no briefing has been sent yet today,
        since there is nothing to keep in sync with). Extracted as its own method
        (rather than inline in the update cycle) so this drift logic has exactly one
        real implementation callers can invoke directly — including tests — instead
        of a second copy that can silently drift from what production actually does.
        """
        if not self._sent_today:
            return False
        # Its one caller (the update cycle) only gets here with a classification (``c is not None``).
        classification = cast(DayClassification, self.host.classification)
        briefing_today_high = self._today_high
        today_high_drift = (
            abs(classification.today_high - briefing_today_high) if briefing_today_high is not None else 0.0
        )
        day_type_changed = self._day_type is not None and classification.day_type != self._day_type
        high_drifted = today_high_drift >= BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F
        # Issue #1211: whether windows are recommended is part of what the text says (header, windows row,
        # tips). Keyed on the CLASSIFIER's answer (with its hysteresis), not the live-gated flag, which
        # legitimately flaps within a day and would regenerate the text constantly.
        briefing_windows = self._windows_recommended
        windows_flipped = (
            briefing_windows is not None
            and classification.day_type in (DAY_TYPE_WARM, DAY_TYPE_MILD)
            and briefing_windows != classification.forecast_windows_recommended
        )

        # nat_vent_cutoff/reason/evening_open_time drift — only meaningful on
        # HOT/WARM/MILD days, the only day types whose briefing text
        # (_hot_day_plan()/_warm_day_plan()/_mild_day_plan(), extended to HOT by Issue
        # #876) actually renders these fields. Gating avoids regeneration thrash on
        # other day types, where window_advice.plan's cutoff (computed regardless of
        # day type) is never shown in text anyway.
        briefing_cutoff = self._nat_vent_cutoff
        briefing_cutoff_reason = self._nat_vent_cutoff_reason
        briefing_evening_open = self._evening_open_time
        live_plan = self.host.window_advice.plan or {}
        live_cutoff = live_plan.get("nat_vent_cutoff")
        live_cutoff_reason = live_plan.get("nat_vent_cutoff_reason")
        live_evening_open = live_plan.get("evening_open_time")
        cutoff_drift_minutes = 0.0
        cutoff_drifted = False
        reason_flipped = False
        evening_open_drifted = False
        if classification.day_type in (DAY_TYPE_HOT, DAY_TYPE_WARM, DAY_TYPE_MILD):
            if briefing_cutoff is not None and live_cutoff is not None:
                cutoff_drift_minutes = abs((live_cutoff - briefing_cutoff).total_seconds()) / 60.0
                cutoff_drifted = cutoff_drift_minutes >= BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES
            elif briefing_cutoff != live_cutoff:
                # One side has a cutoff and the other doesn't (e.g. the nat-vent
                # window has appeared or disappeared entirely since the briefing was
                # generated) — a meaningful change in what's shown, not just a small
                # time shift, so always regenerate.
                cutoff_drifted = True
            reason_flipped = briefing_cutoff_reason != live_cutoff_reason
            # Same "one side has it, the other doesn't, or drifted by the same
            # threshold" treatment as nat_vent_cutoff above — evening_open_time is
            # rendered by the same conversational-body functions.
            if briefing_evening_open is not None and live_evening_open is not None:
                evening_open_drift_minutes = abs((live_evening_open - briefing_evening_open).total_seconds()) / 60.0
                evening_open_drifted = evening_open_drift_minutes >= BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES
            elif briefing_evening_open != live_evening_open:
                evening_open_drifted = True

        # Issue #1404: a time-of-use bank opening or ending changes what the HVAC Mode row and Today's Steps say
        # (the bank target, then the schedule band), so the shown briefing follows it like every other surface.
        live_bank = _tou_bank_key(self.host.current_hold())
        _baked_bank = self._tou_bank
        bank_changed = (_baked_bank if isinstance(_baked_bank, tuple) else None) != live_bank
        # Issue #1692: the humid-air guard engaging or releasing changes the day's window plan the text states (the
        # latch has 1 °F hysteresis and is read on this 30-minute cycle, so it does not flap).
        _baked_humid = self._humid_blocking
        live_humid = self.host.humid_blocks() is not None
        humid_flipped = bool(_baked_humid) != live_humid  # missing (a state saved before 0.9.76) = not blocking
        # Issue #1867: the "Outdoor air not suitable" entity turning on or off changes the day's window plan too
        live_outdoor_air = self.host.outdoor_air_blocked() is True
        outdoor_air_flipped = (self._outdoor_air_blocking is True) != live_outdoor_air

        if not (
            day_type_changed
            or high_drifted
            or windows_flipped
            or cutoff_drifted
            or reason_flipped
            or evening_open_drifted
            or bank_changed
            or humid_flipped
            or outdoor_air_flipped
        ):
            return False

        _LOGGER.info(
            "Regenerating briefing text — humid-air guard flipped=%s, time-of-use bank changed=%s,"
            " windows_recommended flipped=%s (%s → %s),"
            " day_type %s → %s, today_high drift %.1f°F (%s → %s),"
            " nat_vent_cutoff %s → %s (drift %.1fmin), nat_vent_cutoff_reason %s → %s,"
            " evening_open_time %s → %s",
            humid_flipped,
            bank_changed,
            windows_flipped,
            briefing_windows,
            classification.forecast_windows_recommended,
            self._day_type,
            classification.day_type,
            today_high_drift,
            briefing_today_high,
            classification.today_high,
            briefing_cutoff,
            live_cutoff,
            cutoff_drift_minutes,
            briefing_cutoff_reason,
            live_cutoff_reason,
            briefing_evening_open,
            live_evening_open,
        )
        self._full, self._short = self.build_text(classification)
        self._day_type = classification.day_type
        self._today_high = classification.today_high
        self._windows_recommended = classification.forecast_windows_recommended
        self._nat_vent_cutoff = live_cutoff
        self._nat_vent_cutoff_reason = live_cutoff_reason
        self._evening_open_time = live_evening_open
        self._tou_bank = live_bank
        self._humid_blocking = live_humid
        self._outdoor_air_blocking = live_outdoor_air
        return True

    def build_text(self, classification: DayClassification, suggestions: list | None = None) -> tuple[str, str]:
        """Generate briefing text for the given classification.

        Returns (briefing_full, briefing_short).  No notifications are sent.
        """
        if suggestions is None:
            # Issue #1341: the learner's messages, so the briefing renders them in the viewer's language.
            suggestions = self.host.learning.generate_suggestion_msgs()
        # Issue #890: the briefing quotes the time each event will actually use (a held change counts once released).
        wake_time = self.host.next_event_time(CONF_WAKE_TIME, "06:30")
        sleep_time = self.host.next_event_time(CONF_SLEEP_TIME, "22:30")

        thermal_model = {}
        if self.host.config.get("learning_enabled", True):
            thermal_model = self.host.learning.get_thermal_model(learning_health=self.host.learning_health())
        # Issue #1230 R6b: whether the PRIMARY engine has learned the house (blanked while it is learning).
        thermal_model = self.host.decision_rates(thermal_model) or {}
        adaptive_thermal_active = thermal_model.get("confidence", "none") != "none"

        # Issue #1488: the briefing describes only what this zone serves (equipment, lockouts, season), its bedtime
        # temperature included (a heat-only zone on a hot day: the sleep floor).
        service = self.host.day_zone_service()

        briefing_kwargs = dict(
            classification=classification,
            comfort_heat=self.host.config["comfort_heat"],
            comfort_cool=self.host.config["comfort_cool"],
            setback_heat=self.host.config["setback_heat"],
            setback_cool=self.host.config["setback_cool"],
            wake_time=wake_time,
            sleep_time=sleep_time,
            learning_suggestions=suggestions if suggestions else None,
            debounce_seconds=self.host.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS),
            away_delay=away_delay_minutes(self.host.config),
            manual_grace_seconds=self.host.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS),
            automation_grace_seconds=self.host.config.get(
                CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS
            ),
            grace_active=self.host.engine._grace_active,
            grace_source=self.host.engine._last_resume_source,
            temp_unit=self.host.config.get("temp_unit", "fahrenheit"),
            adaptive_thermal_active=adaptive_thermal_active,
            occupancy_mode=self.host.occupancy_mode,
            nat_vent_plan=self.host.window_advice.plan,
            # Issue #2004: the normal temperatures; the periods are listed
            runtime_config=saved_config(self.host.config),
            # Issue #847/#430: live readings for the WARM/MILD-day comfort_floor
            # sanity check in _warm_day_plan()/_mild_day_plan().
            current_indoor_temp=self.host.indoor_temp(),
            current_outdoor_temp=self.host.shown_outdoor_temp(),
            # Issue #948 (Root Cause 1): real runtime signal gating the MILD-day "I
            # warmed" / WARM-day "HVAC is off this morning" claims — neither should
            # be asserted unless heat actually ran overnight (the coordinator's
            # get_hvac_runtime_today() is already computed live from hvac_action transitions, see its docstring).
            overnight_heat_engaged=self.host.hvac_ran_today(),
            # Issue #948 (Root Cause 1, third site): same enabled/override/pause
            # signal _compute_automation_status() already reads — when automation is
            # disabled, manually overridden, or paused, _leaving_home_section()'s
            # away+cool/away+heat sentences must not claim the setback was actually
            # commanded.
            automation_overridden=(
                not self.host.automation_enabled
                or self.host.engine is None
                or self.host.engine._manual_override_active
                or self.host.engine.is_paused_by_door
            ),
            # Issue #1230 R3b: the operation timeline is where the briefing reads the day's window times and its
            # list of steps from (None in a degraded coordinator: the briefing then keeps its own facts).
            timeline=self.host.timeline(),
            # Issue #1404: a time-of-use bank holding the house right now (the shared display resolver).
            current_hold=self.host.current_hold(),
            # Issue #1696: indoor / outdoor dew point and the decisions the humid-air guard changed today.
            humidity=self._humidity(),
            zone_service=service,
            # Issue #1867: the zone's "Outdoor air not suitable" entity is on (no window plan; the Windows row says why)
            outdoor_air_blocked=self.host.outdoor_air_blocked(),
            # Issue #1876: the bedtime window advice, when it holds as the briefing is written
            bedtime_close_windows_f=self.host.window_advice.bedtime_close_windows_f(),
            bedtime_room=self.host.window_advice.bedtime_room(),
            # Issue #2055: names the awake schedule the bedtime comes from (nothing for the same times every day)
            sleep_source=self.host.awake.source()
            if self.host.awake is not None and self.host.config.get(CONF_AWAKE_SCHEDULE_ENTITY)
            else None,
            # Issue #2004: today's periods, listed with their temperatures
            comfort_periods=live_periods(self.host.config),
        )
        return generate_briefing(**briefing_kwargs), generate_briefing(**briefing_kwargs, verbosity="tldr_only")

    def _humidity(self) -> BriefingHumidity | None:
        """The briefing's humidity facts (Issue #1696), or None when nothing can be read. Never raises."""
        try:
            shown = self.host.humidity_display()
            counts = self.host.humid_decisions_today()
            guard = shown["guard"]
            return BriefingHumidity(
                indoor_dp_f=shown[SIGNAL_INDOOR]["dp_f"],
                indoor_rh=shown[SIGNAL_INDOOR]["rh"],
                outdoor_dp_f=shown[SIGNAL_OUTDOOR]["dp_f"],
                outdoor_rh=shown[SIGNAL_OUTDOOR]["rh"],
                blocking=guard["reason"] if guard["blocks"] else None,
                ceiling_f=guard["ceiling_f"],
                fan_starts_held_today=counts["fan_starts_held"],
                close_notices_today=counts["close_notices"],
                overcool_runs_today=counts.get("overcool_runs", 0),
            )
        except Exception:  # noqa: BLE001 - the briefing goes out without its humidity section rather than fail
            _LOGGER.debug("briefing humidity facts unavailable", exc_info=True)
            return None
