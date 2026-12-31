"""Zone parts: how one feature plugs into the coordinator.

The coordinator runs the zone (startup, the planning cycle, shutdown). Each feature is a part: one class in its own
module that owns that feature's rules, state and timers, and reaches the zone only through ``ZoneHost``.

Adding a feature takes a module with a ``ZonePart`` subclass, a ``PartSlot`` on the coordinator class and its name in
the coordinator's ``ZONE_PARTS``. The coordinator then restores, starts, updates, saves and stops it with the others.
How to write one and how to move an older feature out: ``docs/zone-parts-spec.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, overload

from . import prediction_engines
from .const import ENGINE_EMITTER
from .current_hold import active_thresholds_for
from .engine_inputs import decide, decide_sync
from .indoor_prediction import _solar_factor
from .outdoor_curve import _build_future_forecast_outdoor
from .shutdown_guard import _latched, _refuse_if_shut_down
from .target_band import band_entry_at
from .time_utils import aware_le

if TYPE_CHECKING:
    import asyncio

    from homeassistant.core import Event, HomeAssistant

    from . import i18n
    from .arrival_window_live import ArrivalWindowLive
    from .automation import AutomationEngine
    from .away_off_live import AwayOffLive
    from .classifier import DayClassification
    from .coordinator import ClimateAdvisorCoordinator
    from .current_hold import CurrentHold
    from .cycle_recording_live import CycleRecordingLive
    from .day_record_live import DayRecordLive
    from .early_start_live import EarlyStartLive
    from .emitter_live import EmitterLive
    from .fan_live import FanLive
    from .fan_remote_live import FanRemoteLive
    from .fireplace_live import FireplaceLive
    from .forecast_archive import ForecastArchive
    from .heat_sources_live import HeatSourcesLive
    from .history_fits_live import HistoryFitsLive
    from .humidity_facts import HumidAirVerdict
    from .indoor_temp import IndoorTempReading
    from .learning import LearningEngine
    from .observations_live import ObservationsLive
    from .recalibration_live import RecalibrationLive
    from .safety_hold import SafetyHold
    from .scheduler import TouPeak
    from .source_learning_live import SourceLearningLive
    from .sunlight_forecast_live import SunlightForecastLive
    from .swing_live import SwingLive
    from .thermostat_profile_live import ThermostatProfileLive
    from .time_of_use_live import TimeOfUseLive
    from .weather_live import WeatherLive
    from .whf_safety_live import WhfSafetyLive
    from .window_advice_live import WindowAdviceLive
    from .zone_capability import ZoneService

_LOGGER = logging.getLogger(__name__)


class ZoneHost:
    """What a part may ask of its zone. Every read is live: nothing is copied or cached here.

    Extend it only with something a part really needs, under a name that says what it is for the home. A part never
    gets the coordinator itself, and never changes a value another part or the coordinator owns.
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self._c = coordinator

    # ---- the zone ----

    @property
    def hass(self) -> HomeAssistant:
        return self._c.hass

    @property
    def config(self) -> dict[str, Any]:
        return self._c.config

    @property
    def engine(self) -> AutomationEngine:
        return self._c.automation_engine

    @property
    def running_engine(self) -> AutomationEngine | None:
        """The engine; None while the zone is not built yet."""
        return getattr(self._c, "automation_engine", None)

    @property
    def label(self) -> str | None:
        """What marks this zone's log lines (``log_capture.zone_scope``)."""
        return self._c.zone_label

    @property
    def temp_unit(self) -> str:
        return self._c._zone_unit()

    @property
    def occupancy_mode(self) -> str:
        return self._c._occupancy_mode

    def known_occupancy(self) -> str | None:
        """The occupancy mode Climate Advisor acts on now, None while it is not known."""
        return self._c._promise_occupancy()

    @property
    def classification(self) -> DayClassification | None:
        return getattr(self._c, "_current_classification", None)

    @property
    def entry_id(self) -> str:
        return self._c._entry_id

    @property
    def title(self) -> str:
        """The zone's name, for notices and Activity."""
        return self._c._indoor_zone_title()

    @property
    def log_id(self) -> str:
        """What log lines call the zone."""
        return self._c._zone_log_id()

    @property
    def thermostat_device_sensors(self) -> tuple[str, ...]:
        """The temperature sensors on the thermostat's own device, as last looked up."""
        return self._c.readings.companion.entities

    def indoor_temp(self) -> float | None:
        return self._c.readings.indoor_temp()

    def thermostat_step(self) -> Any:
        """The thermostat's temperature step (its own unit), None when it tells none."""
        return self._c.readings.thermostat_step()

    def hvac_minutes_today(self) -> float:
        """How long heating or cooling ran today, the run under way included."""
        self._c.day_record.flush_hvac_runtime()
        record = self._c.day_record.record
        return record.hvac_runtime_minutes if record else 0.0

    def friendly_name(self, entity_id: str | None) -> str:
        """What Home Assistant calls an entity, for logs and Activity; its id when it has no name."""
        return self._c._indoor_friendly_name(entity_id)

    def indoor_reading(self) -> IndoorTempReading:
        """The room temperature with the sensor it comes from and why."""
        return self._c.readings.indoor_reading()

    def main_sensor_f(self) -> float | None:
        """The main sensor's own reading, never the bedroom sensor's."""
        return self._c.readings.indoor_reading().primary_value

    @property
    def weather(self) -> WeatherLive:
        return self._c.weather

    def outdoor_at(self, when: datetime) -> float | None:
        return self._c.weather.outdoor_at(when)

    @property
    def outdoor_temp(self) -> float | None:
        """The current outdoor reading."""
        return getattr(self._c, "_last_outdoor_temp", None)

    def primary_indoor_entity(self) -> str | None:
        """The entity behind the zone's main room reading (never the bedroom sensor)."""
        return self._c.readings.primary_indoor_entity()

    def companion_temp_sensors(self) -> tuple[str, ...]:
        """The thermostat's own finer sensors that may stand in for its reading; none with that option off."""
        readings = self._c.readings
        return () if readings.companion_in_use() is None else readings.companion_temp_sensors()

    def thermostat_setpoint(self, state: Any, mode: str) -> float | None:
        """The setpoint for ``mode`` in a thermostat state, in F."""
        return self._c.readings.setpoint_in_state(state, mode)

    def any_sensor_open(self) -> bool:
        """Whether a monitored door or window is open now."""
        return self._c.openings.any_open()

    def any_sensor_settled_open(self) -> bool:
        """Whether a monitored door or window reads open now and has been open longer than its delay."""
        return self._c.openings.any_open_and_settled()

    def thermostat_mode(self) -> str | None:
        """The mode the thermostat reports now."""
        return self._c._thermostat_hvac_mode()

    @property
    def away_delay_running(self) -> bool:
        """Everybody just left and the away temperatures are not in force yet."""
        return self._c.occupancy.away_timer is not None

    @property
    def away_delay_ends(self) -> datetime | None:
        """When the delay after leaving is over; None while it does not run."""
        return self._c.occupancy.away_ends

    def controlled_thermostat(self) -> str:
        """The thermostat Climate Advisor drives now."""
        return self._c._control_climate_entity()

    def current_hold(self, now: datetime | None = None) -> CurrentHold | None:
        """What the house is held to now. For display only."""
        return self._c.target_band.current_hold(now)

    def thresholds(self) -> dict[str, Any]:
        """The Heat and Cool Threshold in force."""
        return active_thresholds_for(self._c)

    # ---- the outdoor air ----

    def humid_blocks(self, now: datetime | None = None) -> HumidAirVerdict | None:
        """The verdict while humid outdoor air is kept out, None when it is not."""
        return self._c.outdoor_air.humid_blocks(now)

    def outdoor_air_blocked(self) -> bool:
        """The zone's "Outdoor air not suitable" entity reads on."""
        return self._c.outdoor_air.blocked()

    def outdoor_curve(self, classification: DayClassification | None) -> list[dict[str, Any]]:
        """The coming hours' outdoor temperatures; the day's high and low stand in without an hourly forecast."""
        return _build_future_forecast_outdoor(self.weather.hourly, classification)

    def forecast_temps(self, start: datetime, end: datetime) -> list[float]:
        """The hourly forecast's outdoor temperatures from ``start`` to ``end``, both included."""
        return [t for d, t in self.weather.points() if aware_le(start, d) and aware_le(d, end)]

    def check_planned_window_end(self) -> None:
        """The planned window time may have ended: a window left open then pauses the thermostat."""
        self._c.openings.check_planned_window_end()

    def zone_service(self) -> ZoneService:
        """Which of heating and cooling the zone can run and defends now."""
        return self._c.equipment.service()

    def day_zone_service(self) -> ZoneService:
        """Which of heating and cooling the zone serves today."""
        return self._c.equipment.day_service()

    # ---- the zone's thermostats (docs/zone-parts-spec.md) ----

    @property
    def sources(self) -> HeatSourcesLive:
        return self._c.sources

    @property
    def source_learning(self) -> SourceLearningLive:
        return self._c.source_learning

    @property
    def away_off(self) -> AwayOffLive:
        return self._c.away_off

    async def thermostat_changed(self, event: Event, *, recheck: bool = False) -> None:
        """The thermostat in use reported a change. ``recheck``: only judge again whether it was a person's."""
        await self._c._async_thermostat_changed(event, recheck=recheck)

    def linked_thermostat_changed(self, event: Event) -> None:
        """A thermostat reported a change: the linked zones decide anew when it matters to them."""
        self._c._linked_thermostat_changed(event)

    async def other_thermostat_ran(self, entity: str, old_state: Any, new_state: Any) -> None:
        """The thermostat not in use reported a change: running times, its open session and the room reading."""
        await self._c._async_other_thermostat_ran(entity, old_state, new_state)

    # ---- the plan ----

    @property
    def pending_schedule_times(self) -> Mapping[str, str]:
        """Wake-up and bedtime changes that wait for their next event."""
        return self._c._pending_schedule_times

    @property
    def pre_cool_at(self) -> datetime | None:
        """When tonight's overnight pre-cool starts."""
        return self._c.pre_cool.starts_at

    @property
    def early(self) -> EarlyStartLive | None:
        return self._c.early

    @property
    def arrival(self) -> ArrivalWindowLive:
        return self._c.arrival

    @property
    def window_advice(self) -> WindowAdviceLive:
        return self._c.window_advice

    @property
    def fireplace(self) -> FireplaceLive:
        return self._c.fireplace

    @property
    def day_record(self) -> DayRecordLive:
        return self._c.day_record

    @property
    def thermostat(self) -> ThermostatProfileLive:
        return self._c.thermostat

    @property
    def swing(self) -> SwingLive:
        return self._c.swing

    @property
    def observations(self) -> ObservationsLive:
        return self._c.observations

    @property
    def cycles(self) -> CycleRecordingLive:
        return self._c.cycles

    @property
    def emitter(self) -> EmitterLive:
        return self._c.emitter

    @property
    def recalibration(self) -> RecalibrationLive:
        return self._c.recalibration

    @property
    def sun(self) -> SunlightForecastLive:
        return self._c.sun

    def forecast_model(self) -> Mapping[str, Any] | None:
        """The learned house model the indoor forecast uses now; None before the first usable fit."""
        emitter = self._c.predictions.primary_engine_id() == ENGINE_EMITTER
        return self._c.emitter.model if emitter else self._c.v4.model

    @property
    def fan(self) -> FanLive:
        return self._c.fan

    @property
    def fan_remote(self) -> FanRemoteLive:
        return self._c.fan_remote

    @property
    def whf_safety(self) -> WhfSafetyLive:
        return self._c.whf_safety

    def hold_at(self) -> Callable[[datetime, str], SafetyHold | None]:
        return self._c.target_band.hold_at()

    def safety_hold_now(self, now: datetime) -> SafetyHold | None:
        """The hold at the safe temperatures in force now ("When away: Off", or a linked zone's turn)."""
        return self._c.target_band.safety_hold_now(now)

    def predicted_indoor(self) -> list[dict[str, Any]] | None:
        """The predicted indoor curve every decision of this cycle reads."""
        return self._c.predictions.control_predicted_indoor()

    def learned_model(self) -> dict[str, Any] | None:
        """The learned rates that lead times may use now."""
        return self._c.predictions.control_thermal_model(self._c.predictions.thermal_model)

    def house_stepper(self) -> Any:
        return self._c.predictions.control_house_stepper()

    # ---- learning ----

    @property
    def learning(self) -> LearningEngine:
        return self._c.learning

    def learning_exclusion(self, now: datetime | None = None) -> frozenset[str]:
        """Why nothing may be learned from the readings now (empty: it may)."""
        return self._c.learning_pause.exclusion(now)

    def thermostat_recalibrating(self) -> bool:
        """The thermostat reads falsely high for a while after a heating shutdown."""
        return self._c.recalibration.active

    def count_thermal_session(self) -> None:
        """One more run of today taught Climate Advisor something."""
        record = self._c.day_record.record
        if record is not None:
            record.thermal_session_count += 1

    def rejections(self, obs_type: str) -> list[Any]:
        """The recorded reasons why observations of ``obs_type`` taught nothing, oldest first."""
        return self._c.observations.rejections(obs_type)

    def append_rejection(self, obs_type: str, event: dict[str, Any]) -> None:
        self._c.observations.add_rejection(obs_type, event)

    def primary_house(self) -> Mapping[str, Any] | None:
        """The main source's learned house, as the decisions step it."""
        return prediction_engines.control_state(self._c, self._c.config)

    def primary_rates(self) -> dict[str, Any] | None:
        """The main source's learned rates alone, before another source is planned from."""
        rates: dict[str, Any] | None = prediction_engines.control_model(
            self._c, self._c.config, dict(self._c.predictions.thermal_model or {})
        )
        return rates

    def main_emitter_model(self) -> Any:
        """The main source's radiator / underfloor model (None: forced air, or not learned yet)."""
        emitter = self._c.emitter
        return emitter.model if emitter.active() else None

    def replan_pre_cool(self) -> list[str]:
        """Plan a coming overnight pre-cool again; what was already decided, in words for the log."""
        return self._c.pre_cool.replan()

    def learning_indoor_f(self) -> float | None:
        """The main sensor's reading to learn from; None while nothing may be learned from it."""
        return self._c.learning_pause.indoor_f()

    def learning_outdoor_f(self) -> float | None:
        """The outdoor temperature to learn from: with the weather service down the sensor or the kept forecast, never
        a placeholder (Issue #1337)."""
        weather_attrs, weather_down = self._c.readings.weather_attrs_and_down()
        return self._c.readings.outdoor_temp(weather_attrs, weather_down=weather_down)

    def fan_running(self) -> bool:
        """Whether the fan really runs, not whether a session holds it."""
        return self._c.fan.physically_running()

    def ventilation_fractions(self, now: datetime | None = None) -> tuple[float, float]:
        """How much the mechanical ventilator runs now: with heat recovery, and bringing outdoor air in (0 to 1)."""
        return self._c.outdoor_air.ventilation_fractions(now)

    def sun_strength(self, local_hour: int) -> float:
        """How strongly the sun warms the house at this hour (0 to 1), with the delay learned for it."""
        return _solar_factor(local_hour, self._c.predictions.solar_phase_offset)

    # ---- learning from the history ----

    @property
    def history_fits(self) -> HistoryFitsLive:
        return self._c.history_fits

    def learning_fits_blocked(self) -> bool:
        """Thermal learning is paused or off: no model is fitted again."""
        return self._c.learning_pause.fits_blocked()

    def chart_rows(self) -> list[dict[str, Any]]:
        return self._c.chart.history.raw_entries()

    @property
    def forecast_archive(self) -> ForecastArchive:
        archive = self._c.weather.archive
        assert archive is not None  # narrowing: a fit only runs in a zone with files
        return archive

    def fit_node_inputs(self) -> dict[str, Any]:
        """Which sensors a fit reads and how the history's rows map onto them."""
        return self._c.v4.node_inputs()

    def fit_lock(self) -> asyncio.Lock:
        """One fit at a time in the whole Home Assistant."""
        return self._c.v4.fit_lock()

    @property
    def executor_job(self) -> Callable[..., Any]:
        """``await executor_job(fn, *args)``: file work off the event loop."""
        return self._c._executor_job

    @property
    def process_job(self) -> Callable[[str, Callable[[], dict[str, Any]], float], Coroutine[Any, Any, Any]]:
        """``await process_job(job, payload_fn, timeout_s)``: long number crunching in a worker process."""
        return self._c._process_job

    # ---- high-cost periods ----

    @property
    def tou(self) -> TimeOfUseLive:
        return self._c.tou

    def peak_at(self, at: datetime | None = None) -> TouPeak:
        return self._c.tou.peak_at(at)

    def peak_windows(self, now: datetime, horizon: timedelta) -> tuple[TouPeak, ...]:
        return self._c.tou.peak_windows(now, horizon)

    def peak_holds(self, mode: str) -> bool:
        """Whether a period set to Lower or Off holds the ``mode`` edge now."""
        return self._c.tou.peak_holds(mode)

    def bank_allowed(self, mode: str | None) -> bool:
        """Whether the zone may pre-heat or pre-cool on this side now (no lockout, season or missing equipment)."""
        return self._c.tou.bank_allowed(mode)

    def resolve_schedules(self) -> None:
        self._c.tou.resolve()

    # ---- doing something ----

    @property
    def shut_down(self) -> bool:
        """The zone was unloaded."""
        return getattr(self._c, "_shut_down", False) is True

    @property
    def latched(self) -> bool:
        """The zone was unloaded, or Home Assistant is stopping: nothing new may begin."""
        return _latched(self._c)

    def notify(self, title: i18n.Msg, message: i18n.Msg, kind: str, *, email: bool = True) -> None:
        """Tell the user, through the notification settings for ``kind``. ``email=False``: never by email."""
        if email:
            self._c._notify_in_background(title, message, kind)
        else:
            self._c._notify_in_background(title, message, kind, email=False)

    def starting_up(self, what: str) -> bool:
        """True (and logged) while the zone settles after a restart: the first write then reads the band itself."""
        return self._c._suppress_during_startup_coalescing(what)

    @property
    def settling(self) -> bool:
        """The zone settles after a restart (``starting_up`` without the log line)."""
        return bool(getattr(self._c, "_startup_coalesce_active", False))

    def refuse_if_shut_down(self, action: str) -> bool:
        """True (and logged) when the zone is shut down or Home Assistant stops. Ask it before every service call."""
        from .coordinator import _coordinator_label

        return _refuse_if_shut_down(self._c, action, label=_coordinator_label)

    async def decide(self, method: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        """Call an engine decision method with the zone's facts passed in (``engine_inputs.decide``)."""
        return await decide(self._c, method, *args, **kwargs)

    def decide_sync(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return decide_sync(self._c, method, *args, **kwargs)

    async def apply_band(self) -> None:
        """Tell the thermostat the temperatures in force now, as the next planning cycle would."""
        await self._c._reapply_classification_after_tou_change()

    async def apply_occupancy(self, mode: str) -> None:
        """The engine does what this occupancy asks for."""
        await self._c.occupancy.run_handler(mode)

    def refresh_cards(self) -> None:
        """Status and the next steps follow now. Nothing is written to the thermostat."""
        self._c.status.refresh_plan_cards()

    def update_entities(self) -> None:
        """The zone's entities show their values again; nothing is planned."""
        self._c.async_update_listeners()

    def add_chart_row(self, event: str | None = None) -> None:
        """The band changes now: the chart's history gets a row at this minute."""
        self._c.chart.add_occupancy_row(event)

    def refresh_after_occupancy(self) -> None:
        """Status follows a change of who is home."""
        self._c.status.refresh_after_occupancy()

    def chart_entry_at(self, band: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
        """The hour of a chart band that is in force at ``now``."""
        return band_entry_at(band, now)

    def close_learning_windows(self, why: str) -> None:
        """Nothing learned before now is completed with what happens from now on."""
        self._c.learning_pause.close_windows(why)

    def drop_coast_windows(self) -> list[str]:
        """Forget the overshoot being measured after a run; the modes that had one, for the log."""
        return self._c.swing.drop_coasts()

    def spawn(self, coro: Coroutine[Any, Any, Any], *, background: bool = False) -> asyncio.Task[Any]:
        """Run ``coro`` as a task of the zone. ``background``: cancelled on unload instead of awaited."""
        return self._c._spawn(coro, background=True) if background else self._c._spawn(coro)

    def scoped(self, callback: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap every async timer or listener callback in this: it refuses to run once the zone is shut down."""
        return self._c._zone_scoped(callback)

    def scoped_sync(self, callback: Callable[..., Any]) -> Callable[..., Any]:
        """``scoped`` for a callback that is not async."""
        return self._c._zone_scoped_sync(callback)

    def call_later(self, delay_s: float, callback: Callable[..., Any]) -> Callable[[], None]:
        """Run ``callback`` (wrapped in ``scoped``) after a delay; a zone that is shutting down arms nothing."""
        from .coordinator import _call_later

        return _call_later(self._c, delay_s, callback)

    def call_at(self, when: datetime, callback: Callable[..., Any]) -> Callable[[], None]:
        """The same at a point in time."""
        from .coordinator import _track_point_in_time

        return _track_point_in_time(self._c, callback, when)

    def emit_event(self, event: str, payload: dict[str, Any]) -> None:
        self._c._emit_event(event, payload)

    def save_state(self) -> Coroutine[Any, Any, None]:
        return self._c._async_save_state()

    def request_refresh(self) -> Coroutine[Any, Any, None]:
        """Plan the zone again soon (await it, or give it to a task)."""
        return self._c.async_request_refresh()


class ZonePart:
    """One feature of one zone. Implement only the steps the feature needs; the coordinator calls them all.

    ``update`` and ``stop`` must leave the zone working when the feature cannot: they are also guarded by the caller.
    """

    state_key: ClassVar[str | None] = None  # the feature's key in the zone's saved state (permanent once released)

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self.host = ZoneHost(coordinator)

    def restore(self, raw: Any) -> None:
        """Take over what ``to_state`` saved (None when there is nothing). Runs before ``async_start``."""

    def to_state(self) -> Any:
        """What must survive a restart, as JSON; nothing is saved when it is empty."""
        return None

    def load(self, state: Mapping[str, Any]) -> None:
        """Read this part's saved state. Override it with ``save`` only for a feature that already has several keys."""
        if self.state_key is not None:
            self.restore(state.get(self.state_key))

    def save(self) -> dict[str, Any]:
        if self.state_key is None:
            return {}
        saved = self.to_state()
        return {self.state_key: saved} if saved else {}

    async def async_start(self) -> None:
        """Subscribe to entities and arm timers, once per load."""

    def apply_setting(self, data: Mapping[str, Any]) -> None:
        """Settings were saved without a reload: take over this feature's own."""

    def update(self) -> None:
        """Plan again, once per planning cycle, before the zone's temperatures are worked out."""

    def stop(self) -> None:
        """The zone is unloaded: cancel every timer and listener."""


class PartSlot[O, P]:
    """A part's place on the class that runs it: the coordinator, or the engine (``engine_part.py``). It is built on
    first use, so one that a test builds without ``__init__`` has its parts too."""

    def __init__(self, cls: Callable[[O], P]) -> None:
        self._cls = cls
        self._name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    @overload
    def __get__(self, obj: None, owner: type) -> PartSlot[O, P]: ...
    @overload
    def __get__(self, obj: O, owner: type) -> P: ...
    def __get__(self, obj: O | None, owner: type) -> PartSlot[O, P] | P:
        if obj is None:
            return self
        part = obj.__dict__[self._name] = self._cls(obj)
        return part


def zone_parts(coordinator: ClimateAdvisorCoordinator) -> Iterator[ZonePart]:
    """The zone's parts, in the order of ``ZONE_PARTS`` (none for a stand-in that a test builds)."""
    for name in getattr(type(coordinator), "ZONE_PARTS", ()):
        part = getattr(coordinator, name, None)
        if isinstance(part, ZonePart):
            yield part


def load_parts(coordinator: ClimateAdvisorCoordinator, state: Mapping[str, Any]) -> None:
    """Each part takes over its own saved state; one that cannot be read is dropped and the zone loads the rest."""
    for part in zone_parts(coordinator):
        try:
            part.load(state)
        except Exception:  # noqa: BLE001 - a damaged file never stops a zone from loading
            _LOGGER.warning("Saved state: %s cannot be read and is dropped", type(part).__name__, exc_info=True)


def save_parts(coordinator: ClimateAdvisorCoordinator) -> dict[str, Any]:
    return {key: value for part in zone_parts(coordinator) for key, value in part.save().items()}


async def async_start_parts(coordinator: ClimateAdvisorCoordinator) -> None:
    for part in zone_parts(coordinator):
        await part.async_start()


def update_parts(coordinator: ClimateAdvisorCoordinator) -> None:
    for part in zone_parts(coordinator):
        try:
            part.update()
        except Exception:
            _LOGGER.exception("%s could not be updated; the zone goes on without it", type(part).__name__)


def stop_parts(coordinator: ClimateAdvisorCoordinator) -> None:
    """Every part is stopped, whatever happens to the others: a timer left behind keeps a replaced zone alive."""
    for part in zone_parts(coordinator):
        try:
            part.stop()
        except Exception:
            _LOGGER.exception("%s could not be stopped", type(part).__name__)
