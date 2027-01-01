"""When to open and when to close the windows, in the running zone (Issues #817, #1211, #1692, #1876).

Occupant view: Climate Advisor says when open windows cool the house and when to close them again, asks once to close
them when humid air comes in, and once per night when the bedroom would get too cold before morning.

The pure halves: ``nat_vent_plan`` (the window and cutoff times), ``bedtime_window_advice`` (the bedroom by morning).
Advice only. Starting or stopping the fan stays in the engine; recognising an open window, and pausing for it, stays in
the coordinator.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import i18n
from .automation import (
    claim_close_windows_notice,
    close_windows_advice_deferred,
    close_windows_notice_refusal,
)
from .bedtime_window_advice import BedtimeWindowAdvice, BedtimeWindowInputs, decide_bedtime_window_advice
from .comfort_band import awake_comfort_edges
from .comfort_periods import comfort_setting, saved_config
from .confirmed_transition import is_confirmed, resolve_candidate_since
from .const import (
    BEDTIME_WINDOW_ADVICE_LEAD_MINUTES,
    CONF_FAN_MODE,
    CONF_SLEEP_HEAT,
    DAY_TYPE_HOT,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    FAN_MODE_DISABLED,
    HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES,
    NAT_VENT_CUTOFF_REASON_SUSTAIN_S,
)
from .humidity_facts import fmt_dp_log
from .nat_vent_gate import VENT_MODE_WINDOW, nat_vent_cooling_need, resolve_vent_rate
from .nat_vent_lifecycle import NatVentLifecycleState
from .nat_vent_plan import ComfortEdges, compute_nat_vent_plan
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, _in_sleep_window, next_schedule_event
from .temperature import find_temperature_crossing, outdoor_direction_ok
from .time_utils import seconds_since
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .classifier import DayClassification
    from .coordinator import ClimateAdvisorCoordinator

from .natural_ventilation import NAT_VENT_START_PREDICTION

_LOGGER = logging.getLogger(__name__)

# Degrees below comfort_heat at which outdoor temp is too cold to recommend opening windows.
# With default comfort_heat=70°F this means outdoor must be ≥ 55°F for windows to be recommended.
_WINDOWS_EXTREME_COLD_MARGIN = 15.0


class WindowAdviceLive(ZonePart):
    """The window advice of one zone. Nothing here is saved: a restart plans again and may repeat a notice once."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        # Issue #817: the single per-cycle nat-vent window/cutoff computation — briefing
        # text, the TLDR table, and the Next Automation/Next User Action cards all read
        # this instead of independently recomputing it, so they can never disagree.
        self._plan: dict[str, Any] | None = None
        # Issue #869: sustain-confirmation state for nat_vent_cutoff_reason flapping
        # (see _stabilize_cutoff_reason()). Not persisted across restart —
        # matches confirmed_transition.py's own documented precedent for this exact
        # kind of state.
        self._cutoff_candidate: str | None = None
        self._cutoff_candidate_since: datetime | None = None
        # Issue #1692: the close-the-windows notice's episode and spacing (memory only: a restart can send one more)
        self._humid_notice_episode: bool = False
        self._humid_notice_last_at: datetime | None = None
        # Issue #1876: the wake date of the night whose "close the windows before bed" notice already went out (in
        # memory: a restart can send one more), and the last logged advice outcome (log on change only).
        self._bedtime_notice_night: str | None = None
        self._bedtime_advice_logged: tuple[str, float | None] | None = None

    # ---- the plan ----

    @property
    def plan(self) -> dict[str, Any] | None:
        """This cycle's window and cutoff times (``nat_vent_plan.compute_nat_vent_plan``); None before the first plan
        and without a forecast. Read it, never compute it again."""
        return self._plan

    @property
    def cutoff(self) -> Any:
        """When the planned window time ends, for the engine."""
        return (self._plan or {}).get("nat_vent_cutoff")

    @property
    def cutoff_already_reached(self) -> bool:
        return bool((self._plan or {}).get("nat_vent_cutoff_already_reached", False))

    def compute_plan(self) -> None:
        """Issue #817: single per-cycle computation of hot/warm/mild-day nat-vent
        window and cutoff timing, cached on ``self._plan`` (extended to HOT
        days by Issue #876).

        Before this existed, briefing text, the TLDR table, and the "Next Automation"
        status card each independently called what is now
        ``nat_vent_plan.compute_nat_vent_plan()`` with their own locally-rebuilt
        inputs — the exact shape of bug that let #528 silently reintroduce a duplicate
        computation 2 days after #518 promised there'd never be one. Every consumer
        now reads this one cached value instead.

        Call this immediately after the predicted indoor curve is (re)built, in
        both the main 30-min cycle and the daily-briefing pipeline — the same point in
        the cycle ``_resolve_target_band_schedule()`` documents for the target-band
        cache, for the same reason (downstream consumers must see this cycle's curve,
        not a stale one).
        """
        c = self.host.classification
        _control_curve = self.host.predicted_indoor()
        if c is None or not _control_curve:
            self._plan = None
            return
        _outdoor_curve = self.host.outdoor_curve(c)
        _stepper = self.host.house_stepper()  # Issue #1517: the primary's house model for the pre-cool lead
        # Issue #1519: the plan pre-cool lead used to get no cooling rate (always the 120-min fallback); hand it
        # the decisions' cooling rate and closed-house rate (the stepper above takes precedence on a v4 zone).
        _rates = self.host.learned_model() or {}
        _k_cool = _rates.get("k_active_cool")
        _k_passive = _rates.get("k_passive")
        _conf = _rates.get("confidence_k_passive", _rates.get("confidence", "none"))
        # Issue #1093: the plan's AC-handoff time measures against the ceiling the thermostat is armed
        # with (Prefer savings widens it) -- the engine's single source, not comfort_cool + a margin here.
        # Issue #2004: each hour is measured against the comfort temperatures in force in it (a comfort period's while
        # it applies), as the live fan and the ceiling guard are.
        _savings = bool(self.host.config.get("aggressive_savings", False))
        _, _armed_ceiling = awake_comfort_edges(saved_config(self.host.config), aggressive_savings=_savings)

        def _comfort_at(ts: datetime) -> ComfortEdges:
            at = dt_util.as_local(ts)
            return ComfortEdges(
                heat=float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT, at=at)),
                cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=at)),
                ceiling=awake_comfort_edges(self.host.config, aggressive_savings=_savings, at=at)[1],
            )

        if c.day_type == DAY_TYPE_HOT:
            # Issue #876: HOT's own open-time field is window_opportunity_morning_start
            # (window_open_time is always None for HOT — see classifier.py) and the
            # comfort-floor scan doesn't apply to a cooling-mode day — mirrors exactly
            # what briefing.py's generate_briefing() computes standalone for HOT so this
            # cached value can be reused there without disagreeing.
            raw_plan = compute_nat_vent_plan(
                predicted_indoor=self.host.predicted_indoor(),
                predicted_outdoor=_outdoor_curve,
                comfort_cool=float(self.host.config.get("comfort_cool", DEFAULT_COMFORT_COOL)),
                ceiling=_armed_ceiling,
                window_open_time=c.window_opportunity_morning_start,
                house_stepper=_stepper,
                k_active_cool=_k_cool,
                k_passive=_k_passive,
                confidence_k_passive=_conf,
                comfort_at=_comfort_at,
            )
        else:
            _comfort_heat_raw = float(self.host.config.get("comfort_heat", DEFAULT_COMFORT_HEAT))
            _sleep_heat = float(self.host.config.get("sleep_heat", _comfort_heat_raw))
            raw_plan = compute_nat_vent_plan(
                predicted_indoor=self.host.predicted_indoor(),
                predicted_outdoor=_outdoor_curve,
                comfort_cool=float(self.host.config.get("comfort_cool", DEFAULT_COMFORT_COOL)),
                ceiling=_armed_ceiling,
                comfort_heat_raw=_comfort_heat_raw,
                sleep_heat=_sleep_heat,
                in_sleep_window_fn=lambda ts: _in_sleep_window(ts, self.host.config),
                window_open_time=c.window_open_time,
                house_stepper=_stepper,
                k_active_cool=_k_cool,
                k_passive=_k_passive,
                confidence_k_passive=_conf,
                comfort_at=_comfort_at,
            )
        self._plan = self._stabilize_cutoff_reason(raw_plan)

    def _stabilize_cutoff_reason(self, raw_plan: dict) -> dict:
        """Sustain-confirm ``nat_vent_cutoff``/``nat_vent_cutoff_reason`` flips before
        accepting them (Issue #869).

        Five-whys root cause: ``compute_nat_vent_plan()`` races two independent crossing
        scans against each other — ``outdoor_crossing`` (outdoor temp rises above indoor)
        vs. ``floor_crossing`` (indoor temp drops to the comfort floor) — and reports
        whichever comes first as ``nat_vent_cutoff``/``nat_vent_cutoff_reason``. On a
        knife-edge day where both crossings land within minutes of each other, this is a
        genuine race: small sensor-reading shifts between recomputes flip which crossing
        wins. And this coordinator recomputes far more often than the 30-min timer cycle
        — indoor/outdoor temp sensor state-change events call
        ``compute_plan()`` via ``async_request_refresh()`` too (see
        the coordinator's planning cycle and daily briefing) — so the reported reason (and
        the wording/time shown to the occupant, see
        ``nat_vent_plan.describe_nat_vent_cutoff_reason()``) flaps unpredictably even
        though the underlying physical conditions haven't meaningfully changed.

        Only ``nat_vent_cutoff``/``nat_vent_cutoff_reason`` are held back while a new
        reason is unconfirmed — every other key in ``raw_plan`` passes through fresh,
        every cycle, unconditionally. This is deliberate, not an oversight:
        ``comfort_floor_crossing_time`` (one of those other keys, shown on the status
        cards and used by the nat-vent plan) must never lag behind the live computation.
        Freezing the whole ``self._plan`` dict while a reason flip settles would
        silently stall those inputs — only the display-facing cutoff/reason pair is
        protected here.

        DRY: reuses ``confirmed_transition.py``'s ``resolve_candidate_since()``/
        ``is_confirmed()`` — the same shared sustain-confirmation primitive
        ``nat_vent_exit.py``'s exit reasons and the comfort-family switch lockout
        already use — rather than a new hand-rolled debounce tracker. That module's own
        docstring documents an explicit project-owner mandate ("Two independent
        consumers, ONE implementation (DRY)"); this is the third consumer.

        Also note (not handled here, but downstream of this cache):
        ``automation.py`` (~line 1303-1316) reads ``self._nat_vent_cutoff``
        (propagated from ``self._plan["nat_vent_cutoff"]`` via
        ``apply_classification()``) as a real control boundary — the door/window
        pause-exemption window end time. Stabilizing the cached value here
        automatically stabilizes that boundary too, since both flow through this one
        cached dict.

        Issue #940 fix: ``evening_open_time`` (Issue #876 rename of ``recovery_time``/
        ``nat_vent_recovers``) is now held alongside ``nat_vent_cutoff``/
        ``nat_vent_cutoff_reason`` below, not passed through raw. Previously it was
        derived from *this cycle's raw* cutoff/reason while the held (not-yet-accepted)
        cutoff stayed stale — the two could actually disagree in order (a held cutoff
        later in the day than a fresh, unheld ``evening_open_time``), which
        ``briefing.py``'s ``_warm_day_plan()``/``_mild_day_plan()`` rendered without any
        pairing check, producing a "reopen" sentence that read as happening before its
        own paired "close" sentence. This was previously accepted as cosmetic; it was
        not — holding ``evening_open_time`` with the pair closes the reachable ordering
        violation for every day type, not just display-layer defenses in briefing.py.

        Acceptance latency is bounded by recompute cadence, not strictly by the sustain
        duration: ``is_confirmed()`` is only evaluated when a recompute actually
        happens, so on an install with sparse sensor events (only the 30-min timer
        firing) a genuine reason change is accepted at the first recompute at-or-after
        the sustain window elapses, which can be later than
        ``NAT_VENT_CUTOFF_REASON_SUSTAIN_S`` itself.
        """
        previous_plan = self._plan
        if previous_plan is None:
            # Bootstrap: first-ever call, nothing to hold onto yet.
            return raw_plan

        raw_reason = raw_plan.get("nat_vent_cutoff_reason")
        previous_reason = previous_plan.get("nat_vent_cutoff_reason")

        if raw_reason == previous_reason:
            # No transition — nothing to confirm. Clear any stale candidate state.
            self._cutoff_candidate = None
            self._cutoff_candidate_since = None
            return raw_plan

        if raw_reason is None or previous_reason is None:
            # The nat-vent window appeared or disappeared entirely (one side has a
            # cutoff, the other doesn't) — mirrors
            # BriefingLive.regenerate_if_stale()'s own "one side has a cutoff and
            # the other doesn't -> always regenerate" precedent. Not a knife-edge race
            # between the two reasons, so no sustain-confirm needed.
            self._cutoff_candidate = None
            self._cutoff_candidate_since = None
            return raw_plan

        # Both sides are non-None and differ — the knife-edge race case. Sustain-confirm
        # via the shared primitive before accepting the flip.
        now = dt_util.now()
        candidate_since = resolve_candidate_since(
            candidate=raw_reason,
            previous_candidate=self._cutoff_candidate,
            previous_since=self._cutoff_candidate_since,
            now=now,
        )
        self._cutoff_candidate = raw_reason
        self._cutoff_candidate_since = candidate_since

        if is_confirmed(
            candidate=raw_reason,
            candidate_since=candidate_since,
            now=now,
            sustain_seconds=NAT_VENT_CUTOFF_REASON_SUSTAIN_S,
        ):
            self._cutoff_candidate = None
            self._cutoff_candidate_since = None
            return raw_plan

        # Not yet confirmed — hold the previously-confirmed cutoff/reason/evening_open_time
        # as one coherent display pair (Issue #940), but let every other field through
        # fresh (see rationale above — comfort_floor_crossing_time must never lag).
        held_plan = dict(raw_plan)
        held_plan["nat_vent_cutoff"] = previous_plan.get("nat_vent_cutoff")
        held_plan["nat_vent_cutoff_reason"] = previous_reason
        held_plan["evening_open_time"] = previous_plan.get("evening_open_time")
        # Issue #1231: the flag describes the held cutoff, so it is held with it (the engine reads the pair).
        held_plan["nat_vent_cutoff_already_reached"] = previous_plan.get("nat_vent_cutoff_already_reached", False)
        return held_plan

    def predict_nat_vent_start(
        self, now: datetime, c: DayClassification | None
    ) -> tuple[datetime | None, float | None]:
        """The engine's own prediction of when a nat-vent / whole-house-fan session would start (Issue #528).

        Also read by ``StatusLive.next_automation_action`` (Issue #1230 R3b): the operation timeline carries
        this start as a ``NAT_VENT_START`` step so the Next Automation card reads it from the timeline, and the legacy
        degraded path below calls the same helper. Uses the real activation gate
        (``natural_vent.nat_vent_start_decision``) on the forecast temperatures; withheld unless a sensor reads open
        (nat-vent cannot start with everything closed).
        """
        ae = self.host.engine
        _predicted_indoor = self.host.predicted_indoor()
        _nv_after = now
        _nv_grace_known = True
        if ae._grace_active is True:
            _nv_grace_end = dt_util.parse_datetime(ae._grace_end_time) if isinstance(ae._grace_end_time, str) else None
            if isinstance(_nv_grace_end, datetime):
                try:
                    _nv_after = max(now, _nv_grace_end)
                except TypeError:  # naive vs aware mismatch: cannot order them, so do not guess
                    _nv_grace_known = False
            else:
                _nv_grace_known = False
        # Issue #1205: the occupant's fan-off hold keeps its own deadline and outlives the grace that
        # carried it (a thermostat override can replace that grace), and fan_owner.activate() refuses every
        # CA start until then, so the scan cannot start before the hold ends either.
        _nv_hold_until = getattr(ae.fan_owner, "off_hold_until", None)
        if isinstance(_nv_hold_until, datetime):
            try:
                _nv_after = max(_nv_after, _nv_hold_until)
            except TypeError:  # naive vs aware mismatch: cannot order them, so do not guess
                _nv_grace_known = False
        if (
            self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) != FAN_MODE_DISABLED
            and not ae.natural_vent.active
            and _nv_grace_known
            # Issue #1299: a sensor must READ open (not dark). A pause held only by a dark sensor (last reading
            # open, #1181) keeps HVAC off but never starts a fan (natural_vent.no_live_open_sensor_for_start(), #1289),
            # so ``is_paused_by_door`` alone no longer qualifies. A window still inside its delay does: it starts at
            # the delay's end, before any forecast-grid time this scan can return.
            and self.host.any_sensor_open()
            and _predicted_indoor
            # Issue #1691 (review B4): future hours have no humidity, so the prediction asks no humid-air guard; while
            # the live guard blocks (the best forecast for the next hours), the card promises no fan start at all.
            and getattr(self.host.decide_sync(ae.fan_limits.humid_air_verdict), "blocks", False) is not True
            # Issue #1867: no fan start promised while the "Outdoor air not suitable" entity is on (the engine's read)
            and getattr(getattr(ae, "fan_limits", None), "outdoor_air_blocked", lambda: False)() is not True
        ):
            # Issue #1876 A-F6: in the sleep window the live start reads the sleep-window sensor (the bedroom when
            # one is configured), so the predicted curve is read there too: shifted by the bedroom-vs-main difference.
            _sleep_offset = 0.0
            if self.host.config.get("sleep_indoor_temp_entity"):
                _bed_now = ae.sleep_comfort_temp_f()
                _main_now = self.host.main_sensor_f()
                if _bed_now is not None and _main_now is not None:
                    _sleep_offset = float(_bed_now) - float(_main_now)

            def _nat_vent_gate_comparator(ts: datetime, outdoor: float, indoor: float) -> bool:
                if _sleep_offset and _in_sleep_window(ts, self.host.config):
                    indoor = indoor + _sleep_offset
                # Issue #1142 (step 7): the engine's own "may a fan session start?" question, asked as of ``ts`` on
                # the forecast temperatures -- the same nat-vent FSM answer the engine acts on (full gate, soft start,
                # a fan exists, forecast-peak / thermal-floor guards, lockout, override), so this card never promises
                # a start the engine will veto and does not miss a soft start. The humid-air guard is the exception:
                # it is not asked per future hour (no forecast humidity) but as the live verdict above (Issue #1691).
                _t = self.host.decide_sync(
                    ae.natural_vent.nat_vent_start_decision,
                    NAT_VENT_START_PREDICTION,
                    indoor=indoor,
                    outdoor=outdoor,
                    at=ts,
                    facts_at=ts,
                )
                _starts = _t.to_state in (
                    NatVentLifecycleState.ACTIVE_FULL_GATE,
                    NatVentLifecycleState.ACTIVE_SOFT_START,
                )
                if _starts:
                    # Issue #1876: the engine would start this session idle (sleep window, below the on-point)
                    _idle_starts[ts] = _t.fan_should_be_active is False
                return _starts

            _idle_starts: dict[datetime, bool] = {}
            _nat_vent_outdoor_curve = self.host.outdoor_curve(c)
            _nat_vent_dt = find_temperature_crossing(
                _predicted_indoor, _nat_vent_outdoor_curve, _nat_vent_gate_comparator, after=_nv_after
            )
            _fan_starts_at = (
                ae.natural_vent.nat_vent_band_now(_nat_vent_dt).on  # the band at that start (night or day, #1879)
                if _nat_vent_dt is not None and _idle_starts.get(_nat_vent_dt)
                else None
            )
            return _nat_vent_dt, _fan_starts_at
        return None, None

    # ---- the outdoor air now ----

    def apply_outdoor_gate(self) -> None:
        """Gate windows_recommended against the live outdoor/indoor readings (Issues #111, #1211).

        The classifier decides ``windows_recommended`` from the day's FORECAST range (the shared
        ``outdoor_air_helps`` rule). This method clears the flag when the air outside right now would move
        the house the wrong way:
          - outdoor > comfort_cool -> opening windows would overheat the house;
          - indoor known: ``outdoor_direction_ok`` (stage B of the shared rule) -- a house below the floor needs
            warmer air, a house above the ceiling cooler air. Replaces the old "outdoor more than 15 F below
            the floor" cutoff, which ignored the house entirely (Issue #1211, owner decision O3);
          - no indoor reading: the old extreme-cold cutoff (``_WINDOWS_EXTREME_COLD_MARGIN``) still applies;
          - otherwise the humid-air guard (Issue #1692, ``host.humid_blocks``): outdoor dew point at or above the
            ceiling, or outdoor air wetter than the house. Learning's window-compliance day and the chart's
            ``windows_recommended`` follow (a humid night is not a window night).

        Only ever clears (the next classification restores it), so the 5-minute tick cannot flap it back on.
        Clearing it ends the planned window period, so the pause-only reconcile is scheduled (O4).

        Called after every classify_day() in _async_update_data() and async_send_briefing(). No-op when
        classification is None, windows_recommended is already False, or outdoor temp is unavailable.
        """
        c = self.host.classification
        if c is None or not c.windows_recommended:
            return

        if self.host.outdoor_air_blocked():
            # Issue #1867 (owner decision): the user's "Outdoor air not suitable" entity is on: no window advice,
            # whatever the temperatures. Like the humid-air guard it only clears; the next classification restores it.
            _LOGGER.info("Window advice withdrawn: outdoor air not suitable (zone=%s)", self.host.log_id)
            c.windows_recommended = False
            self.host.check_planned_window_end()
            return

        _bed = self.bedtime_advice()
        if _bed is not None and _bed.close_before_bed:
            # Issue #1876: with the windows open the bedroom would reach the sleep floor before morning, so tonight is
            # not a window night. Like the guards above it only clears; the next classification restores it.
            _LOGGER.info(
                "Window advice withdrawn: open windows would take the bedroom to about %.1f°F by morning (zone=%s)",
                _bed.projected_wake_f or 0.0,
                self.host.log_id,
            )
            c.windows_recommended = False
            self.host.check_planned_window_end()
            return

        outdoor = self.host.outdoor_temp
        if outdoor is None:
            return  # No current data — keep classifier's recommendation

        comfort_cool = float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL))
        comfort_heat = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
        indoor = self.host.indoor_temp()

        reason: str | None = None
        if outdoor > comfort_cool:
            reason = f"outdoor {outdoor:.1f}°F above comfort_cool {comfort_cool:.1f}°F"
        elif indoor is not None:
            if not outdoor_direction_ok(outdoor, indoor, comfort_heat, comfort_cool):
                reason = f"outdoor {outdoor:.1f}°F would move indoor {indoor:.1f}°F the wrong way"
        elif outdoor < comfort_heat - _WINDOWS_EXTREME_COLD_MARGIN:
            reason = (
                f"outdoor {outdoor:.1f}°F below extreme-cold threshold "
                f"{comfort_heat - _WINDOWS_EXTREME_COLD_MARGIN:.1f}°F (no indoor reading)"
            )
        if reason is None:
            # Issue #1692 (plan #1507 H1): the same humid-air verdict the fan starts read. A humid night is not a
            # window night: the advice is withdrawn, which also ends the planned window period (intended).
            humid = self.host.humid_blocks()
            if humid is not None:
                _LOGGER.info(
                    "Window advice withdrawn: humid outside reason=%s outdoor_dp=%s indoor_dp=%s ceiling=%s",
                    humid.reason,
                    fmt_dp_log(humid.outdoor_dp_f),
                    fmt_dp_log(humid.indoor_dp_f),
                    fmt_dp_log(humid.ceiling_f),
                )
                c.windows_recommended = False
                self.host.check_planned_window_end()
            return
        _LOGGER.debug("windows_recommended → False: %s", reason)
        c.windows_recommended = False
        self.host.check_planned_window_end()

    # ---- the notices ----

    def tick(self) -> None:
        """Every 5 minutes, after the dew-point sample: the close-the-windows notices. Never raises."""
        self._tick_humid_notice(dt_util.now())
        self._tick_bedtime_notice(dt_util.now())

    def _tick_humid_notice(self, now: datetime) -> None:
        """Tell the occupant once to close the windows when humid air is coming in (Issue #1692). Never raises.

        Occupant view: the windows are open on a muggy night; the thermostat stays off while they are open (rule 3)
        and no new fan session starts, so the house only gets stickier. One push: "Humid outside (dew point X): close
        the windows and the AC will take over." when the thermostat can cool and the mode Climate Advisor returns to is
        cool / heat_cool (``_humid_notice_cools``), else "... close the windows to keep the moisture out."

        - Once per episode: the guard blocking with a window open past its delay. A new episode waits
          ``HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES`` after the last notice; one held back by that interval is sent
          when it runs out if the window is still open. The spacing is in memory only: a restart can send one more.
        - One close-the-windows push per window-open episode: during a ventilation session the blower advice
          (``natural_vent.close_windows_advised``, #1142 D7, re-armed per session) and this notice share the engine's
          flag, so whichever goes out first stands for both.
        - Sent while Climate Advisor's own fan / nat-vent session is still running (a running session is kept, #1691
          D4): humid air is the reason to close; closing then stops the fan (sealed-house stop) and the thermostat
          resumes.
        - Not while away or on vacation (``automation.close_windows_advice_deferred``, shared with the blower advice).
        Called on the 5-minute tick after the dew-point sample. The Status line is #1691's ``humid_air_guard`` (read
        live by the status API, ``api.humid_air_view``), which also says the window advice is withheld.
        """
        try:
            humid = self.host.humid_blocks(now)
            if humid is None or humid.outdoor_dp_f is None or not self.host.any_sensor_settled_open():
                self._humid_notice_episode = False
                return
            if self._humid_notice_episode:
                return
            if self.host.settling or close_windows_advice_deferred(self.host.occupancy_mode):
                return
            ae = self.host.engine
            # Issue #1876 (B-F4): the one close-the-windows gate shared with the blower and bedtime pushes.
            refusal = close_windows_notice_refusal(ae, "humid", now) if ae is not None else None
            if refusal == "session_advised":
                self._humid_notice_episode = True  # the session's close-windows push already asked this episode
                _LOGGER.info(
                    "Humid-window notice skipped: close-windows advice already sent outdoor_dp=%s",
                    fmt_dp_log(humid.outdoor_dp_f),
                )
                return
            if refusal is not None:
                return  # another close-the-windows push went out within the hour; sent when that runs out
            last = self._humid_notice_last_at
            if (
                isinstance(last, datetime)
                and seconds_since(last, now=now) < HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES * 60
            ):
                return
            self._humid_notice_episode = True
            self._humid_notice_last_at = now
            unit = self.host.config.get("temp_unit", "fahrenheit")
            cools = self._humid_notice_cools()
            _LOGGER.info(
                "Humid-window notice sent: reason=%s outdoor_dp=%s indoor_dp=%s ceiling=%s ac_takes_over=%s",
                humid.reason,
                fmt_dp_log(humid.outdoor_dp_f),
                fmt_dp_log(humid.indoor_dp_f),
                fmt_dp_log(humid.ceiling_f),
                cools,
            )
            self._send_close_windows_notice(
                "humid",
                now,
                title=i18n.Msg("notify.title.humid_windows_close"),
                message=i18n.Msg(
                    "notify.humid_windows_close" if cools else "notify.humid_windows_close_neutral",
                    dew_point=i18n.Temp(float(humid.outdoor_dp_f), unit),
                ),
                event_type="humid_windows_close_notice",
                payload={
                    "reason": humid.reason,
                    # Issue #1691's field names (internal °F, 0.1 °F like ``nat_vent_humid_skip``)
                    "outdoor_dew_point": round(float(humid.outdoor_dp_f), 1),
                    "indoor_dew_point": round(float(humid.indoor_dp_f), 1) if humid.indoor_dp_f is not None else None,
                    "ceiling": humid.ceiling_f,
                    "ac_takes_over": cools,
                },
            )
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("humid-window notice check failed", exc_info=True)

    def _humid_notice_cools(self) -> bool:
        """Whether "the AC will take over" is true once the windows close (Issue #1692): the thermostat can cool and the
        mode it returns to is cool / heat_cool (the live mode, else the one the door/window pause or the fan session
        interrupted, else the active edge of the comfort band the engine arms then: the ceiling = cool). A heat-only
        thermostat, or one heating, gets the neutral wording."""
        ae: AutomationEngine | None = self.host.engine  # None on a partially built coordinator (tests)
        if ae is None:
            return False
        try:
            # Issue #1546: with a second thermostat, either source can cool
            caps = (
                ae._source_capabilities() if self.host.sources.router is not None else ae._get_thermostat_capabilities()
            )
            if caps is not None and caps.supports_heat and not caps.supports_cool:
                return False
            mode = self.host.thermostat_mode()
            if mode in (None, "off"):
                mode = (ae._pre_pause_mode if ae._paused_by_door else None) or getattr(
                    ae.fan_owner, "pre_fan_hvac_mode", None
                )
            if mode in (None, "off"):
                # N1: a blower (hvac_fan) session holds the thermostat Off with no recorded prior mode. Once the
                # windows close the engine arms the day's comfort band, so its active edge says what will run.
                c = self.host.classification
                band = self.host.decide_sync(ae._resolved_comfort_band, c) if c is not None else None
                mode = "cool" if getattr(band, "active", None) == "ceiling" else None
            return mode in ("cool", "heat_cool")
        except Exception:  # noqa: BLE001 - the wording falls back to the neutral sentence
            return False

    # ---- before bed ----

    def bedtime_advice(self, now: datetime | None = None, *, log: bool = True) -> BedtimeWindowAdvice | None:
        """Will open windows take the bedroom below the sleep floor before morning? (Issue #1876). Never raises.

        None outside the bedtime period (``BEDTIME_WINDOW_ADVICE_LEAD_MINUTES`` before the sleep time until wake),
        while away / on vacation, and with no engine or no wake time. Computed whether or not windows are recommended
        or open (the surfaces decide what to say: withdraw an invitation to open, or ask to close). Otherwise
        ``bedtime_window_advice.decide_bedtime_window_advice`` on: the sleep-window
        comfort sensor (the bedroom when configured), the forecast low between now and wake, the learned open-window
        rate (``k_vent_window``, else the slow default), the sleep floor and the cooling-need permit. Advice only.
        """
        try:
            ae = self.host.engine
            c = self.host.classification
            if ae is None or c is None or close_windows_advice_deferred(self.host.occupancy_mode):
                return None
            now = now or dt_util.now()
            wake = next_schedule_event(self.host.config, CONF_WAKE_TIME, now)
            bed = next_schedule_event(self.host.config, CONF_SLEEP_TIME, now)
            if wake is None or bed is None:
                return None
            asleep = _in_sleep_window(now, self.host.config)
            if not asleep and (bed - now).total_seconds() > BEDTIME_WINDOW_ADVICE_LEAD_MINUTES * 60:
                return None
            hours_to_wake = (wake - now).total_seconds() / 3600.0
            overnight = self.host.forecast_temps(now - timedelta(hours=1), wake)
            low = min(overnight) if overnight else (c.tomorrow_low if wake.date() > now.date() else c.today_low)
            comfort_heat = float(self.host.config.get("comfort_heat", DEFAULT_COMFORT_HEAT))
            bedroom = ae.sleep_comfort_temp_f()
            # Issue #1876 (review A-F2/B-F1): the start gate's ONE cooling-need predicate with the same margin, the band
            # the gate reads at this moment and the same facts forecast, so the advice and a fan start never disagree.
            facts = ae._facts(now)
            # The gate's own band and cool edge at this moment (#1872: the away/vacation edge while nobody is home).
            _gate_band, _gate_cool = ae.natural_vent.nat_vent_start_band(now)
            high = facts.forecast_high_24h if facts.forecast_high_24h is not None else facts.day_high_max
            advice = decide_bedtime_window_advice(
                BedtimeWindowInputs(
                    bedroom_f=bedroom,
                    overnight_low_f=float(low) if low is not None else None,
                    hours_to_wake=hours_to_wake,
                    sleep_floor_f=float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat)),
                    rate=resolve_vent_rate(ae._control_model(), mode=VENT_MODE_WINDOW),
                    cooling_needed=nat_vent_cooling_need(
                        indoor=bedroom,
                        band=_gate_band,
                        comfort_cool=_gate_cool,
                        forecast_high_24h=facts.forecast_high_24h,
                        day_high_max=facts.day_high_max,
                    ),
                )
            )
            _key = (advice.outcome, round(advice.projected_wake_f, 1) if advice.projected_wake_f is not None else None)
            if log and _key != self._bedtime_advice_logged:
                self._bedtime_advice_logged = _key
                _LOGGER.info(
                    "Bedtime window advice: outcome=%s bedroom=%s overnight_low=%s hours_to_wake=%.2f "
                    "projected_wake=%s hours_to_floor=%s forecast_high=%s (zone=%s)",
                    advice.outcome,
                    bedroom,
                    low,
                    hours_to_wake,
                    f"{advice.projected_wake_f:.2f}" if advice.projected_wake_f is not None else None,
                    f"{advice.hours_to_floor:.2f}" if advice.hours_to_floor is not None else None,
                    high,
                    self.host.log_id,
                )
            return advice
        except Exception:  # noqa: BLE001 - advice never breaks a surface or the tick
            _LOGGER.debug("bedtime window advice unavailable", exc_info=True)
            return None

    def bedtime_advice_holds_at(self, now: datetime) -> bool:
        """The engine's start veto (Issue #1876): the projection says close up at ``now`` (no logging)."""
        advice = self.bedtime_advice(now, log=False)
        return advice is not None and advice.close_before_bed

    def bedtime_close_windows_f(self) -> float | None:
        """The sleep-window room by morning when "close the windows before bed" is the advice now, else None (#1876).

        Review A-F1: only BEFORE bed (never inside the sleep window: a 06:00 briefing on a cold night must not say
        "close before bed") and only when a window is open or the day's forecast would otherwise recommend open windows
        tonight (never on a cold night with everything shut). Inside the night the withdrawal still holds (the
        windows gate, and the Next Action card's "keep the windows closed tonight" when it would invite opening).
        """
        if _in_sleep_window(dt_util.now(), self.host.config):
            return None
        c = self.host.classification
        if not self.host.any_sensor_open() and not (
            c is not None and getattr(c, "forecast_windows_recommended", False)
        ):
            return None
        advice = self.bedtime_advice()
        return advice.projected_wake_f if advice is not None and advice.close_before_bed else None

    def bedtime_room(self) -> str:
        """Which room the bedtime advice names (Issue #1876 A-F6): "bedroom" when a sleep sensor is configured (the
        projection reads it), else "house" (the main reading)."""
        return "bedroom" if self.host.config.get("sleep_indoor_temp_entity") else "house"

    def _tick_bedtime_notice(self, now: datetime) -> None:
        """Tell the occupant once per night to close the windows before bed (Issue #1876). Never raises.

        Sent from 60 minutes before the sleep time until it (never inside the sleep window, review A-F1) when the
        bedtime advice holds and a window is open past its delay. One per night (keyed on the wake date; in memory, so a
        restart can send one more), through the ONE close-the-windows sender and gate shared with the humid and blower
        pushes (``automation.close_windows_notice_refusal`` / ``claim_close_windows_notice``: none within an hour of
        another kind; a humid or blower push earlier in a long session does not mute it).
        Not while away / on vacation (``bedtime_advice``). Called on the 5-minute tick.
        """
        try:
            if self.host.settling or not self.host.any_sensor_settled_open():
                return
            if _in_sleep_window(now, self.host.config):
                return
            advice = self.bedtime_advice(now)
            if advice is None or not advice.close_before_bed or advice.projected_wake_f is None:
                return
            wake = next_schedule_event(self.host.config, CONF_WAKE_TIME, now)
            night = wake.date().isoformat() if wake is not None else None
            ae = self.host.engine
            if night is None or night == self._bedtime_notice_night or ae is None:
                return
            refusal = close_windows_notice_refusal(ae, "bedtime", now)  # never "session_advised" for bedtime (C5)
            if refusal is not None:
                return  # another close-the-windows push went out within the hour; asked again when that runs out
            self._bedtime_notice_night = night
            unit = self.host.config.get("temp_unit", "fahrenheit")
            room = self.bedtime_room()
            _LOGGER.info(
                "Bedtime close-windows notice sent: projected_wake=%.2f hours_to_floor=%s night=%s (zone=%s)",
                advice.projected_wake_f,
                f"{advice.hours_to_floor:.2f}" if advice.hours_to_floor is not None else None,
                night,
                self.host.log_id,
            )
            self._send_close_windows_notice(
                "bedtime",
                now,
                title=i18n.Msg("notify.title.bedtime_close_windows"),
                message=i18n.Msg(
                    "notify.bedtime_close_windows", room=room, temp=i18n.Temp(float(advice.projected_wake_f), unit)
                ),
                event_type="bedtime_close_windows_advised",
                payload={
                    "bedroom": ae.sleep_comfort_temp_f(),
                    "projected_wake": round(float(advice.projected_wake_f), 1),
                    "sleep_floor": float(
                        self.host.config.get(CONF_SLEEP_HEAT, self.host.config.get("comfort_heat", 0.0))
                    ),
                    "room": room,
                },
            )
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("bedtime close-windows notice check failed", exc_info=True)

    def _send_close_windows_notice(
        self,
        kind: str,
        now: datetime,
        *,
        title: i18n.Msg,
        message: i18n.Msg,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        """The zone's ONE close-the-windows sender (Issue #1876 B-F4), for the humid and bedtime pushes: records
        the push in the shared gate (``automation.claim_close_windows_notice``, read by the engine's blower advice
        too), writes the Activity row and sends the push (``door_window_pause`` preference, no email)."""
        ae = self.host.engine
        if ae is not None:
            claim_close_windows_notice(ae, kind, now)
        self.host.emit_event(event_type, payload)
        self.host.notify(title, message, "door_window_pause", email=False)
