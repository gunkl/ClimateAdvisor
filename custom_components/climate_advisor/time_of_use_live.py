"""High-cost periods in the running zone: time-of-use schedules, the bank before them and what happens during them.

Occupant view: before a high-cost period the house is pre-heated or pre-cooled (the "bank"), so the equipment can rest
while power is expensive; during it a schedule can also lower the heating or switch it off to the safe temperature.
While nobody is home the bank is smaller and the away temperatures are widened for the period instead.

``scheduler`` decides from the schedules (which apply, when to start the bank, what target); ``tou_hours`` reads hours
that come from Home Assistant; ``peak_arrival`` knows whether someone came home during a period. This module knows the
zone: it resolves the schedules once per cycle, keeps the answer everybody else reads, starts and ends banks and periods
on time, and says what happened.

The coordinator asks for some steps at a fixed place in its cycle, because their order matters:

* ``resolve`` runs before the forecast and before the zone's temperatures are worked out, so both see this cycle's
  answer;
* ``bank_owns_setpoint`` goes into the regular temperature pass, which then writes no band edge first;
* ``async_apply_bank`` runs after that pass, so the bank target is the last word of the cycle;
* ``async_check`` runs every five minutes.

Every write goes through the engine, so doors, manual changes and the fans keep their precedence. All readers are
read-only and may be called from the chart's worker thread.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import i18n
from .arrival_window import arrival_span
from .automation import OccupancyBankWrite
from .comfort_band import (
    BAND_CONTEXT_TOU_PEAK_LOWER,
    BAND_CONTEXT_TOU_PEAK_OFF,
    TOU_PEAK_BAND_CONTEXTS,
    ComfortBand,
    resolve_active_band,
)
from .const import OCCUPANCY_AWAY, OCCUPANCY_VACATION
from .current_hold import TouBankHold
from .engine_inputs import TOU_AV_INACTIVE, TOU_PEAK_NONE, TouAvWindow, TouPeak
from .hvac_command_result import HvacCommandResult
from .peak_arrival import STATE_KEY, PeakArrival
from .scheduler import (
    COST_TAG_HIGH,
    Schedule,
    TOUPhase,
    coming_high_periods,
    filter_schedules,
    has_window_from,
    peak_edges,
    resolve_active_schedules,
    resolve_tou_away_vacation_phase,
    resolve_tou_phase,
    schedule_from_dict,
    schedule_skip_list,
    schedule_skip_sentence,
)
from .temperature import read_state_temp_f
from .tou_hours import TouHoursWatch
from .zone_part import ZonePart

if TYPE_CHECKING:
    from homeassistant.core import Event

    from .automation import AutomationEngine
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

#: Issue #2098: how far ahead the assistant is told the high-cost periods (a weekday schedule spans a long weekend).
HIGH_COST_HOURS_AHEAD = timedelta(days=7)


class TimeOfUseLive(ZonePart):
    """One zone's high-cost schedules: resolved every cycle, started and ended on time by three timers."""

    state_key = STATE_KEY  # only whether the house is empty and an arrival are saved; the rest is worked out again

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        # Resolved once per cycle and kept (not recomputed per request), so the chart, Status, the briefing and the
        # assistant all see the same answer (Issue #786).
        self._phase: Any = None
        self._active_period: Any = None
        # Issues #1558/#1565: this cycle's schedule filter (which schedules apply, which are skipped and why), the
        # skipped schedules' active window (display only: never read by banking), the last filter state logged, the
        # stored records that could not be read, and the condition-entity listeners.
        self._filter: Any = None
        self._skipped_period: Any = None
        self._filter_logged: tuple[Any, ...] | None = None
        self._unreadable_logged: tuple[Any, ...] | None = None
        self._unsub_conditions: list[Callable[[], None]] = []
        self._schedules: tuple[Schedule, ...] = ()  # the ones that apply this cycle
        self._hours_watch: TouHoursWatch | None = None  # Issue #891: schedules whose hours come from an entity
        self._arrivals = PeakArrival()  # Issue #1984: whether someone came home during a high-cost period
        # Issue #1066 (review fix 1): sticky key of the TOU precondition window last pushed to the engine
        # (schedule_id, schedule_start, mode, away/vacation class). Not persisted: cleared on restart.
        self._bank_sticky: tuple[Any, ...] | None = None
        # Issue #1410 (C23): the Away/Vacation split resolved when its bank window opened, reused (same target and
        # widening) until the period ends or the occupancy, schedule, setback edge or thermostat step changes. Not
        # persisted: the first cycle after a restart re-derives it once and freezes that.
        self._away_frozen: Any = None
        self._away_window: TouAvWindow = TOU_AV_INACTIVE  # the active Away/Vacation window (Issue #899)
        self._bank_written: tuple[Any, ...] | None = None  # Issue #1395: the bank the thermostat accepted last
        self._limit_noted: tuple[Any, ...] | None = None  # Issue #1984: once per bank a schedule's limit shaped
        # Phase 3d (Investigation D): dedup guard for the tou_schedule_window_active Activity Record event, so it is
        # recorded once per window-becomes-active transition rather than once every 30-min cycle.
        self._active_noted: Any = False  # Issues #1558/#1565: the (ids, applied) key last recorded
        # Issue #899: precise T_start guard timer for away/vacation TOU pre-conditioning — stops precool/preheat
        # exactly when the TOU window begins, rather than waiting up to 30 minutes for the next regular cycle.
        self._away_start_cancel: Callable[[], None] | None = None
        self._away_start_at: datetime | None = None
        # Issue #1405: the Home/Guest mirror of the T_start guard timer (the bank ends at the cost window's start).
        self._home_end_cancel: Callable[[], None] | None = None
        self._home_end_key: tuple[Any, ...] | None = None
        # Issue #1984 (part B): the high-cost period edge timer and the last period band the checks re-applied (once
        # per period and band).
        self._edge_cancel: Callable[[], None] | None = None
        self._edge_at: datetime | None = None
        self._period_applied: tuple[Any, ...] | None = None
        self._floor_noted: tuple[Any, ...] | None = None  # Issue #1984 (part C): once per Off period
        # Issue #899: cycle-summary observability (snapshot-and-diff of the existing hvac_runtime_minutes/fan-runtime
        # counters across one TOU window's active span).
        self._away_was_active = False
        self._away_hvac_start: float | None = None
        self._away_fan_start: float | None = None
        self._away_schedule_id: str | None = None
        self._away_delta: float | None = None

    # ---- what the rest of Climate Advisor asks ----

    @property
    def phase(self) -> Any:
        """The bank before the next high-cost period as resolved this cycle (``scheduler.TOUPhaseResolution``)."""
        return self._phase

    @property
    def away_window(self) -> TouAvWindow:
        """The high-cost period that widens the away temperatures now; it reaches the engine with its facts."""
        return self._away_window

    def peak_at(self, at: datetime | None = None) -> TouPeak:
        """The high-cost period in force at ``at`` (default now) and what its schedule does during it (Issue #1984,
        part B): ``scheduler.peak_at`` over the schedules that apply this cycle (``filter_schedules().kept``, so a
        skipped schedule never adjusts the band). ``TOU_PEAK_NONE`` outside a period or for a Normal one. Read live at
        each call, so the edge timer that fires at the start or end sees the new answer at once. Never raises."""
        schedules = self._schedules
        if not schedules:
            return TOU_PEAK_NONE
        try:
            return self._arrivals.peak_at(schedules, at if at is not None else dt_util.now())
        except Exception:  # noqa: BLE001 - a bad schedule never breaks a decision: the band as usual
            _LOGGER.debug("TOU period reader failed", exc_info=True)
            return TOU_PEAK_NONE

    def peak_windows(self, now: datetime, horizon: timedelta) -> tuple[TouPeak, ...]:
        """The non-Normal high-cost periods under way or starting within ``horizon`` (Issue #1984): the plan's steps
        and the chart's band. Never raises."""
        schedules = self._schedules
        if not schedules:
            return ()
        try:
            return self._arrivals.windows(schedules, now, horizon)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("TOU period windows unavailable", exc_info=True)
            return ()

    def relaxed_peak(self) -> TouPeak | None:
        """The high-cost period in force that is back to the usual temperatures because someone came home (Issue #1984),
        or None: what Status and the assistant say. Never raises."""
        try:
            return self._arrivals.relaxed_peak(self._schedules, dt_util.now())
        except Exception:  # noqa: BLE001
            return None

    def lowered_edge(self, mode: str) -> float | None:
        """The heating (``mode`` heat) or cooling edge a "Lower" high-cost period holds right now (°F), or None when
        no such period lowers the band in force (Issue #1984). The engine's own band resolver
        (``resolve_active_band``, the call ``_resolved_comfort_band`` makes) asked about now with the period in force:
        a pure read, so Status, the assistant and the promise reading never change engine state. Never raises."""
        return self._held_edge(mode, BAND_CONTEXT_TOU_PEAK_LOWER)

    def off_edge(self, mode: str) -> float | None:
        """The safe temperature a high-cost period set to Off holds the heating (``mode`` heat) or cooling edge at
        right now (°F), or None when no such period holds the band in force (Issue #1984, part C). Same read as
        ``lowered_edge``. Never raises."""
        return self._held_edge(mode, BAND_CONTEXT_TOU_PEAK_OFF)

    def peak_holds(self, mode: str) -> bool:
        """Whether a period set to Lower or Off holds the ``mode`` edge now."""
        return self.lowered_edge(mode) is not None or self.off_edge(mode) is not None

    def _held_edge(self, mode: str, context: str) -> float | None:
        """The ``mode`` edge of the band a high-cost period gives now when that band's context is ``context``."""
        ae = getattr(self.host, "engine", None)
        c = getattr(self.host, "classification", None)
        now = dt_util.now()
        peak = self.peak_at(now)
        if c is None or not peak.covers(now):
            return None
        try:
            band = resolve_active_band(
                c,
                self.host.config,
                occupancy_mode=self.host.occupancy_mode,
                now=now,
                # Part C: Off reaches Away / Vacation too, past their widened edge (#899), as the engine arms it
                tou_expansion_f=(
                    self._away_window.expansion_f
                    if self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
                    else 0.0
                ),
                stopped_early=ae is not None and ae.radiator.stop_early_active(now) is True,
                tou_peak=peak,
                # The hold the engine arms now (#1985): a "When away" Off hold reads as its own line, not this one
                safety_hold=self.host.safety_hold_now(now),
            )
        except Exception:  # noqa: BLE001 - Status falls back to the plain high-cost line
            return None
        if getattr(band, "context", "") != context:
            return None
        return float(band.floor if mode == "heat" else band.ceiling)

    def high_cost_hours_ahead(self) -> dict[str, Any] | None:
        """Issue #2098: the high-cost periods under way or coming in the next week, for the assistant. ``periods``:
        ``(start, end)`` in time order; ``typed_backup``: a schedule's source of hours cannot be read, so its typed days
        and times apply. None when no high-cost schedule applies now. Read-only."""
        kept = [s for s in self._schedules if s.cost_tag == COST_TAG_HIGH]
        if not kept:
            return None
        return {
            "periods": [
                (dt_util.as_local(start), dt_util.as_local(end))
                for start, end in coming_high_periods(kept, dt_util.now(), HIGH_COST_HOURS_AHEAD)
            ],
            "from_entity": any(s.hours is not None for s in kept),
            "typed_backup": any(s.hours_entity and s.hours is None for s in kept),
        }

    def bank_owns_setpoint(self) -> bool:
        """Issue #1393/#1395: this cycle's resolved time-of-use phase is ``PRECONDITIONING`` (Home/Guest bank, or the
        Away/Vacation split-delta bank), so ``async_apply_bank()`` writes the bank target right after
        ``apply_classification()`` and that pass must not write a band edge first."""
        resolution = self._phase
        if not (resolution is not None and resolution.phase == TOUPhase.PRECONDITIONING):
            return False
        # Issue #1699: a bank in a family the zone cannot use now is suppressed, so it owns nothing and the band pass
        # must write the band edge (otherwise nothing is written for the whole pre-conditioning window).
        return self.bank_allowed(getattr(resolution, "mode", None))

    def bank_allowed(self, mode: Any) -> bool:
        """Issue #1699: the engine allows a bank in ``mode``'s family now (no lockout / season / missing equipment)."""
        engine = getattr(self.host, "engine", None)
        fn = getattr(engine, "_zone_bank_allowed", None) if engine is not None else None
        if fn is None:
            return True
        try:
            return fn(mode) is not False
        except Exception:  # noqa: BLE001 - never lose the bank to a capability fault
            return True

    def bank_in_force(self, now: datetime) -> Any | None:
        """CONTROL (Issues #1404/#1409): this cycle's time-of-use resolution when its bank owns the thermostat at
        ``now``, else None. Owns = the phase is ``PRECONDITIONING`` with a heat/cool target, ``now`` is inside
        ``[precondition_start, schedule_start)``, and the bank gates pass (``AutomationEngine.tou_bank_gates_pass()``:
        no unconfirmed or confirmed manual change, door/window pause, nat-vent or whole-house fan, settled-open sensor,
        blower session). Read-only. The occupancy-change bank write (``occupancy_bank_write``) and the display
        resolver (``bank_hold`` -> ``current_hold``) both read it; display reads control, never the reverse."""
        res = self._phase
        if (
            res is None
            or res.phase != TOUPhase.PRECONDITIONING
            or res.target is None
            or res.mode not in ("cool", "heat")
            or res.schedule_start is None
            or res.precondition_start is None
        ):
            return None
        try:
            if not res.precondition_start <= now < res.schedule_start:
                return None
        except TypeError:  # naive vs aware mix: do not guess
            return None
        ae = self.host.engine
        if ae is None or not ae.tou_bank_gates_pass():
            return None
        if not self.bank_allowed(res.mode):
            return None  # Issue #1699: suppressed (lockout / season / equipment): the schedule band holds
        return res

    def bank_hold(self, now: datetime) -> TouBankHold | None:
        """DISPLAY: the bank that owns the thermostat at ``now`` as a ``TouBankHold`` (Issue #1404), or None; read
        from the control source ``bank_in_force()``."""
        res = self.bank_in_force(now)
        if res is None:
            return None
        period_end = res.window_end if self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) else None
        return TouBankHold(
            target=float(res.target),
            mode=str(res.mode),
            ends=res.schedule_start,
            schedule_id=res.schedule_id,
            period_end=period_end,
        )

    def bank_window(self) -> tuple[datetime, datetime, float, str] | None:
        """Build the ``tou_precondition_window`` tuple ``compute_target_band_schedule()`` expects from the cached
        ``_phase`` (Issue #786), or ``None`` if no upcoming ``high`` schedule was resolved this cycle. Shared by both
        call sites (chart band builder, ODE curve builder) so they always agree — mandatory Chart Coverage rule.
        """
        resolution = self._phase
        if resolution is None or resolution.schedule_id is None:
            return None
        if resolution.target is None or resolution.precondition_start is None:
            return None  # Issue #1984: the schedule's limit leaves nothing to bank, so there is no bank window to draw
        if not self.bank_allowed(resolution.mode):
            # Issue #1544: the bank is suppressed in a family the zone cannot use now (phase 1), so the chart band,
            # the predicted curve and the plan never draw or simulate it: the schedule band holds.
            return None
        return (resolution.precondition_start, resolution.schedule_start, resolution.target, resolution.mode)

    # ---- what Status says ----

    # The part supplies the line and its values; the coordinator decides where it ranks among the other lines.

    def bank_status_params(self) -> dict[str, Any]:
        """The values of the short bank sentence, for when the full one (``current_hold``) is not available."""
        return {"mode": self._phase.mode, "ends": self._ends(self._phase.schedule_start)}

    def high_cost_status(self) -> tuple[str, dict[str, Any]] | None:
        """The Status line (code, values) while a high-cost period is under way, else None.

        Also on a day whose plan neither heats nor cools, so the occupant sees that the schedule was looked at and why
        nothing happens, instead of nothing at all (Investigation D / Phase 3d)."""
        active = self._active_period
        if active is None or active.cost_tag != COST_TAG_HIGH:
            return None
        ends = self._ends(active.schedule_end)
        mode = getattr(self.host.classification, "hvac_mode", None)
        if mode not in ("heat", "cool"):
            return "tou_high_cost_idle", {"ends": ends}
        unit = self.host.config.get("temp_unit", "fahrenheit")
        # Issue #1984 (part B): a "Lower" period names the lowered heating (raised cooling) temperature.
        lowered = self.lowered_edge(mode)
        if lowered is not None:
            return "tou_high_cost_lower", {"ends": ends, "mode": mode, "temp": i18n.Temp(lowered, unit)}
        # Issue #1984 (part C): a period set to Off names the safe temperature heating (cooling) is off to.
        held_at = self.off_edge(mode)
        if held_at is not None:
            return "tou_high_cost_off", {"ends": ends, "mode": mode, "temp": i18n.Temp(held_at, unit)}
        if self.relaxed_peak() is not None:  # Issue #1984: "Go to comfort" after an arrival
            return "tou_high_cost_arrival", {"ends": ends}
        return "tou_high_cost", {"ends": ends}

    def skipped_status_params(self) -> dict[str, Any] | None:
        """The Status values for a high-cost period whose schedules were all skipped, and why (#1558/#1565), or None."""
        skipped = self._skipped_period
        if skipped is None or skipped.cost_tag != COST_TAG_HIGH:
            return None
        return {"ends": self._ends(skipped.schedule_end), "reasons": self._skip_reasons(skipped)}

    def _skip_reasons(self, skipped_resolution: Any) -> i18n.ListOf:
        """Issues #1558/#1565: the reason(s) the covering schedules were skipped, worded once (scheduler)."""
        return schedule_skip_list(
            (reason, None) for s, reason in self._skipped_schedules() if s.id in skipped_resolution.active_schedule_ids
        )

    def _skipped_schedules(self) -> tuple[tuple[Schedule, str], ...]:
        """The schedules that do not apply this cycle, each with why."""
        return self._filter.skipped if self._filter is not None else ()

    @staticmethod
    def _ends(at: datetime | None) -> i18n.Msg | str:
        """ " (ends H:MM AM)" for a period or bank that ends at ``at``, "" when that is not known. Never raises."""
        if not isinstance(at, datetime):
            return ""
        return i18n.Msg("status.part.ends", t=i18n.Time(dt_util.as_local(at)))

    # ---- life cycle ----

    def restore(self, raw: Any) -> None:
        self._arrivals.restore(raw, dt_util.parse_datetime)

    def to_state(self) -> dict[str, Any] | None:
        return self._arrivals.to_state()

    def stop(self) -> None:
        self.cancel_away_start()
        self.cancel_home_end()
        self._cancel_edge()
        self._unwatch_conditions()
        self._stop_hours()

    def watch_conditions(self) -> None:
        """Issue #1565: listen to every TOU schedule's enable entity (schedules change only through a reload, or
        with the main zone of a linked one)."""
        self._unwatch_conditions()
        schedules = self._stored_schedules(self.host.config.get("schedules") or [])
        entities = sorted({s.condition_entity for s in schedules if s.condition_entity})
        for entity_id in entities:
            self._unsub_conditions.append(
                async_track_state_change_event(
                    self.host.hass, entity_id, self.host.scoped(self._async_condition_changed)
                )
            )
        if entities:
            _LOGGER.info("TOU schedule enable entities watched: %s", entities)

    def _unwatch_conditions(self) -> None:
        for unsub in self._unsub_conditions:
            unsub()
        self._unsub_conditions = []

    async def async_start_hours(self) -> None:
        """Issue #891: read and follow every entity a schedule takes its high-cost hours from. None: does nothing."""
        schedules = self._stored_schedules(self.host.config.get("schedules") or [])
        entities = sorted({s.hours_entity for s in schedules if s.hours_entity})
        self._stop_hours()
        if not entities:
            return
        self._hours_watch = TouHoursWatch(self.host.hass, self._on_hours_changed)
        await self._hours_watch.async_start(entities)
        _LOGGER.info("High-cost hours read from: %s", entities)

    def _stop_hours(self) -> None:
        watch = self._hours_watch
        self._hours_watch = None
        if watch is not None:
            watch.unload()

    # ---- someone leaves or comes home ----

    def left(self, setback_at: datetime | None = None) -> None:
        """Everyone left: the schedule's own choice is back (at ``setback_at``, when the away temperatures start)."""
        self._arrivals.left(setback_at)

    def arrived(self, now: datetime) -> None:
        """Someone is home (Issue #1984). Call it before any band is resolved for the new occupancy."""
        self._arrivals.arrived(now)

    # ---- the schedules, or their hours, changed ----

    @callback
    def _on_hours_changed(self, entity_id: str) -> None:
        self.host.spawn(self._async_hours_changed(entity_id))

    async def _async_hours_changed(self, entity_id: str) -> None:
        """Issue #891: the high-cost hours an entity gives changed -- act now, then bring the plan and chart along."""
        await self._async_schedules_changed(f"high-cost hours from {entity_id}")
        await self.host.request_refresh()

    async def _async_condition_changed(self, event: Event) -> None:
        """Issue #1565: a schedule's enable entity changed -- act now, not at the next 30-minute cycle.

        Occupant view: the peak-season helper turning ON during the lead time starts the pre-cool/pre-heat within
        seconds (the 5-minute bank check only opens a bank it already knows about), and during an Away/Vacation
        high-cost period it widens the band at once; turning OFF during a bank (any occupancy) or a widened period
        writes the regular band now instead of keeping the house banked for up to 30 more minutes. A change of
        another schedule's entity never ends or rewrites a healthy bank. Uses the paths that already do each job:
        ``async_apply_bank`` (the bank check's write) and the regular classification pass (the #1405 bank end).
        """
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        if (getattr(old, "state", None)) == (getattr(new, "state", None)):
            return  # attributes only
        _LOGGER.info(
            "TOU schedule enable entity changed: entity=%s %s -> %s; re-resolving the schedules",
            event.data.get("entity_id"),
            getattr(old, "state", None),
            getattr(new, "state", None),
        )
        await self._async_schedules_changed("enable entity")

    async def _async_schedules_changed(self, source: str) -> None:
        """Which schedules apply, or their hours, changed: resolve again and write only what that changes."""
        if self.host.engine is None or self.host.classification is None:
            return
        if self.host.starting_up(f"time-of-use schedule {source}"):
            return
        now = dt_util.now()
        before = self._phase
        peak_before = self.peak_at(now)  # Issue #1984
        bank_before = self.bank_in_force(now) is not None
        widening_before = self._widening(before, now)
        self.resolve()
        after = self._phase
        skipped_ids = {s.id for s, _r in self._skipped_schedules()}
        # Only the schedule that was banking/widening becoming skipped, or its period moving or going (Issue #891),
        # ends it -- not another schedule's entity, and not a resolve that lands in a lead-window gap (the regular
        # cycle handles those, as before).
        own_schedule_skipped = before is not None and (
            getattr(before, "schedule_id", None) in skipped_ids or self._period_gone(before)
        )
        widening_after = self._widening(after, now)
        if after is not None and after.phase == TOUPhase.PRECONDITIONING:
            same_bank = (
                before is not None
                and before.phase == TOUPhase.PRECONDITIONING
                and (before.schedule_id, before.schedule_start) == (after.schedule_id, after.schedule_start)
            )
            if not (same_bank and self._holds_bank(after)):  # a healthy bank is never rewritten
                await self.async_apply_bank()
        elif (bank_before or widening_before) and own_schedule_skipped:
            await self.host.apply_band()  # the bank/widening stops applying: band now
        elif widening_after and not widening_before:
            await self.host.apply_band()  # an Away/Vacation period starts applying: widen
        elif self.peak_at(now) != peak_before:
            # Issue #1984: a "Lower" (or "Off") period starts or stops applying (its enable entity): the band now
            await self.async_check_period(source=source)
        self.host.refresh_cards()

    def _period_gone(self, res: Any) -> bool:
        """Issue #891: the high-cost period ``res`` prepared for no longer begins when it did, or is off the list."""
        start = getattr(res, "schedule_start", None)
        own = next((s for s in self._schedules if s.id == getattr(res, "schedule_id", None)), None)
        return own is not None and start is not None and not has_window_from(own, start)

    @staticmethod
    def _in_progress(res: Any, now: datetime) -> bool:
        """The resolved high-cost period (``schedule_start <= now < window_end``) is under way, per ``res``."""
        start, end = getattr(res, "schedule_start", None), getattr(res, "window_end", None)
        try:
            return start is not None and end is not None and start <= now < end
        except TypeError:
            return False

    def _widening(self, res: Any, now: datetime) -> bool:
        """An Away/Vacation high-cost period is widening the band right now (Issue #899), per ``res``."""
        return bool(
            res is not None
            and self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
            and (getattr(res, "expansion_f", None) or 0.0) > 0
            and self._in_progress(res, now)
        )

    # ---- the decision, once per cycle ----

    def resolve(self) -> None:
        """Resolve TOU cost-period schedule state for this cycle (Issue #786) — cheap,
        pure (no HVAC writes), cached on ``_phase`` / ``_active_period``.

        Called EARLY in ``_async_update_data_impl()`` — right after the classification/
        thermal-model refresh but BEFORE the ODE prediction executor call — so that when
        that executor call computes its own internal band (it doesn't receive a
        pre-computed ``band_schedule``, see ``_build_predicted_indoor_future()``'s
        docstring), it sees THIS cycle's fresh resolution rather than last cycle's stale
        one. ``get_chart_data()`` reuses the same cached value later in the cycle.
        Actually acting on a ``PRECONDITIONING`` result happens later, in
        ``async_apply_bank()``, after ``apply_classification()`` has run (so the
        pre-conditioning setpoint is the final word for the thermostat that cycle, not the
        day's normal comfort-band edge).
        """
        raw_schedules = self.host.config.get("schedules") or []
        if not raw_schedules or self.host.classification is None:
            self._schedules = ()  # Issue #1984: no schedule applies, so no high-cost period adjusts the band
            self._cancel_edge()
            self._phase = None
            self._away_frozen = None
            self._active_period = None
            self._active_noted = False
            self._sync_away()
            return

        schedules = self._stored_schedules(raw_schedules)
        now = dt_util.now()
        # Issues #1558/#1565: the one filter. Every resolver below, the chart, Status and the Activity record read
        # only the schedules that apply; the skipped ones are resolved separately, for display only.
        _filter = filter_schedules(schedules, self._condition_state, self.host.classification.hvac_mode)
        self._filter = _filter
        self._log_filter(_filter)
        schedules = list(_filter.kept)
        # Issue #1984 (part B): the schedules that apply, for the "during the period" reader (peak_at).
        self._schedules = tuple(schedules)
        self._skipped_period = (
            resolve_active_schedules([s for s, _reason in _filter.skipped], now) if _filter.skipped else None
        )
        self._active_period = resolve_active_schedules(schedules, now)
        # Issue #1230 R6b: the bank's lead time (and the away/vacation depth) read the PRIMARY engine's rates.
        thermal_model = self.host.learned_model()
        # Issue #1517: and, on a primary with its own house model, that model (thermal mass, sun) for the lead time.
        _stepper = self.host.house_stepper()
        if self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            # Issue #899: split-delta precool/preheat + temporary band expansion, instead
            # of resolve_tou_phase()'s Home/Guest "bank to the comfort-band edge" behavior.
            # Issue #1410 (C23): on the thermostat's step, frozen for the window.
            self._phase = resolve_tou_away_vacation_phase(
                schedules,
                now,
                self.host.indoor_temp(),
                self.host.outdoor_temp,
                self.host.classification.hvac_mode,
                thermal_model,
                self.host.config,
                self.host.occupancy_mode,
                target_temp_step=self.host.thermostat_step(),
                frozen=self._away_frozen,
                outdoor_at=self.host.outdoor_at,
                house_stepper=_stepper,
            )
            self._freeze_split(self._phase, now)
        else:
            self._away_frozen = None  # Issue #1410: an occupancy change ends the frozen Away/Vacation split
            self._phase = resolve_tou_phase(
                schedules,
                now,
                self.host.indoor_temp(),
                self.host.classification.hvac_mode,
                thermal_model,
                self.host.config,
                outdoor_at=self.host.outdoor_at,
                house_stepper=_stepper,
            )
        if arrival_span(self.host.config) is not None:
            self._phase = None  # Issue #1981: the empty house is kept as if somebody were home
        self._sync_away()
        self._note_active_period()
        self._note_limit(self._phase)
        self._arm_edge(now)  # Issue #1984: the next start / end of a "Lower" (or "Off") high-cost period

    def _stored_schedules(self, raw_schedules: list[Any]) -> list[Schedule]:
        """The stored schedules as ``Schedule`` objects (Issues #1558/#1565: tolerant of fields this build lacks).

        A record that cannot be read (a required field missing) is left out with a WARNING once per set of
        unreadable records, instead of failing the whole update cycle the way ``Schedule(**stored)`` did.
        """
        out: list[Schedule] = []
        unreadable: list[Any] = []
        watch = self._hours_watch
        for raw in raw_schedules:
            schedule = schedule_from_dict(raw)
            if schedule is None:
                unreadable.append(raw.get("id") if isinstance(raw, dict) else repr(raw)[:40])
            else:
                if schedule.hours_entity and watch is not None:  # Issue #891
                    schedule = replace(schedule, hours=watch.hours(schedule.hours_entity))
                out.append(schedule)
        key = tuple(unreadable)
        if key != self._unreadable_logged:
            self._unreadable_logged = key
            if unreadable:
                _LOGGER.warning("TOU schedule skipped: stored record unreadable (a required field is missing): %s", key)
        return out

    def _condition_state(self, entity_id: str) -> str | None:
        """Issue #1565: a schedule's enable entity's state (None when the entity does not exist). Read-only."""
        state = self.host.hass.states.get(entity_id)
        return state.state if state is not None else None

    def _log_filter(self, schedule_filter: Any) -> None:
        """Issues #1558/#1565: log the schedules skipped and failed open, once each time that set changes."""
        names = {s.id: s.name for s in (*schedule_filter.kept, *(s for s, _r in schedule_filter.skipped))}
        key = (
            tuple((s.id, reason) for s, reason in schedule_filter.skipped),
            tuple(schedule_filter.failed_open),
        )
        if key == self._filter_logged:
            return
        self._filter_logged = key
        for schedule, reason in schedule_filter.skipped:
            _LOGGER.info(
                "TOU schedule skipped: schedule=%s reason=%s (%s) entity=%s state=%s",
                schedule.name,
                reason,
                schedule_skip_sentence(reason),
                schedule.condition_entity,
                self._condition_state(schedule.condition_entity) if schedule.condition_entity else None,
            )
        for schedule_id in schedule_filter.failed_open:
            entity = next((s.condition_entity for s in schedule_filter.kept if s.id == schedule_id), None)
            _LOGGER.warning(
                "TOU schedule condition unreadable: schedule=%s entity=%s state=%s -- the schedule still applies "
                "(fails open)",
                names.get(schedule_id, schedule_id),
                entity,
                self._condition_state(entity) if entity else None,
            )
        if not schedule_filter.skipped and not schedule_filter.failed_open:
            _LOGGER.info("TOU schedules: every configured schedule applies")

    def _note_active_period(self) -> None:
        """Investigation D / Phase 3d: a configured TOU schedule can silently do nothing
        with zero visibility — the live-instance finding. A ``cost_tag="high"`` window
        covering `now` previously left no trace anywhere: the Status card only ever
        showed TOU text during ``PRECONDITIONING`` (never the active window itself, and
        never on a day where the classification ruled out banking entirely), and the
        Activity Record had no ``tou_*`` event of any kind for a day like that. This emits
        a deduped ``tou_schedule_window_active`` event once per window-becomes-active
        transition (``self._active_noted`` guards re-firing every cycle
        while the same window stays active), carrying whether pre-conditioning was
        actually possible for this window (``hvac_mode`` in ``heat``/``cool`` at
        activation) — so the record shows *why* nothing else happened on an off/windows
        day, rather than showing nothing at all. INFO-level logging on the same
        transition, matching this project's Observability Requirements.
        """
        resolution = self._active_period
        skipped = self._skipped_period
        applied = resolution is not None and resolution.cost_tag == COST_TAG_HIGH
        # Issues #1558/#1565: a window whose every covering schedule is skipped is recorded too, with why.
        shown = resolution if applied else skipped
        if shown is None or shown.cost_tag != COST_TAG_HIGH:
            self._active_noted = False
            return
        # Keyed on the covering schedules AND whether they apply, so a window that goes from skipped to applying
        # (the enable entity turns on mid-window) is recorded again.
        # Only the HIGH schedules covering now: a low-tag schedule starting or ending mid-period is not a new period.
        tags = {
            s.id: s.cost_tag
            for s in (
                *(self._filter.kept if self._filter is not None else ()),
                *(s for s, _r in self._skipped_schedules()),
            )
        }
        key = (tuple(i for i in shown.active_schedule_ids if tags.get(i, COST_TAG_HIGH) == COST_TAG_HIGH), applied)
        if self._active_noted == key:
            return
        self._active_noted = key
        mode = self.host.classification.hvac_mode if self.host.classification else None
        preconditioned = applied and mode in ("heat", "cool")
        reasons = {
            s.id: (reason, s.condition_entity)
            for s, reason in self._skipped_schedules()
            if s.id in shown.active_schedule_ids
        }
        _LOGGER.info(
            "TOU schedule window active: schedule_ids=%s applied=%s preconditioned=%s hvac_mode=%s skipped=%s",
            shown.active_schedule_ids,
            applied,
            preconditioned,
            mode,
            {k: v[0] for k, v in reasons.items()} if not applied else {},
        )
        payload: dict[str, Any] = {
            "active_schedule_ids": list(shown.active_schedule_ids),
            "preconditioned": preconditioned,
            "hvac_mode": mode,
        }
        if not applied:
            payload["skipped"] = [
                {"schedule_id": sid, "reason": reason, "entity": entity} for sid, (reason, entity) in reasons.items()
            ]
        self.host.emit_event("tou_schedule_window_active", payload)

    def _note_limit(self, res: Any) -> None:
        """Issue #1984: log and record, once per bank, that a schedule's pre-heat / pre-cool limit shaped it.

        Occupant view: the Activity record says "Pre-heat before the high-cost period limited by the schedule" with the
        target, or, when the limit is at or below the heating temperature in force at the period start, "no pre-heat:
        the limit set on the schedule is at or below the heating temperature", so a bank that is smaller than the
        comfort range (or absent) is explained. Noted when the bank is resolved (it can be before the bank opens)."""
        if res is None or getattr(res, "limited", False) is not True or res.schedule_id is None:
            return
        skipped = res.target is None
        key = (res.schedule_id, res.schedule_start, res.mode, skipped, res.target, self.host.occupancy_mode)
        if key == self._limit_noted:
            return
        self._limit_noted = key
        if skipped:
            _LOGGER.info(
                "TOU bank skipped: %s limit at or %s the %s edge (schedule=%s, mode=%s, limit_f=%.1f, start=%s)",
                "pre-heat" if res.mode == "heat" else "pre-cool",
                "below" if res.mode == "heat" else "above",
                "heating" if res.mode == "heat" else "cooling",
                res.schedule_id,
                res.mode,
                res.limit_f,
                res.schedule_start,
            )
        else:
            _LOGGER.info(
                "TOU bank limited: target capped by the schedule's %s limit (schedule=%s, mode=%s, target_f=%.1f, "
                "start=%s)",
                "pre-heat" if res.mode == "heat" else "pre-cool",
                res.schedule_id,
                res.mode,
                res.target,
                res.schedule_start,
            )
        self.host.emit_event(
            "tou_bank_limited",
            {
                "schedule_id": res.schedule_id,
                "mode": res.mode,
                "limit_f": res.limit_f,
                "target": res.target,
                "skipped": skipped,
                "start": res.schedule_start.isoformat() if isinstance(res.schedule_start, datetime) else None,
            },
        )

    # ---- the bank ----

    async def async_apply_bank(self) -> None:
        """Act on ``_phase`` (resolved earlier this cycle by ``resolve()``) — drives the banking setpoint if a
        pre-conditioning window is currently active (Issue #786).
        """
        resolution = self._phase
        if resolution is not None and resolution.phase == TOUPhase.PRECONDITIONING:
            engine = self.host.engine
            _record_before = engine._hvac_write_record
            if self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
                # Issue #899: split-delta precool/preheat, bypassing the Issue #85
                # occupancy-redirect safety net (this call site already IS the
                # occupancy-aware away/vacation path — see
                # apply_tou_away_vacation_precondition()'s own docstring).
                await self.host.decide(
                    engine.apply_tou_away_vacation_precondition,
                    self.host.classification,
                    resolution.target,
                    resolution.schedule_id,
                    resolution.mode,
                )
            else:
                await self.host.decide(
                    engine.apply_tou_precondition,
                    self.host.classification,
                    resolution.target,
                    resolution.schedule_id,
                )
            # Issue #1395: remember a bank write the thermostat accepted, for a device whose state shows neither a
            # single setpoint nor a range (see _holds_bank()).
            _record = engine._hvac_write_record
            if _record is not _record_before and _record.result in (
                HvacCommandResult.EXECUTED,
                HvacCommandResult.UNCONFIRMED,
            ):
                self._bank_written = (resolution.schedule_id, resolution.schedule_start)

    def _holds_bank(self, resolution: Any) -> bool:
        """The thermostat holds the bank target in the bank's mode (Issue #1395).

        Three kinds of device, read in this order: a single setpoint (``temperature``) in the bank's mode, or
        in a heat-only thermostat's ``auto`` holding the heat setpoint Climate Advisor sent (Issue #2151); a range-only
        device (``target_temp_low``/``target_temp_high``, no single setpoint) whose edge for the bank's mode (cool is
        the high edge, heat the low edge) is at the target while it is in the bank's mode or a range mode; a device
        that reports neither, for which the answer is whether OUR last bank write in this window was accepted, so it is
        written once rather than every five minutes. Unreadable counts as not held.
        """
        cs = self.host.hass.states.get(self.host.controlled_thermostat())
        if cs is None or resolution.target is None:
            return False
        unit = self.host.config.get("temp_unit", "fahrenheit")
        target = float(resolution.target)
        # Issue #1838 review: while the remote-sensor loop (or humid overcool) holds an adjustment, the thermostat is
        # set to target +/- that adjustment; "holds the bank" means holds what CA commanded for the bank target.
        commanded = target
        engine = getattr(self.host, "engine", None)
        getter = getattr(getattr(engine, "steering", None), "commanded_setpoint_for", None)
        if callable(getter):
            try:
                value = getter(target, resolution.mode)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    commanded = float(value)
            except Exception:  # noqa: BLE001 - a read helper must never break the bank check
                commanded = target

        def _at(value: float) -> bool:
            return abs(value - target) < 0.6 or abs(value - commanded) < 0.6

        single = read_state_temp_f(cs, "temperature", unit)
        if single is not None:
            # Issue #2151: a heat-only thermostat may hold a manual setpoint while it reports ``auto`` (#1756).
            in_mode = cs.state == resolution.mode or (
                engine is not None and engine.live_mode_aligned_via_setpoint(resolution.mode) is True
            )
            return bool(in_mode and _at(single))
        low = read_state_temp_f(cs, "target_temp_low", unit)
        high = read_state_temp_f(cs, "target_temp_high", unit)
        if low is not None or high is not None:
            edge = high if resolution.mode == "cool" else low
            return bool(edge is not None and cs.state in (resolution.mode, "heat_cool", "auto") and _at(edge))
        return self._bank_written == (resolution.schedule_id, resolution.schedule_start)

    async def async_check(self) -> None:
        """Every five minutes: open the time-of-use bank once its window has started (Issue #1230 X7).

        Occupant view: the plan says "pre-cool starts 2:48 PM"; the thermostat is told 68 F within five minutes of
        that, not at the next half-hour cycle (up to 30 minutes late, so the house is not banked when the peak
        arrives). Only the bank is touched: no classification re-apply, so the comfort setpoint is not written first
        (the 76-then-68 flicker of the cycle path). Cheap no-op unless a window has just opened: the cached
        resolution says banking has not started yet and the window start has passed."""
        await self._async_edge_backstop()  # Issue #1984: a missed period edge is caught within 5 minutes
        resolution = self._phase
        if resolution is None or resolution.schedule_id is None:
            return
        start, end = resolution.precondition_start, resolution.schedule_start
        now = dt_util.now()
        if start is None or end is None or not (start <= now < end) or self.host.classification is None:
            return
        # Issue #1395: banking already underway is left alone while the thermostat holds the bank target. A pass that
        # is not followed by the bank write (briefing, setpoint re-assert after the fan stops, startup, dashboard
        # Resume) can leave the comfort edge on mid-bank; the check re-banks then, from the thermostat's state, so a
        # healthy bank is never rewritten and nothing can flicker.
        if resolution.phase == TOUPhase.PRECONDITIONING and self._holds_bank(resolution):
            return
        if self.host.starting_up("time-of-use bank check"):
            return
        if self.host.engine.refusals_say_wait(now):  # Issue #2170
            _LOGGER.debug("Time-of-use bank check skipped: the thermostat keeps refusing commands")
            return
        self.resolve()
        await self.async_apply_bank()
        self.host.refresh_cards()

    def _bank_push(self, resolution: Any, is_away_vacation: bool, now: datetime) -> tuple[datetime | None, str | None]:
        """Issue #1066 (review fix 1): the (until, mode) TOU precondition window to push to the engine.

        STICKY: the scheduler recomputes the lead time every cycle (delta / rate * 1.3), and as the
        house banks the lead shrinks faster than the time remaining, so the phase can fall back to
        NONE for a cycle or more before the window opens. Dropping the engine's window then lets the
        comfort-edge selector resume with the house banked near the opposite edge, flip the thermostat
        (cool -> heat -> cool) and run the furnace. Once PRECONDITIONING has been seen for a key
        (schedule_id, schedule_start, mode, away/vacation class) the same ``until`` (= schedule_start)
        keeps being pushed while the phase is NONE, until it lapses at schedule_start. It is dropped
        when the resolution disappears, or the schedule id / start / mode / occupancy class changes.
        """
        if (
            resolution is None
            or resolution.schedule_id is None
            or resolution.schedule_start is None
            or resolution.mode is None
        ):
            self._bank_sticky = None
            return None, None
        key = (resolution.schedule_id, resolution.schedule_start, resolution.mode, bool(is_away_vacation))
        if resolution.phase == TOUPhase.PRECONDITIONING:
            self._bank_sticky = key
            return resolution.schedule_start, resolution.mode
        if self._bank_sticky == key:
            try:
                lapsed = not now < resolution.schedule_start
            except TypeError:  # naive vs aware mix: treat the window as lapsed
                lapsed = True
            if not lapsed:
                _LOGGER.debug(
                    "TOU precondition window held: phase gap before window start (mode=%s start=%s)",
                    resolution.mode,
                    resolution.schedule_start,
                )
                return resolution.schedule_start, resolution.mode
        self._bank_sticky = None
        return None, None

    async def occupancy_bank_write(self) -> OccupancyBankWrite | None:
        """Write the new occupancy's time-of-use bank target in place of its band (Issue #1409); the write, or None.

        Occupant view: leaving during a home pre-cool used to write the Away band (cool 80, AC off) and then the Away
        bank (cool 77) five minutes later, which can stop and restart the AC; coming home during an Away pre-heat
        wrote heat 68 then heat 76. Now the bank for the new occupancy is written once. Uses the bank's own gates:
        nothing is claimed during start-up coalescing, outside the bank window, or when an override, door/window pause,
        nat-vent or whole-house fan would defer the bank (``bank_in_force``: ``tou_bank_gates_pass``); the bank
        write itself re-checks them (``async_apply_bank``). A write counts only when the thermostat accepted it
        (EXECUTED or UNCONFIRMED, the test ``async_apply_bank`` uses for the bank it remembers); a failed or
        rejected write returns None so the caller still writes the band, instead of leaving the old occupancy's bank
        on until the bank check.
        """
        ae = self.host.engine
        if ae is None or self.host.classification is None or self.host.settling:
            return None
        self.resolve()  # the resolution for the NEW occupancy
        res = self.bank_in_force(dt_util.now())  # control source: the bank's own window and gates
        if res is None:
            return None
        before = ae._hvac_write_record
        await self.async_apply_bank()
        record = ae._hvac_write_record
        if record is before or getattr(record, "result", None) not in (
            HvacCommandResult.EXECUTED,
            HvacCommandResult.UNCONFIRMED,
        ):
            return None
        return OccupancyBankWrite(target_f=float(res.target), mode=str(res.mode), result=record.result)

    # ---- the bank at home ends on time ----

    def cancel_home_end(self) -> None:
        """Cancel any pending Home/Guest bank-end timer (Issue #1405)."""
        cancel = self._home_end_cancel
        if cancel:
            cancel()
            _LOGGER.debug("TOU home bank-end timer cancelled")
        self._home_end_cancel = None
        self._home_end_key = None

    def _arm_home_end(self, resolution: Any, is_away_vacation: bool, now: datetime) -> None:
        """Arm the Home/Guest bank-end timer for the instant the cost window starts (Issue #1405).

        Occupant view: a home pre-cooled to 68 F for a 4:15 PM peak used to stay at 68 F until the next 30-minute
        cycle wrote the comfort band (up to 4:45 PM); Away/Vacation already had a precise timer at the window start
        (``_sync_away`` Responsibility 2). Same mechanism: armed while the Home/Guest phase is
        ``PRECONDITIONING``, keyed by (schedule, start, mode), cancelled when the phase is no longer a Home/Guest bank,
        on an occupancy change and on unload. A restart loses it and the first cycle re-arms it from the fresh
        resolution (or, past the start, writes the band as before). It only schedules; the band write at the start
        is ``_fire_home_end``.
        """
        wants = (
            not is_away_vacation
            and resolution is not None
            and resolution.phase == TOUPhase.PRECONDITIONING
            and resolution.schedule_start is not None
        )
        if not wants:
            self.cancel_home_end()
            return
        key = (resolution.schedule_id, resolution.schedule_start, resolution.mode)
        if self._home_end_key == key:
            return  # already armed for this bank
        self.cancel_home_end()
        try:
            delay = (resolution.schedule_start - now).total_seconds()
        except TypeError:  # naive vs aware: leave it to the regular cycle
            return
        if delay <= 0:
            return

        @callback
        def _tou_home_bank_end(_now: Any) -> None:
            self._home_end_cancel = None
            self._home_end_key = None
            _LOGGER.info("TOU window starting for schedule=%s — ending the home pre-conditioning bank on time", key[0])
            # Issue #1113: a config-entry background task, cancelled with the entry on unload.
            self.host.spawn(self._fire_home_end(key), background=True)

        self._home_end_cancel = self.host.call_later(delay, self.host.scoped_sync(_tou_home_bank_end))
        self._home_end_key = key

    async def _fire_home_end(self, key: tuple[Any, ...]) -> None:
        """The Home/Guest bank ends at the cost window's start: write the band now (Issue #1405).

        Runs the regular cycle's own classification pass (``apply_classification`` with the bank no longer owning the
        setpoint), the same write the next 30-minute cycle would make, only on time. Writes nothing when the bank is
        not what the thermostat holds (deferred by an override, door/window, nat-vent or fan, or already replaced):
        whatever holds it is left alone and the regular cycle decides, as before. Suppressed during start-up
        coalescing and when occupancy is no longer Home/Guest.
        """
        engine = self.host.engine
        c = self.host.classification
        if engine is None or c is None or self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            return
        if self.host.starting_up("time-of-use bank end"):
            return
        previous = self._phase
        if previous is None or (previous.schedule_id, previous.schedule_start, previous.mode) != key:
            return
        if not self._holds_bank(previous):
            _LOGGER.info(
                "TOU home bank end: the thermostat does not hold the bank (schedule=%s), nothing written", key[0]
            )
            return
        self.resolve()  # the window has started: phase NONE, the engine's bank window lapses
        await self.host.apply_band()
        self.host.refresh_cards()

    # ---- nobody home ----

    def _sync_away(self) -> None:
        """Push this cycle's away/vacation TOU state to the automation engine and
        (re)schedule the precise T_start guard timer (Issue #899).

        Three responsibilities, all driven by ``_phase`` (already resolved this cycle by
        ``resolve()``): live expansion state, cycle-summary observability
        (snapshot/diff of existing runtime counters across one window's active span), and the T_start guard timer.

        1. **Live expansion state** — while ``now`` sits inside the resolved window itself
           (``schedule_start <= now < window_end``), push ``expansion_f``/``schedule_id``/
           ``target`` into the engine's facts so ANY call to
           ``handle_occupancy_away()``/``handle_occupancy_vacation()`` this cycle or later
           (the regular 30-min cycle, the T_start timer, or any other trigger) picks up the
           currently active window's band expansion via
           ``_apply_occupancy_away_vacation_decision()``. Zero outside an active window.
        2. **The T_start guard timer** — while the resolution is ``PRECONDITIONING``
           (before the window starts), ensures a precise ``async_call_later`` callback is
           armed for the exact instant the window begins (fixing the up-to-30-minute gap a
           plain reliance on the next regular cycle would leave — see the design plan's
           "stop-before-TOU-starts guard" section). Re-scheduling is a no-op when a timer is
           already armed for the same ``schedule_start`` (dedup via
           ``self._away_start_at``), and the timer is cancelled outright
           whenever this cycle's resolution no longer calls for one (occupancy left away/
           vacation, the schedule was removed, or the window already started).
        """
        resolution = self._phase
        occupancy_mode = self.host.occupancy_mode
        is_away_vacation = occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
        now = dt_util.now()

        # --- Responsibility 1: live expansion state ---
        window_active = is_away_vacation and resolution is not None and self._in_progress(resolution, now)
        if self.host.engine is not None:
            # Issue #1066 (F1): tell the engine whether a TOU precondition (banking toward the
            # cost window) owns the thermostat, so the comfort-edge selector defers until the
            # window starts instead of flipping the bank back. Home/Guest and Away/Vacation alike.
            _bank_until, _bank_mode = self._bank_push(resolution, is_away_vacation, now)
            if _bank_until is not None:
                self.host.engine.set_tou_precondition_window(_bank_until, _bank_mode)
            else:
                self.host.engine.set_tou_precondition_window(None)
            # Issue #1443: this part owns the window; it reaches the engine in the facts passed in (decide).
            if window_active:
                self._away_window = TouAvWindow(
                    expansion_f=resolution.expansion_f or 0.0,
                    schedule_id=resolution.schedule_id,
                    precondition_target=resolution.target,
                )
            else:
                self._away_window = TOU_AV_INACTIVE

        # --- Cycle-summary observability (Issue #899, Requirement 3): snapshot the
        # existing hvac_runtime_minutes/fan-runtime counters when the window becomes
        # active, diff them when it ends — no new runtime-tracking mechanism, just a
        # diff of counters the coordinator and the engine already maintain.
        # ---
        _was_active = self._away_was_active
        if window_active and not _was_active:
            self._away_hvac_start = self.host.hvac_minutes_today()
            self._away_fan_start = self.host.engine.fan_owner.get_fan_runtime_minutes() if self.host.engine else 0.0
            self._away_schedule_id = resolution.schedule_id if resolution else None
            self._away_delta = self._split_delta(resolution)
        elif not window_active and _was_active:
            _end_hvac = self.host.hvac_minutes_today()
            _end_fan = self.host.engine.fan_owner.get_fan_runtime_minutes() if self.host.engine else 0.0
            _hvac_delta = round(_end_hvac - (self._away_hvac_start or 0.0), 1)
            _fan_delta = round(_end_fan - (self._away_fan_start or 0.0), 1)
            _hvac_ran = _hvac_delta > 0.5
            _cycle_schedule_id = self._away_schedule_id
            _cycle_capped_delta = self._away_delta
            _LOGGER.info(
                "TOU precondition cycle summary: schedule=%s capped_delta=%s hvac_ran_during_window=%s "
                "precool_runtime_minutes=%.1f whf_runtime_minutes=%.1f",
                _cycle_schedule_id,
                _cycle_capped_delta,
                _hvac_ran,
                _hvac_delta,
                _fan_delta,
            )
            self.host.emit_event(
                "tou_precondition_cycle_summary",
                {
                    "schedule_id": _cycle_schedule_id,
                    "capped_delta_f": _cycle_capped_delta,
                    "precool_runtime_minutes": _hvac_delta,
                    "whf_runtime_minutes": _fan_delta,
                    "hvac_ran_during_window": _hvac_ran,
                },
            )
            self._away_hvac_start = None
            self._away_fan_start = None
            self._away_schedule_id = None
            self._away_delta = None
        self._away_was_active = window_active

        # Issue #1405: the Home/Guest bank's end gets the same precise timer.
        self._arm_home_end(resolution, is_away_vacation, now)

        # --- Responsibility 2: the T_start guard timer ---
        wants_timer = (
            is_away_vacation
            and resolution is not None
            and resolution.phase == TOUPhase.PRECONDITIONING
            and resolution.schedule_start is not None
        )
        if not wants_timer:
            self.cancel_away_start()
            return
        if self._away_start_at == resolution.schedule_start:
            return  # already armed for the correct instant
        self.cancel_away_start()
        delay = (resolution.schedule_start - now).total_seconds()
        if delay <= 0:
            return  # window already started this instant — the regular cycle handles it

        schedule_id = resolution.schedule_id
        mode_at_schedule = occupancy_mode

        @callback
        def _tou_av_window_start(_now: Any) -> None:
            self._away_start_cancel = None
            self._away_start_at = None
            _LOGGER.info(
                "TOU window starting for schedule=%s — stopping away/vacation pre-conditioning precisely on time",
                schedule_id,
            )
            self.host.hass.async_create_task(self._fire_away_start(mode_at_schedule))

        self._away_start_cancel = self.host.call_later(delay, self.host.scoped_sync(_tou_av_window_start))
        self._away_start_at = resolution.schedule_start

    def cancel_away_start(self) -> None:
        """Cancel any pending away/vacation TOU T_start guard timer (Issue #899)."""
        cancel = self._away_start_cancel
        if cancel:
            cancel()
            _LOGGER.debug("TOU away/vacation T_start guard timer cancelled")
        self._away_start_cancel = None
        self._away_start_at = None

    async def _fire_away_start(self, mode: str) -> None:
        """T_start guard timer callback body (Issue #899) — invokes the EXISTING away/
        vacation occupancy handler early, rather than a second, parallel way to write a
        setpoint. One implementation of "apply the band," triggered either by this precise
        timer or the regular 30-min cycle.
        """
        engine: AutomationEngine | None = self.host.engine  # None on a partially built coordinator (tests)
        if engine is None:
            return
        # Re-resolve so the live expansion state (Responsibility 1 above) reflects "window
        # now active" before the handler reads it — this fires between regular cycles, so
        # resolve() won't run again on its own until the next 30-min tick.
        self.resolve()
        if mode == OCCUPANCY_VACATION:
            await self.host.decide(engine.handle_occupancy_vacation)
        else:
            await self.host.decide(engine.handle_occupancy_away)
        self.host.refresh_cards()

    @staticmethod
    def _split_delta(res: Any) -> float | None:
        """The split the thermostat is told, depth + widening (Issue #1410: both on the step, so no longer exactly
        2 x ``expansion_f``); the setback edge is ``split_key[5]``. Falls back to 2 x ``expansion_f``."""
        if res is None:
            return None
        key = getattr(res, "split_key", None)
        if isinstance(key, tuple) and res.target is not None:
            return round(abs(float(res.target) - float(key[5])) + float(res.expansion_f or 0.0), 4)
        if isinstance(key, tuple) and getattr(res, "limited", False) is True:
            return round(float(res.expansion_f or 0.0), 4)  # Issue #1984: no bank (the limit), the widening only
        return 2.0 * (res.expansion_f or 0.0)

    def _freeze_split(self, res: Any, now: datetime) -> None:
        """Keep the Away/Vacation split once its bank window opens (Issue #1410, decision C23).

        Occupant view: the empty house is told one bank value for the whole pre-cool/pre-heat and one widened edge
        for the whole high-cost period, not a value that creeps every cycle as the indoor reading moves. Freezes the
        first resolution with ``precondition_start <= now < window_end``; ``resolve_tou_away_vacation_phase()``
        reuses it while its ``split_key`` matches (same schedule, window, mode, occupancy, setback edge, step and
        unit). Outside a window, or when the key changes, the freeze is dropped and the next window re-derives.
        """
        key = getattr(res, "split_key", None)
        if res is None or not isinstance(key, tuple) or res.precondition_start is None or res.window_end is None:
            self._away_frozen = None
            return
        try:
            in_window = res.precondition_start <= now < res.window_end
        except TypeError:  # naive vs aware mix: do not freeze
            in_window = False
        if not in_window:
            self._away_frozen = None
            return
        if res.frozen is True:
            return
        self._away_frozen = res
        _LOGGER.info(
            "Away/vacation TOU split frozen for window (schedule=%s, mode=%s): target %s, widening %s until %s",
            res.schedule_id,
            res.mode,
            res.target,
            res.expansion_f,
            res.window_end,
        )

    # ---- a "Lower" or "Off" high-cost period starts and ends on time (Issue #1984, parts B and C) ----
    # Occupant view: a schedule set to Lower heats the house 2.2 °C (4 °F) cooler from the period's start, and the
    # normal range comes back at its end on time, not at the next 30-minute cycle. One precise timer for the next
    # start or end of a high-cost period (only while a schedule has a non-Normal choice), and the 5-minute check
    # as the backstop. Both run the regular classification pass (``ZoneHost.apply_band``), which
    # writes the band through the engine's one choke point, so door / window pauses, overrides and the fans keep
    # precedence exactly as for any band write.

    _EDGE_HORIZON = timedelta(hours=24)

    def _cancel_edge(self) -> None:
        """Cancel the high-cost period edge timer."""
        cancel = self._edge_cancel
        if cancel:
            cancel()
            _LOGGER.debug("TOU period edge timer cancelled")
        self._edge_cancel = None
        self._edge_at = None

    def _arm_edge(self, now: datetime) -> None:
        """Arm the one timer for the next start or end of a high-cost period, when any schedule that applies says
        Lower (``scheduler.peak_edges``); cancel it otherwise. Re-armed from each resolve, so a restart, an edited
        schedule or an enable entity is picked up at the next cycle. It only schedules: the write is
        ``_fire_edge``."""
        schedules = self._schedules
        try:
            edges = peak_edges(schedules, now, self._EDGE_HORIZON) if schedules else ()
        except Exception:  # noqa: BLE001 - no timer: the 5-minute tick still ends the period
            edges = ()
        if not edges:
            self._cancel_edge()
            return
        at = edges[0]
        if self._edge_at == at:
            return  # already armed for this edge
        self._cancel_edge()
        delay = (at - now).total_seconds()
        if delay <= 0:
            return

        @callback
        def _tou_peak_edge(_now: Any) -> None:
            self._edge_cancel = None
            self._edge_at = None
            _LOGGER.info("TOU period edge reached at %s — re-checking the band for the high-cost period", at)
            # Issue #1113: a config-entry background task, cancelled with the entry on unload.
            self.host.spawn(self._fire_edge(), background=True)

        self._edge_cancel = self.host.call_later(delay, self.host.scoped_sync(_tou_peak_edge))
        self._edge_at = at
        _LOGGER.debug("TOU period edge timer armed: at=%s (in %.0f s)", at, delay)

    async def _fire_edge(self) -> None:
        """A high-cost period starts or ends now: re-resolve and write the band when it changes (Issue #1984)."""
        if self.host.engine is None or self.host.classification is None:
            return
        if self.host.starting_up("time-of-use period edge"):
            return  # the coalesced first write applies the band of the moment
        # The away / vacation bank's own end timer (#899) is due at this same instant when the period starts. The
        # re-resolve below sees the period under way and cancels it, so its band write would be lost until the next
        # cycle (the bank held up to 30 minutes into the high-cost period). Run it here instead, once.
        av_start = self._away_start_at
        av_due = isinstance(av_start, datetime) and av_start <= dt_util.now()
        self.resolve()  # re-arms the timer for the following edge
        if av_due and self._away_start_at is None:
            occ = self.host.occupancy_mode
            if occ in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
                _LOGGER.info("TOU period start: ending the away/vacation bank on time (schedule start %s)", av_start)
                await self._fire_away_start(occ)
        await self.async_check_period(source="edge timer")
        self.host.refresh_cards()

    def _band_pair(self) -> tuple[ComfortBand | None, ComfortBand | None]:
        """(the band the engine would arm now, the band it last applied), for the period checks. Never raises."""
        ae = self.host.engine
        c = self.host.classification
        if ae is None or c is None:
            return None, None
        try:
            expected = self.host.decide_sync(ae._resolved_comfort_band, c)
        except Exception:  # noqa: BLE001
            return None, None
        last = getattr(ae, "_last_comfort_band", None)
        return (expected if isinstance(expected, ComfortBand) else None), (
            last if isinstance(last, ComfortBand) else None
        )

    async def async_check_period(self, *, source: str) -> bool:
        """Write the band now when a "Lower" or "Off" high-cost period started or ended since the band was last applied
        (Issue #1984). Data-driven: the band the engine would arm now against the one it last applied, judged only on
        the period (the lowered context and, inside a period, its edges), so nothing else ever triggers it. Once per
        (period, band): a write the engine defers (a door / window pause, an override) is not retried every tick.
        Returns True when it re-applied."""
        expected, last = self._band_pair()
        if expected is None:
            return False
        # Part C: a period set to Off (the band held at the safe temperature) counts the same as Lower.
        lowered_now = expected.context in TOU_PEAK_BAND_CONTEXTS
        lowered_last = last is not None and last.context in TOU_PEAK_BAND_CONTEXTS
        if lowered_now == lowered_last and not (
            lowered_now and last is not None and (expected.floor, expected.ceiling) != (last.floor, last.ceiling)
        ):
            return False
        peak = self.peak_at()
        key = (peak.schedule_id, peak.start, peak.during, expected.floor, expected.ceiling, expected.context)
        if self._period_applied == key:
            return False
        self._period_applied = key
        _LOGGER.info(
            "TOU period band %s (%s): schedule=%s during=%s floor=%.1f ceiling=%.1f context=%s",
            "applied" if lowered_now else "ended",
            source,
            peak.schedule_id,
            peak.during,
            expected.floor,
            expected.ceiling,
            expected.context,
        )
        await self.host.apply_band()
        return True

    async def _async_edge_backstop(self) -> None:
        """The 5-minute backstop for the high-cost period edge timer (Issue #1984): a lost timer (a restart, a
        clock change) still starts and ends a Lower / Off period within five minutes. Cheap no-op unless a schedule that
        applies has a non-Normal choice."""
        try:
            if getattr(self.host, "engine", None) is None or getattr(self.host, "classification", None) is None:
                return
            schedules = self._schedules
            if not any(getattr(s, "during_period", "normal") != "normal" for s in schedules):
                return
            if self.host.starting_up("time-of-use period check"):
                return
            if await self.async_check_period(source="5-minute check"):
                self.host.refresh_cards()
            self._note_floor_reached()  # Issue #1984 (part C)
        except Exception:  # noqa: BLE001 - the regular cycle writes the period's band regardless
            _LOGGER.debug("TOU period check failed", exc_info=True)

    # Issue #1984 (part C): within this much of the held safe temperature the room counts as having reached it.
    _FLOOR_REACHED_MARGIN_F = 0.5

    def _note_floor_reached(self) -> None:
        """Record once per high-cost period set to Off that the room reached the safe temperature it is held at
        (Issue #1984, part C). Observation only: the thermostat itself heats (cools) there, Climate Advisor sends no
        command and no notification (the plan's 2b). Occupant view: the Activity log says "High-cost period: the room
        reached the lowest safe temperature, 16 °C; heating keeps it there" (cooling: the highest)."""
        c = getattr(self.host, "classification", None)
        mode = getattr(c, "hvac_mode", None)
        if mode not in ("heat", "cool"):
            return
        edge = self.off_edge(mode)
        if edge is None:
            return
        peak = self.peak_at()
        key = (peak.schedule_id, peak.start)
        if self._floor_noted == key:
            return
        indoor = self.host.indoor_temp()
        if indoor is None:
            return
        margin = self._FLOOR_REACHED_MARGIN_F
        if (mode == "heat" and indoor > edge + margin) or (mode == "cool" and indoor < edge - margin):
            return
        self._floor_noted = key
        ae = self.host.engine
        action = ae.zone_hvac_action() if ae is not None else None
        _LOGGER.info(
            "TOU period Off: room reached the safe temperature (schedule=%s, mode=%s, limit_f=%.1f, indoor_f=%.1f, "
            "hvac_action=%s)",
            peak.schedule_id,
            mode,
            edge,
            indoor,
            action,
        )
        self.host.emit_event(
            "tou_peak_floor_reached",
            {
                "schedule_id": peak.schedule_id,
                "mode": mode,
                "limit_f": edge,
                "indoor_f": indoor,
                "hvac_action": action,
            },
        )
