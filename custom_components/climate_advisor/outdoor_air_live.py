"""Whether outdoor air may come in, in the running zone: the Humid-Air Guard, the "Outdoor air not suitable" entity and
the ventilator's outdoor-air mode (Issues #1690, #1691, #1692, #1867, #1914).

Occupant view: no fan start and no "open the windows" while the air outside would make the house humid, or while your
own entity says that the outdoor air is not suitable; and when outdoor-air ventilation is worth turning on.

The pure halves: ``humidity_facts`` (the dew point, the guard's rule and its latches) and ``operation_timeline``
(the ventilation plan). ``readings`` reads the dew points. The engine owns both refusals of a fan start; every advice
surface reads the same answer from here. Nothing is saved: a restart reads and plans again.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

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
        return getattr(self._c, "_hvac_session_mode", None) == "cool"

    def count_cooling_minutes(self) -> None:
        """Add the cooling minutes since the last count to the day's record now."""
        self._c._flush_runtime_for_mode("cool")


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
            engine = getattr(self.host, "engine", None)
            note = getattr(engine, "note_humid_spell_over", None)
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
            if not callable(getattr(ae, "humid_air_verdict", None)):
                return None
            # The one rule: Issue #1691's engine read, with this coordinator's facts passed in (the engine method is
            # ``humid_air_verdict_from_facts`` + ``humid_air_ceiling_from_config``; no second copy here). A test
            # stand-in engine that answers something else reads as "not blocking".
            verdict = self.host.decide_sync(ae.humid_air_verdict, at, facts_at=at)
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
        (``AutomationEngine.outdoor_air_blocked``), so the fan starts and every advice surface agree. Never raises:
        no engine, no setting, or an unreadable entity = not blocking."""
        getter = getattr(getattr(self.host, "engine", None), "outdoor_air_blocked", None)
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
                    ae.note_outdoor_air_clear()
            elif ae is not None and self.host.settling:
                _LOGGER.debug("Outdoor air not suitable: the stop waits for the end of startup coalescing")
            elif ae is not None:
                stopped = bool(await self.host.decide(ae.stop_fan_for_outdoor_air))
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
