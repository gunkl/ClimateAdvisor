"""The operation timeline in the running zone: the plan of the day that every surface shows (Issue #1230).

Occupant view: "Next 24 hours", the briefing, the Next Action card and the Windows recommended sensor all read this one
plan, so they tell the same story. From early evening until you get up it also says what to do about the bedroom
tonight (advice only).

The pure plan lives in ``operation_timeline`` and ``night_strategy``. Here: build the snapshot from the live plan, run
the per-day latch and keep the last result. Only the planning steps build the plan: the cycle, an occupancy change, the
5-minute tick and the briefing. A read never does. Nothing here writes to the engine, the classification or the
thermostat.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from time import perf_counter as _perf_counter
from time import thread_time as _thread_time
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import i18n, prediction_engines, self_measure, v4_shadow
from . import ventilation as vent_input  # Issue #1914
from .automation import _in_sleep_window, band_resolver_for, sleep_sensor_counts
from .classifier import DayClassification, ForecastSnapshot, classify_day
from .comfort_periods import comfort_setting, windows_ahead
from .const import (
    CONF_FAN_MODE,
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_NATURAL_VENT_DELTA,
    DEFAULT_COMFORT_COOL,
    DEFAULT_NATURAL_VENT_DELTA,
    FAN_MODE_DISABLED,
    NAT_VENT_HYSTERESIS_F,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
    PLAN_DAYS_AHEAD,
)
from .forecast_source import daily_entry_date, first_non_none
from .operation_timeline import (
    TIMELINE_OUTLOOK_MAX_HOURS,
    TIMELINE_TRIGGER_EVENTS,
    TimelineLatch,
    TimelineSnapshot,
)
from .operation_timeline import detail_dict as timeline_detail_dict
from .operation_timeline import to_dict as timeline_to_dict
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, schedule_time, sleep_plan
from .swing import measured_swing_f
from .temperature import display_temp, to_fahrenheit
from .time_utils import seconds_since
from .timeline_surfaces import (
    CardLive,
    apply_direction_veto,
    operations_lines,
    strip_spans,
    timeline_api_payload,
    timeline_windows,
)
from .v4_live import ForecastHost
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .automation import ComfortBand
    from .coordinator import ClimateAdvisorCoordinator
    from .early_start_live import EarlyStartLive
    from .v4_live import V4Live

_LOGGER = logging.getLogger(__name__)


class TimelineHost(ForecastHost):
    """What only this part asks of its zone: everything the plan of the day is made of. All of it is read, never
    changed."""

    @property
    def automation_enabled(self) -> bool:
        return bool(self._c.automation_enabled)

    # ---- the other features ----

    @property
    def early(self) -> EarlyStartLive:
        return self._c.early

    @property
    def v4(self) -> V4Live:
        return self._c.v4

    # ---- the plan ----

    @property
    def target_band(self) -> list[dict[str, Any]] | None:
        """The hourly target band of this cycle, None before the first one."""
        return self._c.target_band.schedule

    @property
    def pre_cool_target(self) -> float | None:
        """What tonight's overnight pre-cool cools to."""
        return self._c._pre_cool_target

    def classify_kwargs(self, *, seed_hysteresis: bool) -> dict[str, Any]:
        """The zone's settings that a day is classified with."""
        return self._c._classify_kwargs(seed_hysteresis=seed_hysteresis)

    def band_at_period_start(self, c: DayClassification, at: datetime, expansion_f: float) -> ComfortBand:
        """The temperatures in force when a high-cost period starts."""
        return self._c.target_band.band_at_period_start(c, at, expansion_f)

    def current_hold_payload(self) -> dict[str, Any] | None:
        return self._c.target_band.current_hold_payload()

    # ---- the forecasts of the house ----

    @property
    def v3_path(self) -> list[dict[str, Any]]:
        """The first model's predicted indoor curve of this cycle."""
        return self._c._last_predicted_indoor or []

    def primary_path(self) -> list[tuple[datetime, float]]:
        """The primary engine's own predicted path, empty while it is still learning."""
        chosen = prediction_engines.ENGINES[self.primary_engine_id()]
        if not prediction_engines.usable(chosen, self._c):
            return []
        return list(prediction_engines.primary_path(chosen.future_path(self._c)))

    def v3_path_with(self, now: datetime, **inputs: Any) -> list[dict[str, Any]]:
        """The first model's predicted indoor curve for a plan that is being tried out."""
        from .coordinator import _build_predicted_indoor_future

        return _build_predicted_indoor_future(self._c.weather.hourly, self._c.config, now, **inputs)

    def ventilation_forecast(self, now: datetime) -> vent_input.VentilationForecast | None:
        """What the ventilator is expected to do, None without one."""
        return self._c._ventilation_forecast(now)

    # ---- outdoor air now ----

    def humid_blocking_dp(self, now: datetime | None = None) -> float | None:
        """The outdoor dew point while the Humid-Air Guard keeps outdoor air out."""
        return self._c.outdoor_air.humid_blocking_dp(now)

    def card_live(self) -> CardLive | None:
        """The live readings that the Next Action card applies on top of the plan."""
        return self._c.signals.card_live()

    # ---- who follows the plan ----

    def push_windows_recommendation(self) -> None:
        """The Windows recommended entities read their answer again."""
        self._c.signals.push()

    def plan_ventilation(self, snap: TimelineSnapshot) -> None:
        """Outdoor-air ventilation is planned again from the same snapshot."""
        self._c.outdoor_air.plan_ventilation(snap)

    def note_loop_cost(self, what: str, cpu_s: float) -> None:
        """The install-wide self-measurement judges ``cpu_s`` against what the event loop may spend."""
        perf = getattr(self._c, "_perf", None)
        if perf is not None:
            perf.record_loop_cost(what, cpu_s)


class TimelineLive(ZonePart):
    """One zone's plan of the day and tonight's bedroom strategy. In memory only; event loop only.

    The generic ``update`` step is not used: the plan is built at the END of a cycle (``run("cycle")``), from what the
    cycle decided."""

    host: TimelineHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = TimelineHost(coordinator)
        # None until ``enable``: a partially built coordinator (tests via __new__, headless tools) plans nothing
        self.latch: TimelineLatch | None = None
        self.last_run: dict[str, Any] = {}
        # Issue #1730 phase 4: what this zone's build costs the loop (thread CPU: last / max / EWMA)
        self.cpu = self_measure.CostStat()
        self._failed_logged = False
        self._dirty: str | None = None  # the engine event that made the plan stale
        # Issue #1230 R6: tonight's bedroom strategy (advice) is computed beside the timeline and applied to it.
        self._night: dict[str, Any] | None = None
        self._night_failed_logged = False

    def enable(self) -> None:
        """This zone plans its day from now on (called while the zone is built)."""
        self.latch = TimelineLatch()

    def note_event(self, event_type: str) -> None:
        """An engine event that can change the plan marks the timeline stale; the 5-minute tick re-evaluates it."""
        if event_type in TIMELINE_TRIGGER_EVENTS and self.latch is not None:
            self._dirty = event_type

    def tick(self) -> None:
        """The 5-minute planning step: a marked change, or (Issue #1436 audit) a new local day the cycle has not planned
        yet, now that no read builds the plan."""
        reason = self._dirty
        if reason is None:
            latch = self.latch
            tl = latch.timeline if latch is not None else None
            if tl is not None and tl.day != dt_util.now().date():
                reason = "new_day"
        if reason is not None:
            self.run(reason)

    def run(self, trigger: str) -> None:
        """Rebuild (or keep) the timeline. Never raises into the cycle (first failure WARNING, repeats DEBUG)."""
        try:
            self._run(trigger)
            self._failed_logged = False
            if trigger != "cycle":  # the cycle's own listener update follows; out-of-cycle runs push a changed answer
                self.host.push_windows_recommendation()
        except Exception:  # noqa: BLE001 - the shadow must never affect the cycle
            if not self._failed_logged:
                self._failed_logged = True
                _LOGGER.warning(
                    "operation timeline (shadow) failed; the plan and the house are unaffected", exc_info=True
                )
            else:
                _LOGGER.debug("operation timeline (shadow) failed again", exc_info=True)

    def _run(self, trigger: str) -> None:
        latch = self.latch
        if latch is None or self.host.shut_down:
            return  # a partially built coordinator (tests via __new__, headless tools): the shadow is simply off
        c = self.host.classification
        if c is None:
            return
        self._dirty = None
        started = _perf_counter()
        cpu_started = _thread_time()  # the build runs on the loop thread: its thread CPU is what the loop paid
        snap = self._snapshot(c)
        force = trigger if trigger in ("occupancy",) else None
        outcome = latch.update(snap, force=force)
        self._apply_night(snap, outcome.regenerated)
        self.host.plan_ventilation(snap)  # Issue #1914: outdoor-air ventilation recommended (zones that have it)
        cost_ms = (_perf_counter() - started) * 1000.0
        self._record_cpu(_thread_time() - cpu_started)
        self.last_run = {
            "at": snap.now.isoformat(),
            "trigger": trigger,
            "ms": round(cost_ms, 1),
            "regenerated": outcome.regenerated,
            "reasons": list(outcome.reasons),
            "steps": len(outcome.timeline.steps),
            "generation": outcome.timeline.generation,
        }
        if outcome.regenerated:
            _LOGGER.info(
                "Operation timeline (shadow) regenerated: %s, %d steps, %.1f ms",
                ",".join(outcome.reasons),
                len(outcome.timeline.steps),
                cost_ms,
            )
        else:
            _LOGGER.debug("Operation timeline (shadow) kept: %d steps, %.1f ms", len(outcome.timeline.steps), cost_ms)

    def _record_cpu(self, cpu_s: float) -> None:
        """Issue #1730: keep last / max / EWMA of one build's thread CPU; the install-wide probe judges it against
        the loop budget. Measuring never raises into the cycle."""
        try:
            self.cpu.add(cpu_s * 1000.0)
            self.host.note_loop_cost("timeline build", cpu_s)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("timeline cpu record failed", exc_info=True)

    def _snapshot(self, c: DayClassification) -> TimelineSnapshot:
        """Everything the timeline reads, taken from the live plan (read-only)."""
        now = dt_util.now()
        ae = self.host.engine
        local_tz = now.tzinfo
        hourly = [(d if d.tzinfo is not None else d.replace(tzinfo=local_tz), t) for d, t in self.host.weather.points()]
        # Issue #1483: the plan's outlook runs on past the real hourly forecast on the daily highs and lows
        hourly_until = max((d for d, _t in hourly), default=None)
        hourly = self.host.weather.outlook_hourly(hourly, now)
        plan = self.host.window_advice.plan or {}
        cutoff = plan.get("nat_vent_cutoff")
        opportunity: list[tuple[time, time]] = []
        for start, end in (
            (c.window_opportunity_morning_start, c.window_opportunity_morning_end),
            (c.window_opportunity_evening_start, c.window_opportunity_evening_end),
        ):
            if start is not None and end is not None:
                opportunity.append((start, end))
        tou = self.host.tou.phase
        tou_ok = tou is not None and getattr(tou, "precondition_start", None) is not None
        reading = self.host.indoor_reading()
        # Issue #1230 R6 (X6): the plan list's window periods are judged on the PRIMARY engine's rates, exactly as the
        # decisions (nat-vent plan, TOU bank, ceiling guard) read them: v3 primary = v3's own model, a usable v4 =
        # v4's scalars over it, a v4 still learning = blanked (the engine's own recommendation stands, unvalidated).
        # It never reads v3's learned rates behind a v4 primary's back (O3), so every surface tells one story.
        model = dict(self.host.learned_model() or {})
        band_schedule = self.host.target_band
        tou_window = self.host.tou.bank_window()
        occupancy = self.host.occupancy_mode
        thermal_model = model
        ventilation = self.host.ventilation_forecast(now)  # Issue #1914

        def _path_fn(spans: Any) -> list[tuple[datetime, float]] | None:
            """Today's v3 predicted path with these window periods (v3 takes one span: the longest)."""
            # v3 takes one period per day (the longest): today's on today's date, tomorrow's on tomorrow's (#1391).
            day0 = now.date()
            today_sp = [ab for ab in spans if ab[0].date() == day0]
            tomorrow_sp = [ab for ab in spans if ab[0].date() == day0 + timedelta(days=1)]
            if today_sp:
                a, b = max(today_sp, key=lambda ab: ab[1] - ab[0])
                c2 = dataclasses.replace(
                    c, windows_recommended=True, window_open_time=a.time(), window_close_time=b.time()
                )
            else:
                c2 = dataclasses.replace(c, windows_recommended=False)
            tomorrow_w = None
            if tomorrow_sp:
                a, b = max(tomorrow_sp, key=lambda ab: ab[1] - ab[0])
                tomorrow_w = (True, a.time(), b.time())
            out = self.host.v3_path_with(
                now,
                current_indoor_temp=reading.primary_value,
                thermal_model=thermal_model,
                occupancy_mode=occupancy,
                classification=c2,
                band_schedule=band_schedule,
                tou_precondition_window=tou_window,
                tomorrow_window=tomorrow_w,
                zone_service=self.host.zone_service(),
                ventilation=ventilation,
            )
            pts = []
            for entry in out:
                ts = dt_util.parse_datetime(entry.get("ts", ""))
                if ts is not None:
                    pts.append((ts, float(entry["temp"])))
            return pts

        v3_pts: list[tuple[datetime, float]] = []
        for entry in self.host.v3_path:
            ts = dt_util.parse_datetime(entry.get("ts", ""))
            if ts is not None and entry.get("temp") is not None:
                v3_pts.append((ts, float(entry["temp"])))
        # DISPLAY: the selected model's own path for the "Next 24 hours" line and its text (v3 keeps the sources above).
        primary_id = self.host.primary_engine_id()
        selected_pts: list[tuple[datetime, float]] = []
        if primary_id != "v3":
            try:
                # Issue #1483: v4's display line runs up to a week, as far as the plan's outlook can reach. Still
                # learning: no path, and today's default path stands in.
                plan_end = now + timedelta(hours=TIMELINE_OUTLOOK_MAX_HOURS)
                selected_pts = [(t, v) for t, v in self.host.primary_path() if now <= t <= plan_end]
            except Exception:  # noqa: BLE001 - display only; v3's path stands in
                _LOGGER.debug("primary-engine timeline path failed", exc_info=True)
        sleep_entity = self.host.config.get("sleep_indoor_temp_entity")
        ceiling_breach = plan.get("ceiling_breach_time") if c.windows_recommended else None
        today_plan = {
            "date": now.date(),
            "day_type": c.day_type,
            "hvac_mode": c.hvac_mode,
            "trend_direction": c.trend_direction,
            "windows_recommended": bool(c.windows_recommended),
            "window_open_time": c.window_open_time,
            "window_close_time": c.window_close_time,
            "pre_condition": bool(c.pre_condition),
            "expected_high": c.today_high,
            "expected_low": c.today_low,
        }
        plan_days: list[dict[str, Any]] = [today_plan]
        try:
            tm = self.tomorrow_classified()
        except Exception:  # noqa: BLE001 - tomorrow's plan is optional context, never a reason to lose today's timeline
            tm = None
        if tm is not None:
            plan_days.append(
                {
                    "date": (now + timedelta(days=1)).date(),
                    "day_type": tm["day_type"],
                    "hvac_mode": tm["hvac_mode"],
                    "trend_direction": tm["trend_direction"],
                    "windows_recommended": bool(tm["windows_recommended"]),
                    "window_open_time": self.host.time_of(tm["window_open_time"]) if tm["window_open_time"] else None,
                    "window_close_time": self.host.time_of(tm["window_close_time"])
                    if tm["window_close_time"]
                    else None,
                    "pre_condition": bool(tm["pre_condition"]),
                    "expected_high": tm["expected_high"],
                    "expected_low": tm["expected_low"],
                }
            )
        # Issue #1483: each later day's own plan, for the outlook (a day with no plan is left out: windows closed)
        plan_days.extend(p for p in self.later_days(now) if p is not None)
        # The away/vacation TOU window (Issue #899) the engine widens the held band for.
        _tou_av: tuple[Any, Any, Any] = (None, None, None)
        if (
            self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
            and tou is not None
            and getattr(tou, "schedule_start", None) is not None
            and getattr(tou, "window_end", None) is not None
            and getattr(tou, "expansion_f", None)
        ):
            _tou_av = (tou.schedule_start, tou.window_end, tou.expansion_f)
        # Today's mode is the live classification's (also when no forecast is parseable yet: the surfaces quote it);
        # tomorrow's falls back to its own classification when the forecast does not reach it.
        day_modes = dict(self.host.day_modes(now, c))
        day_modes[now.date()] = c.hvac_mode
        for _pd in plan_days[1:]:
            day_modes.setdefault(_pd["date"], _pd["hvac_mode"])
        # Issue #1542: the plan simulates and promises only the families this zone serves now (equipment, lockouts
        # and season through the zone capability resolver); operation_timeline.zone_masked() applies it.
        service = self.host.zone_service()
        _tou_av_band: tuple[float, float] | None = None
        if _tou_av[0] is not None:
            try:
                _day_mode = day_modes.get(_tou_av[0].date(), c.hvac_mode)
                _period_band = self.host.band_at_period_start(replace(c, hvac_mode=_day_mode), _tou_av[0], _tou_av[2])
                _tou_av_band = (float(_period_band.floor), float(_period_band.ceiling))
            except Exception:  # noqa: BLE001 - the plan then quotes the plain widened setback
                _LOGGER.debug("away high-cost period band unavailable", exc_info=True)
        _nv_predicted = self.host.window_advice.predict_nat_vent_start(now, c)  # #1876 B-F7: (start, fan_starts_at)
        return TimelineSnapshot(
            now=now,
            zone=self.host.entry_id,
            can_heat=service.heat,
            can_cool=service.cool,
            released_now=tuple(f for f in ("heat", "cool") if service.released(f)),
            unit=self.host.config.get("temp_unit", "fahrenheit"),
            wake_time=self.host.time_of(schedule_time(self.host.config, CONF_WAKE_TIME, "06:30")),
            sleep_time=self.host.time_of(schedule_time(self.host.config, CONF_SLEEP_TIME, "22:30")),
            sleep_plan=sleep_plan(self.host.config),  # Issue #2008: each date's own times
            fan_mode=self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            comfort_cool=float(self.host.config.get("comfort_cool", DEFAULT_COMFORT_COOL)),
            comfort_cool_at=lambda at: float(
                comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=at)
            ),
            nat_vent_delta=float(self.host.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
            nat_vent_hysteresis_f=float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
            aggressive_savings=bool(self.host.config.get("aggressive_savings", False)),
            house_stepper=self.host.house_stepper(),  # Issue #1546 (part 2): the source in use's house model
            sleep_sensor_label="bedroom sensor" if sleep_entity else None,
            sleep_gap_f=self._sleep_gap_f(reading.primary_value, sleep_entity),
            primary_sensor_label="thermostat",
            band_at=band_resolver_for(
                c,
                self.host.config,
                self.host.emitter.early_stop_until,
                hold_at=self.host.hold_at(),
                peak_at=self.host.tou.peak_at,
            ),
            occupancy_mode=self.host.occupancy_mode,
            day_modes=day_modes,
            day_type=c.day_type,
            windows_recommended=bool(c.windows_recommended),
            window_open_time=c.window_open_time,
            window_close_time=c.window_close_time,
            nat_vent_cutoff=cutoff if isinstance(cutoff, datetime) else None,
            evening_open_time=plan.get("evening_open_time")
            if isinstance(plan.get("evening_open_time"), datetime)
            else None,
            opportunity_spans=tuple(opportunity),
            pre_cool_trigger=self.host.pre_cool_at,
            pre_cool_target=self.host.pre_cool_target,
            tou_precondition_start=getattr(tou, "precondition_start", None) if tou_ok else None,
            tou_schedule_start=getattr(tou, "schedule_start", None) if tou_ok else None,
            tou_target=getattr(tou, "target", None) if tou_ok else None,
            tou_mode=getattr(tou, "mode", None) if tou_ok else None,
            briefing_time=self.host.time_of(self.host.config.get("briefing_time", "06:00")),
            tou_av_start=_tou_av[0],
            tou_av_end=_tou_av[1],
            tou_av_expansion_f=_tou_av[2],
            tou_av_band=_tou_av_band,
            # Issue #1984: the "Lower" high-cost periods ahead (the band during them comes from band_at)
            tou_peaks=tuple(
                (p.start, p.end)
                for p in self.host.tou.peak_windows(now, timedelta(hours=48))
                if p.start is not None and p.end is not None
            ),
            comfort_periods=windows_ahead(self.host.config, now, timedelta(hours=48)),  # Issue #2004
            early_starts=self.host.early.planned_steps(),
            arrival=self.host.arrival.times(),
            ceiling_breach=ceiling_breach if isinstance(ceiling_breach, datetime) else None,
            nat_vent_predicted_start=_nv_predicted[0],
            nat_vent_predicted_fan_starts_at=_nv_predicted[1],  # Issue #1876: the start would begin idle
            # Issue #1876 A-F6 / #1879: the room the predicted start reads (the sleep sensor only inside the night)
            sleep_room=self.host.window_advice.bedtime_room()
            if _nv_predicted[0] is not None and _in_sleep_window(_nv_predicted[0], self.host.config)
            else "house",
            plan_days=plan_days,
            indoor=reading.value,
            indoor_primary=reading.primary_value,
            outdoor=self.host.outdoor_temp,
            thermostat_mode=self.host.thermostat_mode(),
            windows_physically_open=self.host.any_sensor_open(),
            hourly=hourly,
            hourly_until=hourly_until,
            thermal_model=model or None,
            v3_path=v3_pts,
            selected_path=selected_pts,
            selected_path_model=primary_id,
            path_fn=_path_fn,
            automation_enabled=self.host.automation_enabled,
            manual_override_active=bool(ae._manual_override_active),
            grace_active=bool(ae._grace_active),
            grace_end=dt_util.parse_datetime(ae._grace_end_time) if isinstance(ae._grace_end_time, str) else None,
            paused_by_door=bool(ae._paused_by_door),
            nat_vent_active=bool(ae._natural_vent_active),
            # Issue #1692: the live latch only; Issue #1867: or the user's "Outdoor air not suitable" entity
            humid_air_blocks=self.host.humid_blocks(now) is not None or self.host.outdoor_air_blocked(),
        )

    def later_days(self, now: datetime) -> list[dict[str, Any] | None]:
        """The plan of each day after tomorrow, in order, up to today + ``PLAN_DAYS_AHEAD`` (Issue #1483).

        Occupant view: a warm spell on Thursday shows Thursday's own window period, in v4's week-long line and in the
        plan's outlook, not a week of closed windows. Each day is classified from its own daily forecast high and low
        exactly the way tomorrow's is (``tomorrow_classified``: that day's high/low in the "today" position,
        trend stable, no hysteresis seed). A day the daily forecast does not cover, or that has no high or no low, is
        ``None`` (no plan: windows closed). Each plan has the keys of a timeline ``plan_days`` entry. No decision reads
        it: v4's display line and the plan's outlook only.
        """
        out: list[dict[str, Any] | None] = []
        try:
            unit = self.host.config.get("temp_unit", "fahrenheit")
            by_date: dict[date, dict] = {}
            for given in self.host.weather.daily or []:
                d = daily_entry_date(given)
                if d is not None:
                    by_date.setdefault(d, given)
            today = now.date()
            prev_low: float | None = None
            prev = by_date.get(today + timedelta(days=1))
            if prev is not None:
                raw = first_non_none(prev.get("templow"), prev.get("tempLow"))
                prev_low = to_fahrenheit(raw, unit) if raw is not None else None
            for k in range(2, PLAN_DAYS_AHEAD + 1):
                day = today + timedelta(days=k)
                entry = by_date.get(day)
                hi_raw = first_non_none(entry.get("temperature"), entry.get("tempHigh")) if entry else None
                lo_raw = first_non_none(entry.get("templow"), entry.get("tempLow")) if entry else None
                if hi_raw is None or lo_raw is None:
                    out.append(None)
                    prev_low = None
                    continue
                hi, lo = to_fahrenheit(hi_raw, unit), to_fahrenheit(lo_raw, unit)
                day_class = classify_day(
                    ForecastSnapshot(
                        today_high=hi,
                        today_low=lo,
                        tomorrow_high=hi,
                        tomorrow_low=lo,
                        current_outdoor_temp=prev_low if prev_low is not None else lo,
                    ),
                    **self.host.classify_kwargs(seed_hysteresis=False),
                )
                out.append(
                    {
                        "date": day,
                        "day_type": day_class.day_type,
                        "hvac_mode": day_class.hvac_mode,
                        "trend_direction": day_class.trend_direction,
                        "windows_recommended": bool(day_class.windows_recommended),
                        "window_open_time": day_class.window_open_time,
                        "window_close_time": day_class.window_close_time,
                        "pre_condition": bool(day_class.pre_condition),
                        "expected_high": hi,
                        "expected_low": lo,
                    }
                )
                prev_low = lo
        except Exception:  # noqa: BLE001 - optional context: the later days have no plan (windows closed)
            _LOGGER.debug("later-day plans failed", exc_info=True)
            return []
        return out

    def _sleep_gap_f(self, primary_f: float | None, sleep_entity: str | None) -> float | None:
        """The thermostat's room minus the sleep sensor now, internal F (Issue #1553); None when either is missing.

        The plan holds the thermostat's room this far from the band in the sleep window, as the remote-sensor outer loop
        (#1194) does to bring the bedroom into it. Pure read."""
        if not sleep_entity or not isinstance(primary_f, int | float):
            return None
        bed = self.host.chart_indoor_sensors().get(sleep_entity)
        return float(primary_f) - float(bed) if isinstance(bed, int | float) else None

    def _apply_night(self, snap: TimelineSnapshot, regenerated: bool) -> None:
        """Plan tonight's bedroom strategy and add it to the held timeline (Issue #1230 R6). Never raises.

        Occupant view: from early evening until you get up, "Next 24 hours", the briefing and the Next Action also say
        what to do about the bedroom tonight (open the windows until about 1 AM, then close up), with CA's own line
        about what it holds. Advice only (DP-7): nothing here starts a fan or moves a setpoint.

        The strategy is planned when it has not been for this night, when the plan regenerated, when the evidence
        (model, validation) changed or after an hour; between those it is re-applied from the cache every cycle
        (the builder's fresh path replaces the night's path each update). Predicted figures show whenever the bedroom
        model has at least medium confidence; there is no accuracy gate."""
        latch = self.latch
        if latch is None or latch.timeline is None:
            return
        try:
            from . import night_replay, night_strategy  # noqa: PLC0415 - lazy: a broken engine costs the plan only

            now = snap.now
            if not self.host.engine_running("v4"):
                self._night = {"strategy": None, "reason": "v4_off", "at": now}
                return
            cache = self._night
            window = None
            if snap.sleep_time is not None and snap.wake_time is not None:
                window = v4_shadow.night_window(now, snap.sleep_time, snap.wake_time, snap.sleep_plan)
            if window is None or snap.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
                self._night = {"strategy": None, "reason": "no_night_in_view", "at": now}
                return
            start, end = window
            model_dict = self.host.v4.model
            record = self.host.v4.night_record
            evidence_key = (
                (model_dict or {}).get("fitted_at"),
                (record or {}).get("generated"),
                end.isoformat(),
            )
            age = seconds_since(cache["at"], now=now) if cache and isinstance(cache.get("at"), datetime) else None
            retry_s = 600.0 if cache is not None and cache.get("strategy") is None else 3600.0
            if cache is None or regenerated or cache.get("key") != evidence_key or age is None or age >= retry_s:
                strategy, reason = self._plan_night(snap, start, end, night_replay, night_strategy, model_dict, record)
                if strategy is None and cache and cache.get("strategy") is not None and (age or 0.0) < 10800.0:
                    strategy, reason = cache["strategy"], cache.get("reason", "ok")  # keep the last good plan briefly
                self._night = cache = {
                    "strategy": strategy,
                    "reason": reason,
                    "at": now,
                    "key": evidence_key,
                }
            strategy = cache.get("strategy") if cache else None
            if strategy is None:
                return
            # Issue #1692: tonight's open-window options are withheld while the live humid-air latch blocks
            strategy = night_strategy.withhold_outdoor_air(
                strategy, self.host.humid_blocking_dp(now), outdoor_air_blocked=self.host.outdoor_air_blocked()
            )
            unit = snap.unit
            latch.amend(lambda tl: night_strategy.apply_night_strategy(tl, strategy, unit=unit, now=now))
            self._night_failed_logged = False
        except Exception:  # noqa: BLE001 - advice must never cost the plan or the cycle
            if not self._night_failed_logged:
                self._night_failed_logged = True
                _LOGGER.warning("night strategy failed; the plan and the house are unaffected", exc_info=True)
            else:
                _LOGGER.debug("night strategy failed again", exc_info=True)

    def forget_night(self) -> None:
        """The recorded nights behind the advice were evaluated again: the next cycle plans the night anew."""
        self._night = None

    def _plan_night(
        self,
        snap: TimelineSnapshot,
        start: datetime,
        end: datetime,
        night_replay: Any,
        night_strategy: Any,
        model_dict: dict[str, Any] | None,
        record: dict[str, Any] | None,
    ) -> tuple[Any, str]:
        """``(NightStrategy | None, reason)`` for the night ``start``..``end`` from the live v4 state (pure reads)."""
        if model_dict is None:
            return None, "no_model"
        future = self.host.v4.last_future
        if not future or not future.get("corrected"):
            return None, "no_forecast"
        band = snap.band_at(start + timedelta(minutes=1), snap.occupancy_mode) if snap.band_at else None
        if band is None:
            return None, "no_band"
        row = self.host.chart_log.last_entry() or {}
        current: dict[str, float | None] = dict(row.get("indoor_sensors") or {})
        current["_ca"] = row.get("indoor")
        if snap.indoor_primary is not None:
            current.setdefault(str(model_dict.get("primary")), snap.indoor_primary)
        held = self.latch.timeline if self.latch is not None else None
        path = [(p.ts, p.temp_f) for p in (held.path if held is not None else ()) if p.sensor == "_ca"]
        # Issue #1544: the night plan runs only the families the zone serves (the timeline snapshot's own answer).
        model_thermal = snap.thermal_model or {}
        sleep_entity = self.host.config.get("sleep_indoor_temp_entity")
        # Issue #1826: the bedroom sensor does not count on away/vacation nights, so the night plan targets the primary.
        if not sleep_sensor_counts(True, snap.occupancy_mode):
            sleep_entity = None
        inp = v4_shadow.night_inputs(
            model_dict=model_dict,
            start=start,
            end=end,
            now=snap.now,
            fan_mode=self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            corrected_outdoor=future["corrected"],
            predictions=future.get("predictions"),
            current_readings=current,
            floor_f=float(band.floor),
            ceiling_f=float(band.ceiling),
            target_sensor=sleep_entity or None,
            evidence=night_replay.evidence_from_record(record),
            validation=night_strategy.NightValidation.from_dict(record) if record else None,
            can_heat=snap.can_heat,
            can_cool=snap.can_cool,
            swing_heat_f=model_thermal.get("swing_heat_f"),
            swing_cool_f=model_thermal.get("swing_cool_f"),
            # Issue #1477 owner decision: the emulated bedroom loop uses the measured swing, like the live loop
            loop_swing_heat_f=measured_swing_f(model_thermal, "heat"),
            loop_swing_cool_f=measured_swing_f(model_thermal, "cool"),
            mass_f=self.host.v4.mass_f,
            path=path,
            unit=snap.unit,
            # Issue #1593: a night already under way starts from the live loop and the run in progress
            **self.host.v4.night_loop_now(snap.now),
        )
        if inp is None:
            return None, "cannot_plan"
        plan = night_strategy.plan_night(inp)
        return plan, "ok"

    def shown(self, *, live: bool = True) -> Any:
        """The timeline the occupant-facing surfaces read (Issue #1230 R3b), or None (no plan yet / degraded).

        ``live`` (default) marks the window step the live direction rule vetoes right now as held, so the plan list, the
        briefing and the REST body say what the Next Action card says (``timeline_surfaces.apply_direction_veto``);
        ``live=False`` is the plan as latched (the card applies the veto itself with the readings it was handed).

        READ ONLY (Issue #1436 mirror audit): it returns the plan as latched and never builds or refreshes it. Only the
        planning steps build it (``run``: the cycle, the occupancy change, the 5-minute tick for a
        marked change or a new local day, the briefing send). Before, any read older than two minutes rebuilt it, so a
        read in the middle of a cycle (a chart row, a card refresh, a REST call) latched the day's plan from
        half-updated inputs (real HA: the evening window step moved from 7:30 PM to 7:00 PM and was marked done). Before
        the first plan, or on a new local day before its plan, it returns None: "no plan yet" (the REST endpoint answers
        503, the cards use their documented degraded path). Never raises.
        """
        latch = self.latch
        if latch is None or self.host.shut_down or self.host.classification is None:
            return None
        try:
            tl = latch.timeline
            if tl is None or tl.day != dt_util.now().date():
                return None
            return self._apply_direction_veto(tl) if live else tl
        except Exception:  # noqa: BLE001 - a surface falls back to its degraded path rather than fail
            _LOGGER.debug("surface timeline unavailable", exc_info=True)
            return None

    def _apply_direction_veto(self, tl: Any) -> Any:
        """``tl`` with the window step the live direction rule vetoes marked held (never raises, never stores)."""
        try:
            live = self.host.card_live()
            return tl if live is None else apply_direction_veto(tl, dt_util.now(), live)
        except Exception:  # noqa: BLE001 - a surface keeps the plan as latched rather than fail
            _LOGGER.debug("live direction veto unavailable", exc_info=True)
            return tl

    def payload(self) -> dict[str, Any] | None:
        """The REST body for ``GET /api/climate_advisor/timeline``: contract dict in the display unit + ``detail``."""
        tl = self.shown()
        if tl is None:
            return None
        unit = self.host.config.get("temp_unit", "fahrenheit")
        lang = i18n.hass_language(
            self.host.hass
        )  # Issue #1341: prose in the backend language, ``*_msg`` wire siblings kept
        out = timeline_api_payload(timeline_to_dict(tl), timeline_detail_dict(tl), unit, display_temp, lang)
        # Issue #1404: the hold in force now (a time-of-use bank), for the plan list's "Now" row. A view field like
        # text_short: the stored timeline contract and its steps are unchanged.
        out["current_hold"] = self.host.current_hold_payload()
        # Issue #1436: the chart's activity strips right of NOW, read off this same plan (a view field like text_short).
        out["strips"] = strip_spans(tl, dt_util.now(), lang)
        return out

    def operations_lines(self, lang: str | None = None) -> list[str]:
        """The briefing's operations section (read from the timeline), or [] without one. ``lang``: the language
        (default: Home Assistant's; the assistant's ``describe_zone`` asks for English, AI input, Issue #1943)."""
        tl = self.shown()
        if tl is None:
            return []
        return operations_lines(tl, dt_util.now(), lang=lang or i18n.hass_language(self.host.hass))

    def night_payload(self) -> tuple[dict[str, Any] | None, str]:
        """``(body, reason)`` for ``GET /api/climate_advisor/night_strategy``: the strategy in the display unit.

        ``body`` is None (the view answers 503) until a night is in view and planned; ``reason`` says why. The same
        figures-hidden rule as the timeline step applies: none below medium confidence (no accuracy gate)."""
        try:
            from . import night_strategy  # noqa: PLC0415

            # read only (Issue #1436 audit): the night strategy is planned with the timeline, by its planning steps
            cache = self._night or {}
            strategy = cache.get("strategy")
            if strategy is None:
                return None, str(cache.get("reason") or "not_ready")
            strategy = night_strategy.withhold_outdoor_air(  # Issues #1692 / #1867
                strategy, self.host.humid_blocking_dp(), outdoor_air_blocked=self.host.outdoor_air_blocked()
            )
            unit = self.host.config.get("temp_unit", "fahrenheit")
            body = night_strategy.api_payload(
                strategy, unit=unit, convert=display_temp, lang=i18n.hass_language(self.host.hass)
            )
            return body, "ok"
        except Exception:  # noqa: BLE001 - a read-only view answers "not ready", never a 500
            _LOGGER.debug("night_strategy_payload failed", exc_info=True)
            return None, "error"

    # ---- tomorrow, as one day ----

    def tomorrow_plan(self) -> dict | None:
        """Tomorrow's plan for the Analysis "Tomorrow (plan)" column (Issue #1230 R3b: read from the timeline).

        Day type, trend, mode, pre-condition and the expected range are the classification facts the timeline was built
        from (``detail.days``); the window times are the timeline's own window steps for tomorrow, so the column shows
        exactly the periods the plan holds (none when the plan rejected them). Without a timeline the previous
        classification-only projection answers.
        """
        base = self.tomorrow_classified()
        if base is None:
            return None
        tl = self.shown()
        if tl is None:
            return base
        tomorrow = (dt_util.now() + timedelta(days=1)).date()
        day = next((d for d in getattr(tl, "days", ()) if d.get("date") == tomorrow), None)
        periods = [(a, b) for a, b in timeline_windows(tl, tomorrow).periods if a is not None]
        out = dict(base)
        if day is not None:
            for key in ("day_type", "trend_direction", "hvac_mode", "pre_condition", "expected_high", "expected_low"):
                if key in day:
                    out[key] = day[key]
        out["windows_recommended"] = bool(periods)
        out["window_open_time"] = periods[0][0].time().isoformat() if periods else None
        out["window_close_time"] = periods[-1][1].time().isoformat() if periods else None
        return out

    def tomorrow_classified(self) -> dict | None:
        """Return a projected plan for tomorrow based on current classification (the timeline's input)."""
        c = self.host.classification
        if not c:
            return None

        tomorrow_str = (dt_util.now() + timedelta(days=1)).strftime("%Y-%m-%d")

        # Classify tomorrow by swapping tomorrow's temps into "today" position.
        # Trend will show as "stable" since we lack the day-after-tomorrow forecast.
        tomorrow_forecast = ForecastSnapshot(
            today_high=c.tomorrow_high,
            today_low=c.tomorrow_low,
            tomorrow_high=c.tomorrow_high,
            tomorrow_low=c.tomorrow_low,
            current_outdoor_temp=c.today_low,
            low_is_estimated=c.tomorrow_low_is_estimated,
            tomorrow_low_is_estimated=c.tomorrow_low_is_estimated,
        )
        tomorrow_class = classify_day(tomorrow_forecast, **self.host.classify_kwargs(seed_hysteresis=False))

        return {
            "date": tomorrow_str,
            "day_type": tomorrow_class.day_type,
            "trend_direction": tomorrow_class.trend_direction,
            "hvac_mode": tomorrow_class.hvac_mode,
            "windows_recommended": tomorrow_class.windows_recommended,
            "window_open_time": (
                tomorrow_class.window_open_time.isoformat() if tomorrow_class.window_open_time else None
            ),
            "window_close_time": (
                tomorrow_class.window_close_time.isoformat() if tomorrow_class.window_close_time else None
            ),
            "pre_condition": tomorrow_class.pre_condition,
            "expected_high": c.tomorrow_high,
            "expected_low": c.tomorrow_low,
        }

    def debug(self) -> dict[str, Any]:
        """The timeline for the debug payload: steps, path, runs, window candidates, the last run's cost."""
        try:
            latch = self.latch
            tl = latch.timeline if latch is not None else None
            out: dict[str, Any] = {
                "shadow": False,  # Issue #1230 R3b: authoritative - the surfaces read this
                "unit": self.host.config.get("temp_unit", "fahrenheit"),
                "last_run": dict(self.last_run),
            }
            if tl is not None:
                # The frozen contract dict (temperatures in internal degrees F) plus the builder's working data.
                out.update(timeline_to_dict(tl))
                out["detail"] = timeline_detail_dict(tl)
            return out
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("timeline_debug failed", exc_info=True)
            return {"shadow": True, "error": True}
