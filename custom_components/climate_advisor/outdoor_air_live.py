"""Whether outdoor air may come in, in the running zone: the Humid-Air Guard, the "Outdoor air not suitable" entity and
the mechanical ventilator (Issues #1690, #1691, #1692, #1867, #1914).

Occupant view: no fan start and no "open the windows" while the air outside would make the house humid, or while your
own entity says that the outdoor air is not suitable; when outdoor-air ventilation is worth turning on, and what the
ventilator is expected to do in the forecast (Climate Advisor never commands it).

The pure halves: ``humidity_facts`` (the dew point, the guard's rule and its latches), ``operation_timeline`` (the
ventilation plan) and ``ventilation`` (what the ventilator does). ``readings`` reads the dew points. The engine owns
both refusals of a fan start; every advice surface reads the same answer from here. Nothing is saved: a restart reads
and plans again.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import ventilation as vent_input
from .const import CONF_OUTDOOR_AIR_BLOCK_ENTITY
from .humidity_facts import (
    HUMID_AIR_CEILING_LATCH,
    HUMID_AIR_WETTER_LATCH,
    SIGNAL_INDOOR,
    SIGNAL_OUTDOOR,
    HumidAirVerdict,
    decision_dew_point,
    fmt_dp_log,
    humid_air_ceiling_from_config,
    step_humid_latches,
)
from .humidity_sources import ROLE_INDOOR_DAY, ROLE_INDOOR_SLEEP, ROLE_OUTDOOR
from .operation_timeline import TimelineSnapshot, VentilationPlan, evaluate_ventilation
from .time_utils import seconds_since
from .ventilation_signal import outdoor_air_ventilation_entity
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .readings_live import ReadingsLive
    from .sensor_health_live import SensorHealthLive

_LOGGER = logging.getLogger(__name__)


class OutdoorAirHost(ZoneHost):
    """What only this part asks of its zone."""

    @property
    def readings(self) -> ReadingsLive:
        return self._c.readings

    @property
    def sensor_health(self) -> SensorHealthLive:
        """It announces where the outdoor dew point comes from."""
        return self._c.sensor_health

    def cooling(self) -> bool:
        """A cooling run is being counted."""
        return self._c.day_record.session_mode == "cool"

    def count_cooling_minutes(self) -> None:
        """Add the cooling minutes since the last count to the day's record now."""
        self._c.day_record.flush_runtime("cool")

    def kept_chart_rows(self) -> list[dict[str, Any]]:
        """The rows of the chart's history, none in a zone built without its files."""
        return list(getattr(self._c.chart.log, "_entries", None) or [])

    @property
    def event_log(self) -> list[Any]:
        """The Activity events, oldest first. Read only."""
        return getattr(self._c, "_event_log", None) or []


class OutdoorAirLive(ZonePart):
    """Outdoor air for one zone: kept out, allowed, or worth letting in."""

    host: OutdoorAirHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = OutdoorAirHost(coordinator)
        # Issue #1690: the humid latches (all event-loop writes; the readers are pure).
        self.humid_latches: dict[str, bool] = {}
        # Issue #1867: the "Outdoor air not suitable" entity as last seen
        # (None = not read yet; the first read that finds it on counts as turning on).
        self._was_blocked: bool | None = None
        self._unsub: Callable[[], None] | None = None
        self._ventilation_plan: VentilationPlan | None = None
        self._usual_hours: tuple[datetime, frozenset[int]] | None = None  # the usual recovery hours, and of which hour

    async def async_start(self) -> None:
        """Listen to the "Outdoor air not suitable" entity (Issue #1867). Not configured: nothing subscribed."""
        entity = self.host.config.get(CONF_OUTDOOR_AIR_BLOCK_ENTITY)
        if not isinstance(entity, str) or not entity:
            return
        self._unsub = async_track_state_change_event(self.host.hass, entity, self.host.scoped(self._async_changed))

    def stop(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    # ---- the Humid-Air Guard ----

    def sample_humidity(self, now: datetime) -> None:
        """The 5-minute dew-point sample (Issue #1690): event loop only, the one writer of the dew-point state.

        Warms the device lookups the pure readers use, notes sensors coming back from unavailable (the
        ``paired_glitch`` "first reading after unavailable" rule for entities without a listener), stores one sample
        per signal (a lasting unknown forgets the old samples, a momentary glitch keeps them) and steps the humid
        latches (``humidity_facts.step_humid_latches``: ``LATCH_SPECS`` -- the H1 wetter latch and the H2 HVAC-fan
        restrict latch, Issue #1693 -- plus the H1 ceiling from the options, Issue #1691). Logs at DEBUG only:
        nothing is decided here.
        """
        watch = self.host.readings.reconnect
        history = self.host.readings.dew_point_history
        for role in (ROLE_INDOOR_DAY, ROLE_INDOOR_SLEEP, ROLE_OUTDOOR):
            chosen, sources, fallback = self.host.readings.humidity_role_inputs(role)
            exclude = role != ROLE_OUTDOOR
            watched: list[str] = [e for e in (chosen, fallback) if isinstance(e, str) and e]
            for eid in sources:
                if isinstance(eid, str) and eid:
                    watched.append(eid)
                    watched.extend(self.host.readings.companion_sensors(eid, "humidity", exclude))
            if isinstance(chosen, str) and chosen:
                watched.extend(self.host.readings.companion_sensors(chosen, "temperature", exclude))
            for eid in dict.fromkeys(watched):
                watch.observe(eid, self.host.hass.states.get(eid))
        if self.host.cooling():
            # Issue #1695: credit the cooling minutes since the last flush under the humid-overcool verdict they ran
            # with, before this sample enters the window and the latch moves (the humid-cooling minutes the "Turn on
            # Humid Overcool" suggestion reads).
            self.host.count_cooling_minutes()
        dew_points: dict[str, float | None] = {}
        for signal in (SIGNAL_INDOOR, SIGNAL_OUTDOOR):
            reading = self.host.readings.dew_point_now(signal, now)
            if reading.known and reading.dp_f is not None:
                history.add(signal, now, reading.dp_f, reading.humidity_source)
            elif reading.reason != "glitch":
                history.clear(signal)
            dew_points[signal] = decision_dew_point(reading, history, signal, now).dp_f
            if signal == SIGNAL_OUTDOOR:
                self.host.sensor_health.note_outdoor_dew_point(reading)
            _LOGGER.debug(
                "Dew point sample: signal=%s dp_f=%s reason=%s humidity=%s temperature=%s",
                signal,
                fmt_dp_log(reading.dp_f),
                reading.reason,
                reading.humidity_source,
                reading.temp_source,
            )
        self.humid_latches = step_humid_latches(
            dew_points,
            self.humid_latches,
            ceiling_f=humid_air_ceiling_from_config(self.host.config),
        )
        # Issue #1691 (review B1): the humid spell ends on this tick when no H1 latch is on, so the next refused fan
        # start writes its Activity row again (the one reset site; it runs whether or not any start decision ran).
        if not any(self.humid_latches.get(n) for n in (HUMID_AIR_CEILING_LATCH, HUMID_AIR_WETTER_LATCH)):
            limits = getattr(getattr(self.host, "engine", None), "fan_limits", None)
            note = getattr(limits, "note_humid_spell_over", None)
            if callable(note):
                note()

    def humid_verdict(self, now: datetime | None = None) -> HumidAirVerdict | None:
        """The humid-air guard's verdict on this zone's facts now (Issues #1691/#1692), or None when it cannot be read.

        One call for every advice surface (the windows gate, the Next Action card, the plan's window step, the night
        strategy, the close-the-windows notice, the Status line, the briefing), on the same facts and latches the fan
        starts read, so the fan and the advice never disagree. Never raises: a failure reads as "not blocking"
        (today's behaviour).
        """
        try:
            at = now or dt_util.now()
            ae: Any = getattr(self.host, "engine", None)
            if not callable(getattr(getattr(ae, "fan_limits", None), "humid_air_verdict", None)):
                return None
            # The one rule: Issue #1691's engine read, with this coordinator's facts passed in (the engine method is
            # ``humid_air_verdict_from_facts`` + ``humid_air_ceiling_from_config``; no second copy here). A test
            # stand-in engine that answers something else reads as "not blocking".
            verdict = self.host.decide_sync(ae.fan_limits.humid_air_verdict, at, facts_at=at)
            return verdict if isinstance(verdict, HumidAirVerdict) else None
        except Exception:  # noqa: BLE001 - advice never fails on the humidity read; unknown = today's behaviour
            _LOGGER.debug("humid-air verdict unavailable", exc_info=True)
            return None

    def humid_blocks(self, now: datetime | None = None) -> HumidAirVerdict | None:
        """The verdict while the humid-air guard withholds outdoor air (Issue #1692), None when it does not.

        The ONE "is it blocking?" read for the advice surfaces. A blocking verdict always carries the outdoor dew point
        (both clauses need it). Read it once per decision pass and hand it on (``_outdoor_direction_ok(humid=...)``)."""
        humid = self.humid_verdict(now)
        if humid is None or not humid.blocks or humid.outdoor_dp_f is None:
            return None
        return humid

    def humid_blocking_dp(self, now: datetime | None = None) -> float | None:
        """The outdoor dew point (internal °F) while the humid-air guard blocks, else None (Issue #1692)."""
        humid = self.humid_blocks(now)
        return float(humid.outdoor_dp_f) if humid is not None and humid.outdoor_dp_f is not None else None

    # ---- the "Outdoor air not suitable" entity (Issue #1867) ----

    def blocked(self) -> bool:
        """Whether the zone's "Outdoor air not suitable" entity reads on (Issue #1867). The engine's one read
        (``FanLimits.outdoor_air_blocked``), so the fan starts and every advice surface agree. Never raises:
        no engine, no setting, or an unreadable entity = not blocking."""
        limits = getattr(getattr(self.host, "engine", None), "fan_limits", None)
        getter = getattr(limits, "outdoor_air_blocked", None)
        if not callable(getter):
            return False
        try:
            return getter() is True
        except Exception:  # noqa: BLE001 - advice never fails on this read; unreadable = not blocking
            return False

    async def _async_changed(self, _event: Event) -> None:
        await self.async_update("signal")

    async def async_update(self, trigger: str) -> None:
        """One "Outdoor air not suitable" step (Issue #1867), on the entity's change and on the 5-minute tick. Never
        raises.

        While it is on: Climate Advisor's own fan / window-cooling session is ended
        (``AutomationEngine.stop_fan_for_outdoor_air``; an occupant's fan is never touched) and the window advice is
        withdrawn (``window_advice.apply_outdoor_gate``). The tick repeats the stop, so a session restored at startup or
        whose stop was deferred by the fan-toggle floor is ended too. Turning on or off, or a stop, refreshes the plan
        so every advice surface (Next Action, the Windows recommended sensor, the briefing) says so at once; turning
        off lets the next classification give the window advice back.
        """
        try:
            blocked = self.blocked()
            was = self._was_blocked
            self._was_blocked = blocked
            flipped = blocked != bool(was)
            if flipped:
                _LOGGER.info(
                    "Outdoor air %s (zone=%s, trigger=%s)",
                    "not suitable: no window advice, no fan or window cooling started" if blocked else "suitable again",
                    self.host.log_id,
                    trigger,
                )
            ae = self.host.engine
            stopped = False
            if not blocked:
                if flipped and ae is not None:
                    ae.fan_limits.note_outdoor_air_clear()
            elif ae is not None and self.host.settling:
                _LOGGER.debug("Outdoor air not suitable: the stop waits for the end of startup coalescing")
            elif ae is not None:
                stopped = bool(await self.host.decide(ae.fan_limits.stop_fan_for_outdoor_air))
            if blocked:
                self.host.window_advice.apply_outdoor_gate()
            if flipped or stopped:
                await self.host.request_refresh()
        except Exception:  # noqa: BLE001 - this step must never break a listener or the tick
            _LOGGER.warning("Outdoor-air step failed (trigger=%s)", trigger, exc_info=True)

    # ---- outdoor-air ventilation (Issue #1914) ----

    def _ventilation_running(self) -> bool:
        """Whether the zone's outdoor-air ventilation entity (bypass / fresh-air mode) reads on now. Only ``on`` counts;
        unset, off, unavailable or a missing entity read as not running. Never raises."""
        entity = outdoor_air_ventilation_entity(self.host.config)
        if entity is None:
            return False
        try:
            state = self.host.hass.states.get(entity)
        except Exception:  # noqa: BLE001 - a state read never breaks the plan; unreadable = not running
            return False
        return getattr(state, "state", None) == "on"

    def plan_ventilation(self, snap: TimelineSnapshot) -> None:
        """Re-plan outdoor-air ventilation from the timeline's snapshot (Issue #1914). Only in a zone with the
        outdoor-air ventilation setting; in memory only (nothing stored). A failure keeps the last plan.
        Never raises."""
        try:
            if outdoor_air_ventilation_entity(self.host.config or {}) is None:
                self._ventilation_plan = None
                return
            plan = evaluate_ventilation(snap, running=self._ventilation_running())
        except Exception:  # noqa: BLE001 - the signal must never affect the plan or the cycle
            _LOGGER.debug("outdoor-air ventilation plan failed", exc_info=True)
            return
        prev: VentilationPlan | None = self._ventilation_plan
        self._ventilation_plan = plan
        changed = prev is None or (prev.ready, prev.spans()) != (plan.ready, plan.spans())
        if changed:
            _LOGGER.info(
                "Outdoor-air ventilation plan %s: grade=%s running=%s periods=%s",
                "updated" if plan.ready else "learning (bypass rate not learned yet)",
                plan.grade,
                plan.running,
                ", ".join(
                    f"{p.start:%H:%M}-{p.end:%H:%M} heat_saved={p.heat_saved_min:.0f}min "
                    f"cool_saved={p.cool_saved_min:.0f}min"
                    for p in plan.periods
                )
                or "none",
            )

    def current_ventilation_plan(self) -> VentilationPlan | None:
        """The last outdoor-air ventilation plan, or None (no setting, no plan yet, or older than 3 hours)."""
        plan: VentilationPlan | None = self._ventilation_plan
        if plan is None or outdoor_air_ventilation_entity(self.host.config) is None:
            return None
        if seconds_since(plan.generated_at, now=dt_util.now()) > 3 * 3600:
            return None  # the planning steps stopped (no forecast, no classification): say nothing rather than guess
        return plan

    def recommended_ventilation_hours(self) -> list[tuple[datetime, datetime]]:
        """The (start, end) periods the plan recommends outdoor-air ventilation in (Issue #1914), sorted; empty without
        the setting, a plan or a learned bypass rate. The forecast's hook (``planned_ventilation_hours``) reads it."""
        plan = self.current_ventilation_plan()
        return plan.spans() if plan is not None and plan.ready else []

    # ---- the ventilator as an input (Issue #1914); Climate Advisor never commands it ----

    def ventilation_fractions(self, now: datetime | None = None) -> tuple[float, float]:
        """``(heat_recovery, outdoor_air)``, each 0..1, from the zone's ventilation entities as they read now.

        The one reading the chart columns, the learning, the forecast and the outdoor-air recommendation share
        (``ventilation.ventilation_fractions``: recovery = ventilator on and outdoor-air mode not on; outdoor air =
        outdoor-air entity on; both scaled by the level entity / 100 when readable; unknown or unavailable = 0).
        ``now`` is accepted so callers can pass the cycle's time; the entities' current states are read. Never raises.
        """
        del now
        hass = getattr(self.host, "hass", None)
        states = getattr(hass, "states", None)
        if states is None:
            return 0.0, 0.0
        return vent_input.ventilation_fractions(states.get, getattr(self.host, "config", None))

    def planned_ventilation_hours(self, now: datetime | None = None) -> list[tuple[datetime, datetime]]:
        """The periods the forecast expects outdoor-air (bypass) ventilation in: a sorted list of ``(start, end)``.

        The single injection point for the outdoor-air plan: the recommendation's own periods
        (``recommended_ventilation_hours()``, when the zone has one), plus the hour now while outdoor-air
        mode is on (the live state carries on for the current hour). Climate Advisor never commands the ventilator, so
        nothing else is assumed.
        """
        local_now = dt_util.as_local(now or dt_util.now())
        spans: list[tuple[datetime, datetime]] = []
        try:
            spans.extend(
                (a, b)
                for a, b in (self.recommended_ventilation_hours() or [])
                if isinstance(a, datetime) and isinstance(b, datetime) and b > a
            )
        except Exception:  # noqa: BLE001 - the forecast falls back to the live state
            _LOGGER.debug("ventilation: recommended periods read failed", exc_info=True)
        if self.ventilation_fractions(local_now)[1] > 0.0:
            start = vent_input.hour_start(local_now)
            spans.append((start, start + timedelta(hours=1)))
        return sorted(spans)

    def _usual_recovery_hours(self, now: datetime) -> frozenset[int]:
        """The heat-recovery usual daily pattern (``ventilation.usual_recovery_hours``), recomputed once an hour."""
        key = vent_input.hour_start(now)
        cached = self._usual_hours
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            hours = vent_input.usual_recovery_hours(self.host.kept_chart_rows(), now)
        except Exception:  # noqa: BLE001 - a bad row never breaks the forecast
            _LOGGER.debug("ventilation: usual pattern read failed", exc_info=True)
            hours = frozenset()
        self._usual_hours = (key, hours)
        return hours

    def ventilation_forecast(self, now: datetime | None = None) -> vent_input.VentilationForecast | None:
        """What the v3 forecast assumes about the ventilator (None when no ventilation entity is set).

        Heat recovery: the usual daily pattern of the last 14 days; the hour now follows the live state. Outdoor air:
        ``planned_ventilation_hours``. Built on the event loop (it reads states), read in the executor (immutable).
        """
        if not vent_input.ventilation_configured(getattr(self.host, "config", None)):
            return None
        local_now = dt_util.as_local(now or dt_util.now())
        try:
            recovery, outdoor_air = self.ventilation_fractions(local_now)
            return vent_input.VentilationForecast(
                recovery_hours=self._usual_recovery_hours(local_now),
                outdoor_air_hours=vent_input.span_hours(self.planned_ventilation_hours(local_now)),
                current_hour=vent_input.hour_start(local_now),
                live_recovery=recovery,
                live_outdoor_air=outdoor_air,
            )
        except Exception:  # noqa: BLE001 - the forecast falls back to the closed-house rate
            _LOGGER.debug("ventilation: forecast plan failed", exc_info=True)
            return None

    def ventilation_shares(
        self, hours: Iterable[datetime], now: datetime | None = None
    ) -> list[tuple[datetime, float, float]]:
        """Expected ventilator shares per forecast hour (Issue #1914): ``[(local hour start, recovery, outdoor air)]``.

        One entry per given hour, each share 0..1, from the same plan the v3 forecast uses
        (``ventilation_forecast``: the usual recovery pattern, ``planned_ventilation_hours`` and the live state for
        the hour now). All zeros when no ventilation entity is set. Hour starts are timezone-aware local times.
        """
        plan = self.ventilation_forecast(now)
        out: list[tuple[datetime, float, float]] = []
        for h in hours:
            start = vent_input.hour_start(dt_util.as_local(h))
            recovery, outdoor_air = plan.shares_at(start) if plan is not None else (0.0, 0.0)
            out.append((start, recovery, outdoor_air))
        return out

    # ---- what the surfaces say about it ----

    def humidity_display(self, now: datetime | None = None) -> dict[str, Any]:
        """The house's and the outside air's moisture as the decisions see it (Issue #1696), for the briefing, the AI
        context and the Status line. Pure read; never raises.

        ``{"indoor": {...}, "outdoor": {...}, "guard": {...}}``: per signal the decision dew point (internal °F, the
        smoothed fact ``engine_facts`` carries: same-device pairing, glitch / freshness checks, 15-minute median), the
        relative humidity of the same reading and its source (None when unknown); ``guard`` is the humid-air verdict
        (``blocks``, ``reason``, ``ceiling_f``; ``ceiling_f`` None = the guard is off). Display only: no decision reads
        this dict (they read ``EngineFacts``), so a display can never disagree with what was decided.
        """
        at = now or dt_util.now()
        out: dict[str, Any] = {}
        for signal in (SIGNAL_INDOOR, SIGNAL_OUTDOOR):
            try:
                dp = self.host.readings.dew_point_fact(signal, at)
            except Exception:  # noqa: BLE001 - a display never fails on a humidity read
                dp = None
            known = dp is not None and dp.known
            out[signal] = {
                "dp_f": dp.dp_f if known and dp is not None else None,
                "rh": dp.rh if known and dp is not None else None,
                "source": dp.humidity_source if known and dp is not None else None,
            }
        humid = self.humid_verdict(at)
        blocks = humid is not None and humid.blocks and humid.outdoor_dp_f is not None
        c = self.host.classification
        out["guard"] = {
            "blocks": blocks,
            # the day had a planned window period and the guard withdrew it (the classifier's answer vs the gated flag)
            "window_plan_withdrawn": bool(
                blocks and c is not None and c.forecast_windows_recommended and not c.windows_recommended
            ),
            "reason": humid.reason if humid is not None else None,
            "ceiling_f": humid.ceiling_f if humid is not None else None,
        }
        return out

    def humid_decisions_today(self, now: datetime | None = None) -> dict[str, int]:
        """Today's decisions the humid-air guard changed, counted from the event log (Issue #1696): fan / nat-vent
        starts it held (``nat_vent_humid_skip``, emitted by the #1691 fan-start guard), close-the-windows notices, and
        (Issue #1694) the AC runs humid overcool lengthened (``overcool_started``)."""
        at = now or dt_util.now()
        midnight = at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        counts = {"fan_starts_held": 0, "close_notices": 0, "overcool_runs": 0}
        for e in self.host.event_log:
            if not isinstance(e, dict) or str(e.get("time", "")) < midnight:
                continue
            kind = e.get("type")
            if kind == "nat_vent_humid_skip":
                counts["fan_starts_held"] += 1
            elif kind == "humid_windows_close_notice":
                counts["close_notices"] += 1
            elif kind == "overcool_started":  # Issue #1694: AC runs humid overcool lengthened
                counts["overcool_runs"] += 1
        return counts

    def blocks(self) -> list[str]:
        """What keeps outdoor air (windows, the whole-house fan, outdoor-air ventilation) out now (Issue #1943):
        ``humid_air`` (the Humid-Air Guard, #1691/#1692) and ``outdoor_air`` (the "Outdoor air not suitable" entity,
        #1867), in that order; [] when nothing does. The same reads every advice surface uses. Never raises."""
        out: list[str] = []
        if self.humid_blocks() is not None:
            out.append("humid_air")
        if self.blocked():
            out.append("outdoor_air")
        return out
