"""The Standard model (v4) in the running zone (Issue #1230): what each room will do in the coming days.

Occupant view: Climate Advisor learns how the home warms up and cools down and predicts every indoor sensor from it. By
default this forecast drives pre-heat and pre-cool, the ceiling guard and the nat-vent plan; as the comparison engine it
is only drawn and scored. It is fitted again every night, off the event loop, and a failed fit keeps the model in use.

The pure halves: ``v4_shadow`` (fit, forecast, inputs), ``predictor_v4`` (the house model), ``night_replay`` (recorded
nights behind the night advice), ``v4_archive`` (the files), ``prediction_accuracy`` (the chart block and the scores).
Nothing here writes to the thermostat. The decisions read the forecast through the coordinator's control feed
(``predictions.refresh_control_prediction``), which picks the primary engine; the night advice stays with the timeline.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path
from time import monotonic as _monotonic
from time import perf_counter as _perf_counter
from typing import TYPE_CHECKING, Any, Final

from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from . import heater_power, i18n, log_capture, v4_shadow
from . import ventilation as vent_input  # Issue #1914
from . import zone_capability as zc
from .automation import band_resolver_for
from .const import (
    V4_ARCHIVE_SAVE_MIN_INTERVAL_S,
    V4_CONTROL_HORIZON_HOURS,
    V4_FIT_HOUR,
    V4_FIT_MINUTE,
    V4_FIT_RETRY_MIN_INTERVAL_S,
    V4_FIT_STAGGER_S,
    V4_FIT_TRAIN_DAYS,
    V4_MASS_MAX_GAP_S,
    V4_PREDICT_HORIZON_HOURS,
    WORKER_TIMEOUT_V4_DISPLAY_FIT_S,
    WORKER_TIMEOUT_V4_FIT_S,
    WORKER_TIMEOUT_V4_NIGHT_REPLAY_S,
)
from .indoor_prediction import _compute_day_hvac_modes
from .indoor_temp import main_sensor_remote
from .prediction_accuracy import build_chart_v4, load_backtest
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, _parse_time, schedule_time, sleep_plan, sleep_window_times
from .temperature import UNIT_SYMBOL, display_delta, display_temp, format_temp_delta
from .time_utils import aware_tz, restored_attempt_age
from .v4_archive import V4Archive, V4ModelStore
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .chart_log import ChartStateLog
    from .classifier import DayClassification
    from .coordinator import ClimateAdvisorCoordinator
    from .linked_zones import NeighbourForecast
    from .timeline_live import TimelineLive
    from .v4_archive import V3Archive
    from .ventilation import VentilationForecast

_LOGGER = logging.getLogger(__name__)

_FIT_LOCK_KEY = "climate_advisor_v4_fit_lock"  # hass.data key of the domain-wide v4 fit lock (Issue #1230 R1b, M5)
# Issue #1422: the off-cycle fit that only folds newly qualified display-only sensor nodes into the stored model.
DISPLAY_FIT_REASON = "display_nodes"

_SENSOR_ROLE_KEYS: Final[dict[str, str]] = {
    "finer_sensor": "status.sensor_role.finer_sensor",
    "thermostat": "status.sensor_role.thermostat",
    "bedroom_sensor": "status.sensor_role.bedroom_sensor",
    "room_sensor": "status.sensor_role.room_sensor",
}


class ForecastHost(ZoneHost):
    """What both forecast models (this one and the radiator / underfloor model), the chart and the day's plan ask of
    their zone.

    Not on ``ZoneHost``, so that no other part reaches a prediction engine by accident.
    """

    def engine_running(self, engine_id: str) -> bool:
        """Whether this prediction engine is the primary or the comparison one."""
        return self._c.predictions.engine_running(engine_id)

    def primary_engine_id(self) -> str:
        return self._c.predictions.primary_engine_id()

    @property
    def chart_log(self) -> ChartStateLog:
        return self._c.chart.history

    def at_current_power(self, model: Any) -> Any:
        """A stored model (dict) at the power this zone's electric heater runs at now (Issue #2149). The one place a
        learned heating gain is scaled: every forecast, rate and lead time reads a model that came through here. The
        very same object for a model that was not learned in watts, so in every zone without a power sensor."""
        ref = heater_power.reference_w(model)
        if ref is None:
            return model
        return heater_power.rebased(model, self._c.chart.heater_watts(ref), v4_shadow.heat_gain_bounds())

    def chart_ca_swaps(
        self, raw_log: Sequence[dict[str, Any]], start: float, end: float, *, now: datetime, historical: bool
    ) -> Any:
        """When the chart's main line changed its sensor."""
        return self._c.chart.ca_swaps(raw_log, start, end, now=now, historical=historical)

    def observe_only_thermostat(self) -> tuple[str, float | None] | None:
        """The thermostat's own ``(mode, setpoint_f)`` while automation is off, None while the plan applies."""
        return self._c._observe_only_thermostat()

    def setpoint_of(self, entity: str | None) -> float | None:
        return self._c.readings.setpoint_of(entity)

    def target_band_now(self) -> tuple[float | None, float | None]:
        return self._c._target_band_lower_upper_now()

    @property
    def target_band(self) -> list[dict[str, Any]] | None:
        """The hourly target band of this cycle, None before the first one."""
        return self._c._target_band_schedule

    @property
    def band_schedule(self) -> list[dict[str, Any]]:
        return getattr(self._c, "_target_band_schedule", None) or []

    def tomorrow_window_plan(self) -> tuple[bool, Any, Any] | None:
        """Tomorrow's planned window period ``(recommended, open, close)``."""
        return self._c.predictions.tomorrow_window_plan()

    def tomorrow_plan(self) -> dict[str, Any] | None:
        """Tomorrow's day type, mode and window period."""
        return self._c._tomorrow_classification_plan()

    def ventilation_forecast(self, now: datetime | None = None) -> VentilationForecast | None:
        """What the ventilator is expected to do, None without one."""
        return self._c.outdoor_air.ventilation_forecast(now)

    def neighbour_forecast(self, now: datetime) -> NeighbourForecast | None:
        """What the linked zone will be, None for a zone without a link."""
        return self._c._neighbour_forecast(now)

    def prediction_engines_payload(self) -> dict[str, Any]:
        return self._c.predictions.prediction_engines_payload()

    def chart_indoor_sensors(self) -> dict[str, float | None]:
        """Every indoor sensor's reading, as a chart row carries it."""
        return self._c.chart.indoor_sensors()

    # ---- the days ahead ----

    @property
    def timeline(self) -> TimelineLive:
        return self._c.timeline

    def time_of(self, text: str) -> time:
        """A time of day in the settings or in a plan ("06:30")."""
        return _parse_time(text)

    def day_modes(self, now: datetime, c: DayClassification | None) -> dict[date, str]:
        """Heat, cool or off for each day of the hourly forecast; today's from ``c``."""
        return _compute_day_hvac_modes(self._c.weather.hourly, now, c)

    def later_day_plans(self, now: datetime) -> list[dict[str, Any] | None]:
        """The plan of each day after tomorrow."""
        return self._c.timeline.later_days(now)


class V4Host(ForecastHost):
    """What only this part asks of its zone: the readings, the plan and the weather a forecast starts from."""

    # ---- the zone ----

    @property
    def automation_enabled(self) -> bool:
        return getattr(self._c, "_automation_enabled", True) is not False

    def zone_service(self) -> zc.ZoneService:
        """Whether the zone heats and cools now, and why not."""
        from .coordinator import _zone_service_of

        return _zone_service_of(self._c)

    @property
    def companion_in_use(self) -> str | None:
        """The thermostat's own finer sensor that stands in for its reading now."""
        return self._c.sensor_health.companion_in_use

    # ---- the readings, as a chart row carries them ----

    def hvac_action(self) -> str | None:
        return self._c.chart.hvac_action()

    def fan_running(self) -> bool:
        return bool(self._c.fan.physically_running())

    def chart_setpoint(self) -> float | None:
        return self._c.chart.setpoint()

    # ---- the plan ----

    def sleep_and_wake(self) -> tuple[time, time]:
        """The bedtime and the wake-up in the settings."""
        return (
            self.time_of(schedule_time(self.config, CONF_SLEEP_TIME, "22:30")),
            self.time_of(schedule_time(self.config, CONF_WAKE_TIME, "06:30")),
        )

    def ventilation_shares(self, hours: list[datetime], now: datetime) -> Any:
        """How much of each hour the ventilator is expected to run."""
        return self._c.outdoor_air.ventilation_shares(hours, now)

    # ---- what is shown ----

    @property
    def v3_archive(self) -> V3Archive | None:
        """What the first model (v3) said 1/4/12/24 h ahead, for the scorecard."""
        return self._c.predictions.v3_archive

    def shadow_engine_id(self) -> str:
        return self._c.predictions.shadow_engine_id()


class V4Live(ZonePart):
    """One zone's Standard model: its files, its nightly fit and its forecasts. Event loop only."""

    host: V4Host

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = V4Host(coordinator)
        # None until ``open_files``: a zone built without its files (tests, tools) has no model
        self.archive: V4Archive | None = None
        self.store: V4ModelStore | None = None
        self._unsub_nightly: Callable[[], None] | None = None
        self.fit_running = False
        self._fit_task: asyncio.Task[Any] | None = None
        self._last_fit_attempt: float | None = None
        self._last_display_check: float | None = None  # Issue #1422: newly qualified display nodes, every 6 h
        self._last_fit: dict[str, Any] = {}
        self._night_replay_failed_logged = False
        self._night_replay_running = False
        self._night_replay_handle: asyncio.Task[Any] | None = None  # Issue #1722: unload cancels it
        self._last_cycle: dict[str, Any] = {}
        self._cycle_failed_logged = False
        self._last_archive_save: float | None = None
        self.last_future: dict[str, Any] | None = None  # newest display prediction (to a week, #1483) for the chart
        # Issue #1230 R6b: the prediction computed THIS cycle before the decisions
        self.control_future: dict[str, Any] | None = None

    # ---- life cycle ----

    def open_files(self, config_dir: Path, entry_id: str) -> None:
        """This zone's files. Nothing is read yet (``async_load``)."""
        # Issue #1230 R1: the archive keeps what v4 said 1/4/12/24 h ahead (first write wins). load() is blocking.
        self.archive = V4Archive(config_dir, entry_id=entry_id)
        self.store = V4ModelStore(config_dir, entry_id=entry_id)

    async def async_load(self) -> None:
        """Read the files; called while the zone's state is restored. The loads never raise."""
        if self.archive is not None:
            await self.host.executor_job(self.archive.load)
        if self.store is not None:
            await self.host.executor_job(self.store.load)
            self._last_fit = dict(self.store.last_fit or {})
            self._restore_attempt_throttle()  # Issue #1722: a restart does not refit at once

    async def async_start(self) -> None:
        """Arm the nightly fit."""
        # Issue #1230 R1 / M5: 03:15 plus a stable per-zone offset (up to 30 min); fits are also serialised
        # domain-wide (``_run_fit``).
        offset = v4_shadow.fit_offset_s(self.host.entry_id, V4_FIT_STAGGER_S)
        self._unsub_nightly = async_track_time_change(
            self.host.hass,
            self.host.scoped(self._nightly_fit),
            hour=V4_FIT_HOUR,
            minute=V4_FIT_MINUTE + offset // 60,
            second=offset % 60,
        )

    def stop(self) -> None:
        """Unload: no nightly fit any more, and a running fit's result is dropped (Issue #1230 R1)."""
        if self._unsub_nightly is not None:
            self._unsub_nightly()
            self._unsub_nightly = None
        self.cancel_fit()

    @property
    def _files(self) -> V4ModelStore:
        """The model store, for the callers that only run in a zone with files."""
        assert self.store is not None  # narrowing
        return self.store

    @property
    def model(self) -> dict[str, Any] | None:
        """The fitted model at the heater's power now (``ForecastHost.at_current_power``); None before the first fit."""
        model = getattr(self.store, "v4_model", None)
        return self.host.at_current_power(model) if isinstance(model, dict) else None

    @property
    def night_record(self) -> dict[str, Any] | None:
        """What the recorded nights showed (the evidence behind the night advice), None before the first replay."""
        record = getattr(self.store, "night_validation", None)
        return record if isinstance(record, dict) else None

    @property
    def mass_f(self) -> float | None:
        """The temperature of the house itself (walls, floors, furniture) that the last forecast ended this cycle on."""
        return self._files.v4_mass_f

    @property
    def busy(self) -> bool:
        """The fit or the night replay runs: the radiator / underfloor fit waits for its end."""
        return bool(self.fit_running or self._night_replay_running)

    # ---- the nightly fit ----

    async def _nightly_fit(self, _now: Any = None) -> None:
        """03:15 local timer: refit this zone's v4 model (skipped when a fit is already running).

        Issue #1775: a radiators / underfloor zone also refits its emitter model from this timer, but only AFTER this
        zone's v4 fit and night replay finish (``EmitterLive.run_pending_fit``), so it never delays v4; an emitter
        failure is caught here and never reaches the v4 fit."""
        self.start_fit("nightly")
        try:
            self.host.emitter.start_fit("nightly")
        except Exception:  # noqa: BLE001 - the shadow model must never affect v4 or the timer
            _LOGGER.warning("emitter fit (nightly): could not start; v4 is unaffected", exc_info=True)
        try:
            self.host.source_learning.start_fit("nightly")  # Issue #1546 (part 2): the second source's own model
        except Exception:  # noqa: BLE001 - the second source's fit must never affect the main source's
            _LOGGER.warning("second source fit (nightly): could not start", exc_info=True)

    def start_fit(self, reason: str) -> bool:
        """Start one background fit unless one is running or the v4 engine is unavailable. True when started.

        The check-and-set of ``fit_running`` happens on the event loop, so two fits can never overlap.
        """
        if self.host.latched:
            return False  # Issue #1722: no worker is started once Home Assistant is stopping (``_persist_on_ha_stop``)
        if self.host.learning_fits_blocked():
            # Issue #1545: thermal learning is paused or off: no refit of any kind (nightly, first, retry, display); the
            # stored model keeps predicting and the attempt is not stamped, so the first fit after the pause is prompt
            _LOGGER.debug(
                "v4 fit (%s): skipped, thermal learning is excluded (%s)",
                reason,
                sorted(self.host.learning_exclusion()),
            )
            return False
        if not self.host.engine_running("v4"):
            _LOGGER.debug("v4 fit (%s): skipped, v4 is neither the primary nor the comparison engine", reason)
            return False
        if self.fit_running:
            _LOGGER.debug("v4 fit (%s): skipped, a fit is already running", reason)
            return False
        if not v4_shadow.predictor_available():
            _LOGGER.debug("v4 fit (%s): skipped, the v4 engine is not available", reason)
            return False
        self.fit_running = True
        self._last_fit_attempt = _monotonic()
        self._stamp_attempt()
        # background=True: HA cancels it on unload instead of waiting up to a minute for the fit.
        coro = self._run_fit(reason)
        try:
            self._fit_task = self.host.spawn(coro, background=True)
        except Exception:
            # Could not schedule (e.g. the entry is going away): never leave "running" stuck true, which would block
            # every later fit, and close the coroutine instead of leaking it unawaited. The caller logs the error.
            coro.close()
            self.fit_running = False
            raise
        return True

    def fit_lock(self) -> asyncio.Lock:
        """The lock every zone's v4 fit takes (one per Home Assistant instance, in ``hass.data``)."""
        lock: asyncio.Lock = self.host.hass.data.setdefault(_FIT_LOCK_KEY, asyncio.Lock())
        return lock

    def cancel_fit(self) -> None:
        """Cancel the running fit and night-replay tasks (unload). Cancelling kills the worker process (Issue #1722)."""
        task = self._fit_task
        if task is not None and not task.done():
            task.cancel()
        self._fit_task = None
        self.fit_running = False
        # Issue #1722: the standalone night replay is a worker process now; cancelling its task kills the worker
        replay = self._night_replay_handle
        if replay is not None and not replay.done():
            replay.cancel()
        self._night_replay_handle = None
        self._night_replay_running = False
        self.host.emitter.cancel_fit()  # Issue #1775: the emitter fit worker is killed too

    def node_inputs(self) -> dict[str, Any]:
        """What ``v4_shadow.build_samples`` needs, captured on the event loop: the fit's node choice and row mapping.

        Shared by the nightly fit and the nightly night-strategy replay so both read the chart log the same way."""
        primary = self.host.primary_indoor_entity() or self.host.config.get("climate_entity", "")
        sensors = list(self.host.chart_indoor_sensors())
        # Rows older than the entity primary carry only ``indoor`` / the climate attribute: map them onto the primary
        # node (M1). While a sleep sensor is configured, ``indoor`` inside the sleep window was the bedroom, so those
        # rows are skipped for the primary node.
        aliases = tuple(c for c in (self.host.config.get("climate_entity"),) if c)
        cfg = dict(self.host.config)
        # Issue #1722: the sleep rule travels to the worker as data ([sleep, wake]; the worker applies the same
        # hass-free rule), under the same condition the in-process predicate was built.
        sleep_window = list(sleep_window_times(cfg)) if cfg.get("sleep_indoor_temp_entity") else None
        # Issue #1432: the separate sleep sensor (None: none configured, or it is the primary): the per-room model
        # needs it modelled before it is used, so sleep hours are never forecast from the thermostat's room.
        sleep = cfg.get("sleep_indoor_temp_entity") or None
        sleep_sensor = sleep if sleep and sleep != primary else None
        return {
            "primary": primary,
            "sensors": sensors,
            "aliases": aliases,
            "sleep_window": sleep_window,
            "sleep_sensor": sleep_sensor,
        }

    async def _run_night_replay(self, reason: str) -> None:
        """The nightly recorded-night replay behind the night-strategy gate (Issue #1230 R6). Never raises.

        Runs in a worker process (Issue #1722), after the v4 fit and serialised with every zone's fit under the same
        domain lock, and stores its record next to the model (``night_validation``). A failure (including a failed or
        timed-out worker) keeps the previous record."""
        state = self.store
        model_dict = state.v4_model if state is not None else None
        if state is None or not isinstance(model_dict, dict) or model_dict.get("confidence", "none") == "none":
            return
        started = _monotonic()
        try:
            from . import night_replay  # noqa: PLC0415 - lazy: a broken engine costs the night plan, not setup

            now = dt_util.now()
            node = self.node_inputs()
            sleep_t, wake_t = self.host.sleep_and_wake()
            plan = sleep_plan(self.host.config)
            async with self.fit_lock():
                record = await self.host.process_job(
                    "v4_night_replay",
                    functools.partial(
                        night_replay.nightly_job_payload,
                        chart_entries=self.host.chart_rows(),
                        snapshots_fn=self.host.forecast_archive.get_snapshots,
                        raw_snapshots_fn=self.host.forecast_archive.get_snapshots_raw,
                        chart_window_fn=self.host.chart_log.rows_between,
                        tz=aware_tz(now),
                        now=now,
                        primary=node["primary"],
                        sensors=node["sensors"],
                        primary_aliases=node["aliases"],
                        sleep_window=node["sleep_window"],
                        week=plan.token() if plan is not None else None,  # Issue #2008
                        bed=(sleep_t.hour, sleep_t.minute),
                        wake=(wake_t.hour, wake_t.minute),
                        train_days=V4_FIT_TRAIN_DAYS,
                        model_fitted_at=str(model_dict.get("fitted_at") or ""),
                        # Issue #1525: what newer nights have not displaced carries over (never fades with time)
                        previous=state.night_validation if isinstance(state.night_validation, dict) else None,
                    ),
                    WORKER_TIMEOUT_V4_NIGHT_REPLAY_S,
                )
            if self.host.shut_down:
                return
            state.night_validation = record
            state.dirty = True
            self.host.timeline.forget_night()  # the next cycle plans against the new evidence
            self._night_replay_failed_logged = False
            _LOGGER.info(
                "night strategy replay (%s): %s nights replayed, %s with an ok fit, provisional=%s, took %.1fs",
                reason,
                record.get("n_nights_replayed"),
                record.get("n_ok_confidence_fits"),
                record.get("provisional"),
                _monotonic() - started,
            )
            await self.host.executor_job(self._files.save)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - advisory data only; the previous record (or none) stays
            if not self._night_replay_failed_logged:
                self._night_replay_failed_logged = True
                _LOGGER.warning("night strategy replay (%s) failed; keeping the previous record", reason, exc_info=True)
            else:
                _LOGGER.debug("night strategy replay failed again", exc_info=True)

    def _start_night_replay(self, reason: str) -> bool:
        """Start the night-strategy replay alone (a model without a record: an upgrade, a failed replay).

        Its own running flag, so it never makes a nightly fit skip; the domain lock serialises it with every fit."""
        if (
            self.host.latched  # Issue #1722: no worker once Home Assistant is stopping
            or self._night_replay_running
            or not self.host.engine_running("v4")
            or self.host.learning_fits_blocked()  # Issue #1545: the replay re-reads the chart log: part of the refit
        ):
            return False
        if not v4_shadow.predictor_available():
            return False
        self._night_replay_running = True
        self._last_fit_attempt = _monotonic()
        self._stamp_attempt()
        coro = self._night_replay_task(reason)
        try:
            # Issue #1722: the handle lets unload cancel it (cancelling kills the worker process)
            self._night_replay_handle = self.host.spawn(coro, background=True)
        except Exception:
            coro.close()
            self._night_replay_running = False
            raise
        return True

    def _stamp_attempt(self) -> None:
        """Remember in the model store that a fit or night replay is starting now (Issue #1722).

        Wall clock, so it survives a restart: ``async_restore_state`` seeds the 6 h retry throttle from it, and a
        restart within the retry interval no longer refits at once (a fit the restart killed wrote no ``last_fit``).
        Persisted by ``_persist_attempt`` as the first step of the task, before any work starts."""
        store = self.store
        if store is not None:
            store.fit_attempt_at = dt_util.now().isoformat()
            store.dirty = True

    async def _persist_attempt(self) -> None:
        """Save the attempt stamp before the fit work starts (the start methods are sync). Never raises."""
        try:
            if self.store is not None and not self.host.shut_down:
                await self.host.executor_job(self._files.save)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - save() never raises; this only guards a closing executor
            _LOGGER.debug("v4 fit: could not save the attempt stamp", exc_info=True)

    def _restore_attempt_throttle(self) -> None:
        """Seed the 6 h fit-retry throttle from the stored attempt stamp after a restart (Issue #1722).

        A stamp younger than ``V4_FIT_RETRY_MIN_INTERVAL_S`` makes ``_last_fit_attempt`` that old, so the cycle's
        first/retry fit and night replay wait out the rest of the interval. A future-dated, naive or unparseable
        stamp is ignored. The 03:15 nightly fit never reads ``_last_fit_attempt``: it is unaffected."""
        raw = getattr(self.store, "fit_attempt_at", None)
        age_s = restored_attempt_age(raw, now=dt_util.now(), within_s=V4_FIT_RETRY_MIN_INTERVAL_S)
        if age_s is not None:
            self._last_fit_attempt = _monotonic() - age_s
            _LOGGER.info("v4 fit retry throttled after restart: last attempt %d min ago", int(age_s // 60))

    async def _night_replay_task(self, reason: str) -> None:
        try:
            with log_capture.zone_scope(self.host.label):
                await self._persist_attempt()
                await self._run_night_replay(reason)
        finally:
            self._night_replay_running = False
            self._night_replay_handle = None
            self.host.emitter.run_pending_fit()

    async def _run_fit(self, reason: str) -> None:
        """Fit off the event loop and store the model; on any failure the previous model is kept."""
        started = _monotonic()
        try:
            with log_capture.zone_scope(self.host.label):
                await self._persist_attempt()  # Issue #1722: before any work; a restart then does not refit at once
                now = dt_util.now()
                tz = aware_tz(now)
                node = self.node_inputs()
                primary, sensors, aliases, sleep_window = (
                    node["primary"],
                    node["sensors"],
                    node["aliases"],
                    node["sleep_window"],
                )
                # Captured on the loop (rule: no self.* reads inside the executor job); the row copy is shallow.
                # One fit at a time across ALL zones (M5): several zones fitting at once starve the event loop (GIL).
                if reason == DISPLAY_FIT_REASON:
                    await self._run_display_fit(now, primary, sensors, aliases, sleep_window)
                    return
                async with self.fit_lock():
                    model_dict, seconds, fit_line = await self.host.process_job(
                        "v4_fit",
                        functools.partial(
                            v4_shadow.fit_job_payload,
                            chart_entries=self.host.chart_rows(),
                            snapshots_fn=self.host.forecast_archive.get_snapshots,
                            raw_snapshots_fn=self.host.forecast_archive.get_snapshots_raw,
                            chart_window_fn=self.host.chart_log.rows_between,
                            tz=tz,
                            now=now,
                            primary=primary,
                            sensors=sensors,
                            previous_model=self._files.v4_model,
                            primary_aliases=aliases,
                            sleep_window=sleep_window,
                            train_days=V4_FIT_TRAIN_DAYS,
                            sleep_sensor=node.get("sleep_sensor"),
                            climate_entity=self.host.config.get("climate_entity") or None,
                            served_modes=self._equipment_modes(),
                        ),
                        WORKER_TIMEOUT_V4_FIT_S,
                    )
                if self.host.shut_down:
                    return  # unloaded while fitting: drop the result
                state = self._files
                previous = state.v4_model if isinstance(state.v4_model, dict) else None
                if previous is not None and v4_shadow.keep_previous_model(
                    previous,
                    model_dict,
                    primaries=("_ca", primary),
                    climate_entity=self.host.config.get("climate_entity") or None,
                ):
                    # Issue #1529: an unusable refit is not evidence against the model in use (D35). Keep it for the
                    # decisions; record the refit for the Debug tab and the log; the next usable fit replaces it.
                    state.unusable_fit = v4_shadow.unusable_fit_record(
                        model_dict, at=now.isoformat(), reason=reason, kept=previous, previous_record=state.unusable_fit
                    )
                    state.dirty = True
                    self._last_fit = {
                        "at": now.isoformat(),
                        "reason": reason,
                        "seconds": round(seconds, 1),
                        "ok": True,
                        "unusable": True,
                    }
                    state.last_fit = dict(self._last_fit)
                    state.last_fit_error = None
                    notice = v4_shadow.unusable_fit_notice(state.unusable_fit)
                    (_LOGGER.warning if notice else _LOGGER.info)(
                        "v4 fit (%s): %s (%s) took %.1fs",
                        reason,
                        v4_shadow.describe_unusable_fit(state.unusable_fit),
                        fit_line,
                        seconds,
                    )
                    await self.host.executor_job(self._files.save)
                    return
                state.v4_model = model_dict
                state.unusable_fit = None
                if previous is None or previous.get("primary") != model_dict.get("primary"):
                    state.v4_mass_f = None  # a different primary node: re-seed the hidden node from the reading
                    state.v4_mass_at = None
                summary = v4_shadow.model_summary(model_dict)
                self._last_fit = {
                    "at": now.isoformat(),
                    "reason": reason,
                    "seconds": round(seconds, 1),
                    "ok": True,
                }
                state.last_fit = dict(self._last_fit)
                state.last_fit_error = None
                mae = summary["mae_by_lead"]
                _LOGGER.info(
                    "v4 fit (%s): %s span=%sd primary=%s sensors=%d took %.1fs",
                    reason,
                    fit_line or f"confidence={summary['confidence']} anchors={summary['n_anchors']} mae={mae}",
                    summary["span_days"],
                    summary["primary"],
                    len(summary["sensors"]),
                    seconds,
                )
                self._note_node_choice(reason, previous, model_dict)
                await self.host.executor_job(self._files.save)
                # Issue #1230 R6: the night-strategy gate's evidence is re-run right after every fit (own failures).
                await self._run_night_replay(reason)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed shadow fit keeps the previous model; nothing else is affected
            self._last_fit = {
                "at": dt_util.now().isoformat(),
                "reason": reason,
                "seconds": round(_monotonic() - started, 1),
                "ok": False,
            }
            self._files.last_fit = dict(self._last_fit)
            self._files.last_fit_error = "fit failed; see the log"
            self._files.dirty = True
            _LOGGER.warning("v4 fit (%s) failed; keeping the previous model", reason, exc_info=True)
            # Persist the failure now: with no model the cycle returns before its own throttled save, so the Debug
            # tab would otherwise lose last_fit_error on a restart.
            if not self.host.shut_down:
                try:
                    await self.host.executor_job(self._files.save)
                except Exception:  # noqa: BLE001 - save() never raises; this only guards a closing executor
                    _LOGGER.debug("v4 fit: could not save the failure record", exc_info=True)
        finally:
            self.fit_running = False
            self._fit_task = None
            self.host.emitter.run_pending_fit()

    def _equipment_modes(self) -> list[str] | None:
        """The modes the zone's EQUIPMENT can provide, for the v4 fit's confidence gates (Issue #1775), or None (both).

        A mode counts as missing only when its reason is ``equipment`` (the thermostat cannot do it); the season
        setting and the outdoor lockouts are policy, not equipment, and keep both modes required. While the thermostat
        advertises nothing (entity unavailable or missing) the answer is unknown, not "both": the modes stored on the
        current model are kept, so a heat-only home does not fall to ``low`` for a night. Never raises."""
        try:
            service = self.host.zone_service()
            modes = [
                m
                for m in (zc.FAMILY_HEAT, zc.FAMILY_COOL)
                if service.serves(m) or service.reason(m) != zc.REASON_EQUIPMENT
            ]
            if len(modes) == 1:
                return modes
            if self.thermostat_modes_unknown():
                model = self._files.v4_model
                fit = model.get("fit") if isinstance(model, dict) else None
                stored = fit.get("served_modes") if isinstance(fit, dict) else None
                if isinstance(stored, list) and len(stored) == 1 and stored[0] in (zc.FAMILY_HEAT, zc.FAMILY_COOL):
                    return [str(stored[0])]
        except Exception:  # noqa: BLE001 - the gates then require both modes, as before
            return None
        return None

    def thermostat_modes_unknown(self) -> bool:
        """True when the configured thermostat advertises no ``hvac_modes`` now (missing / unavailable entity)."""
        entity = self.host.config.get("climate_entity")
        state = self.host.hass.states.get(entity) if entity else None
        attrs = getattr(state, "attributes", None) or {}
        return not attrs.get("hvac_modes")

    def _note_node_choice(self, reason: str, previous: Mapping[str, Any] | None, model_dict: Mapping[str, Any]) -> None:
        """Say which model v4's decisions now read and why (Issue #1432). Never raises.

        Occupant view: pre-heat, pre-cool and the ceiling guard read v4's forecast of the reading CA
        uses. One INFO line on every fit names the model (the stitched CA reading, or each room separately) and the
        reason (which rooms qualified, a missing bedroom node, or the backtest scores); when the choice CHANGES between
        fits a ``forecast_model_changed`` Activity row says so in plain words. Temperatures in the user's unit."""
        try:
            choice = v4_shadow.node_choice(model_dict)
            if choice is None:
                return
            unit = self.host.config.get("temp_unit", "fahrenheit")
            ids = [s for s in (choice.get("primary"), choice.get("sleep")) if isinstance(s, str)]
            try:
                names = {m["id"]: m["name"] for m in self.sensors_meta(ids)}
            except Exception:  # noqa: BLE001 - friendly names are cosmetic
                names = {}
            changed = v4_shadow.node_choice_changed(previous, model_dict)
            headline, why = v4_shadow.describe_node_choice(
                choice, fmt_delta=lambda f: format_temp_delta(f, unit, 2), names=names, changed=changed
            )
            _LOGGER.info(
                "v4 fit (%s): decisions use the %s model (%s): %s: %s",
                reason,
                choice.get("model"),
                choice.get("reason"),
                headline,
                why or "-",
            )
            if changed:
                # The Activity row is rendered in the report's unit: its temperature differences are ``{tN}`` slots
                # filled from ``temps_f`` (degrees F) at render time; braces in friendly names are escaped.
                temps: dict[str, float] = {}

                def _slot(f: float) -> str:
                    key = f"t{len(temps)}"
                    temps[key] = round(float(f), 3)
                    return "{" + key + "}"

                esc = {k: str(v).replace("{", "{{").replace("}", "}}") for k, v in names.items()}
                _h, template = v4_shadow.describe_node_choice(choice, fmt_delta=_slot, names=esc, changed=True)
                prev = v4_shadow.node_choice(previous) or {}
                self.host.emit_event(
                    "forecast_model_changed",
                    {
                        "zone": self.host.label,
                        "from_model": prev.get("model"),
                        "to_model": choice.get("model"),
                        "reason": choice.get("reason"),
                        "headline": headline,
                        "detail_template": template,
                        "temps_f": temps,
                    },
                )
        except Exception:  # noqa: BLE001 - a log line must never fail the fit
            _LOGGER.debug("v4 node-choice note failed", exc_info=True)

    async def _run_display_fit(
        self, now: datetime, primary: str, sensors: list[str], aliases: tuple[str, ...], sleep_window: Any
    ) -> None:
        """Fold newly qualified display-only sensor nodes into the stored model (Issue #1422, option b). Never raises.

        Occupant view: the bedroom or thermostat line appears on the Status chart within about 6 h of the sensor
        reaching 3 days of its own history. Display only: ``v4_shadow.run_display_fit`` copies every control key of
        the stored model through unchanged (house, control nodes, thermostat, confidence, ``fitted_at``), so the
        decisions read the same model; no night replay runs (its evidence depends on the control model alone). A
        failure keeps the stored model and does not mark the fit as failed."""
        state = self._files
        model_dict = state.v4_model
        if not isinstance(model_dict, dict) or model_dict.get("confidence", "none") == "none":
            return
        try:
            async with self.fit_lock():
                new_dict, seconds, line = await self.host.process_job(
                    "v4_display_fit",
                    functools.partial(
                        v4_shadow.display_fit_job_payload,
                        chart_entries=self.host.chart_rows(),
                        chart_window_fn=self.host.chart_log.rows_between,
                        tz=aware_tz(now),
                        now=now,
                        primary=primary,
                        sensors=sensors,
                        model_dict=model_dict,
                        primary_aliases=aliases,
                        sleep_window=sleep_window,
                        train_days=V4_FIT_TRAIN_DAYS,
                    ),
                    WORKER_TIMEOUT_V4_DISPLAY_FIT_S,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - display lines only; the stored model stays
            _LOGGER.warning("v4 display-node fit failed; keeping the stored model", exc_info=True)
            return
        if self.host.shut_down or state.v4_model is not model_dict:
            return  # unloaded, or a full fit replaced the model meanwhile: drop this result
        state.v4_model = new_dict
        state.dirty = True
        _LOGGER.info("v4 fit (%s): %s took %.1fs", DISPLAY_FIT_REASON, line, seconds)
        await self.host.executor_job(self._files.save)

    def _display_pending(self, model_dict: Mapping[str, Any]) -> list[str]:
        """Sensors that newly qualify as display-only nodes (Issue #1422); ``[]`` on any error. Event loop: one pass
        over the last 30 days of chart rows, run at most every 6 h (the retry interval)."""
        try:
            node = self.node_inputs()
            now = dt_util.now()
            # Issue #1730: only the last 30 days are read; they are found by bisection (the log is time-sorted), not by
            # copying and parsing every row of up to a year on the event loop. display_pending windows them again.
            t = now.timestamp()
            rows = self.host.chart_log.rows_between(t - V4_FIT_TRAIN_DAYS * 86400.0, t + 1.0)
            return v4_shadow.display_pending(
                model_dict,
                rows if rows is not None else self.host.chart_rows(),
                now=now,
                tz=aware_tz(now),
                primary=node["primary"],
                sensors=node["sensors"],
                train_days=V4_FIT_TRAIN_DAYS,
            )
        except Exception:  # noqa: BLE001 - a display trigger must never break the cycle
            _LOGGER.debug("v4 display-node check failed", exc_info=True)
            return []

    # ---- the live plan and loop a forecast follows (display only) ----

    def observed_inputs(self, inputs: Sequence[Any], hold: Any) -> list[Any]:
        """Observe-only (automation off) adjustment of the display forecast's steps, after the armed band (Issue #1775):
        the thermostat's own hold where no day classification exists yet (start-up; the armed band applies it
        otherwise), else, when the thermostat pins no mode, the plan limited to the sides this zone serves. With
        automation on the steps are returned as they are. Display only."""
        out: list[Any] = list(inputs)
        if self.host.automation_enabled:
            return out
        if self.host.classification is None:
            out = v4_shadow.apply_hold(out, hold)
        if hold is None:
            _svc = self.host.zone_service()
            out = v4_shadow.mask_sides(out, can_heat=_svc.heat, can_cool=_svc.cool)
        return out

    def override_hold(self) -> Any:
        """The occupant override the thermostat holds now, for the v4 display forecast (Issue #1616): a READ of the
        engine's override flag and its grace end, and of the thermostat's live mode and setpoint. Display only.

        Issue #1775: in observe-only Climate Advisor commands nothing, so the forecast follows the thermostat's own
        mode and setpoint for the whole horizon instead (``v4_shadow.observe_hold``)."""
        observed = self.host.observe_only_thermostat()
        if observed is not None:
            return v4_shadow.observe_hold(mode=observed[0], setpoint_f=observed[1])
        entity = self.host.controlled_thermostat()
        climate = self.host.hass.states.get(entity)
        return v4_shadow.override_hold(
            self.host.engine,
            mode=climate.state if climate is not None else None,
            setpoint_f=self.host.setpoint_of(entity),  # mode and setpoint of one thermostat (the lead)
        )

    def _loop_facts(self) -> dict[str, Any]:
        """The live bedroom loop's facts for the v4 forecasts (Issues #1593, #1616): the engine's loop description
        (``remote_offset_state``, called through ``decide_sync`` so the coordinator's facts are passed in, as every
        engine call from outside automation.py is), its raise clock and measured startup latency. READ-ONLY."""
        engine = self.host.engine
        latency = getattr(engine, "_remote_startup_latency_s", None)
        return {
            "state": self.host.decide_sync(engine.remote_offset_state),
            "raise_at": getattr(engine, "_remote_raise_at", None),
            "latency_s": latency if isinstance(latency, (int, float)) else None,
        }

    def live_sleep_loop(self, now: datetime, gated_steps: int = 0) -> Any:
        """The emulated bedroom loop for the v4 display forecast made now (Issue #1593): ``live_loop_emulator``
        on the live loop's facts (``_loop_facts``) and the live loop's own swing. Display only: the emulator moves
        forecast setpoints, never the thermostat."""
        engine = self.host.engine
        return v4_shadow.live_loop_emulator(
            **self._loop_facts(),
            swing_heat_f=engine._remote_swing_f("heat"),
            swing_cool_f=engine._remote_swing_f("cool"),
            now=now,
            unit=self.host.config.get("temp_unit", "fahrenheit"),
            step_minutes=v4_shadow.step_minutes(),
            gated_steps=gated_steps,
        )

    def night_loop_now(self, now: datetime) -> dict[str, Any]:
        """The live bedroom loop and run for ``v4_shadow.night_inputs`` (Issue #1593; used only when the night is
        already under way): the offset in force and its raise clock (``v4_shadow.live_loop_seed`` on
        ``_loop_facts``), the measured startup latency, and the heating / cooling run from the newest chart rows
        (``run_state_from_rows``, as the display cycle reads it). Read-only; a failed read plans the night from the
        loop's start (offset 0, no run)."""
        try:
            facts = self._loop_facts()
            offset, since = v4_shadow.live_loop_seed(facts["state"], facts["raise_at"], now)
            action, minutes = v4_shadow.run_state_from_rows(self.host.chart_rows()[-80:], now)
        except Exception:  # noqa: BLE001 - advice never fails on a live read
            _LOGGER.debug("night strategy: live loop state unreadable; planning from offset 0", exc_info=True)
            return {}
        return {
            "loop_offset_f": offset,
            "loop_since_raise_s": since,
            "loop_startup_latency_s": facts["latency_s"],
            "run_now": (1 if action == "heating" else -1, float(minutes or 0.0)) if action else None,
        }

    # ---- the forecast of every planning cycle ----

    async def shadow_cycle(self) -> None:
        """Per 30-minute cycle: predict 24 h with v4 and archive 1/4/12/24 h. Never raises into the cycle.

        Skipped while v4 is neither the primary nor the shadow engine: an engine that is switched off is not fitted,
        predicted or archived."""
        if not self.host.engine_running("v4"):
            return
        try:
            await self._shadow_cycle_impl()
            self._cycle_failed_logged = False
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - v4 failure must never affect the cycle
            # First failure at WARNING with the traceback, repeats at DEBUG: a broken shadow must not spam the log.
            # getattr: the handler itself must never raise (a partially built coordinator has no flag yet).
            if not self._cycle_failed_logged:
                self._cycle_failed_logged = True
                _LOGGER.warning("v4 shadow cycle failed (v3 and the house are unaffected)", exc_info=True)
            else:
                _LOGGER.debug("v4 shadow cycle failed again", exc_info=True)

    def live_row(self, now: datetime) -> dict[str, Any]:
        """The fields of a chart row from the live readings (what the 30-minute row will carry), without writing one."""
        return {
            "indoor_sensors": self.host.chart_indoor_sensors(),
            "indoor": self.host.indoor_temp(),
            "outdoor": self.host.outdoor_temp,
            "pred_outdoor": self.host.weather.forecast_now(now),
            "hvac": self.host.hvac_action(),
            "fan_running": self.host.fan_running(),
            "windows_open": self.host.any_sensor_open(),
            "setpoint": self.host.chart_setpoint(),
        }

    async def control_cycle(self) -> None:
        """Before the decisions: predict 24 h with v4 from the live readings (Issue #1230 R6b; still 24 h on the real
        hourly forecast after Issue #1483, which only lengthens the display line).

        The curve the decisions scan is the house's own drift under the plan's windows with NO thermostat acting (the
        v4 baseline): the ceiling guard and the nat-vent plan ask "when does the house leave the band on its own?", and
        the plan path (setpoints at both band edges) holds the room at the edge, so it could never show a breach.
        The post-chart shadow cycle cannot feed decisions (it runs after them and reads the row they write), so the
        primary engine predicts here, in the executor, from the same inputs (``prediction_inputs``). It writes no mass
        state, archive or chart extras: the shadow cycle still owns those, so nothing is advanced twice. A failure
        leaves ``control_future`` unset, which the caller reads as "nothing computed this cycle"."""
        self.control_future = None
        model_dict = self.model
        if not isinstance(model_dict, dict) or model_dict.get("confidence", "none") == "none":
            return
        started = _perf_counter()
        try:
            now = dt_util.now()
            cycle = self.prediction_inputs(now, self.live_row(now), model_dict)
            predictions, _mass = await self.host.executor_job(
                functools.partial(v4_shadow.run_cycle, baseline=True, **cycle)
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the decisions use the schedule estimate for this cycle
            _LOGGER.warning("v4 prediction for the decisions failed; using the schedule estimate", exc_info=True)
            return
        if self.host.shut_down or not predictions or not cycle["inputs"]:
            return
        self.control_future = {"at": now.isoformat(), "predictions": predictions}
        _LOGGER.debug(
            "v4 control prediction: %d points per sensor, cost=%.1fms",
            len(next(iter(predictions.values()), [])),
            (_perf_counter() - started) * 1000.0,
        )

    def hourly_until(self, now: datetime) -> str | None:
        """ISO time of the last real hourly forecast hour (Issue #1483: where the chart draws v4's line as rougher)."""
        pts = [d if d.tzinfo is not None else d.replace(tzinfo=now.tzinfo) for d, _t in self.host.weather.points()]
        return max(pts).isoformat() if pts else None

    def _later_window_plans(self, now: datetime) -> list[tuple[bool, Any, Any] | None]:
        """Each later day's planned window period ``(recommended, open, close)`` for v4's week-long line (#1483)."""
        return [
            (p["windows_recommended"], p["window_open_time"], p["window_close_time"]) if p is not None else None
            for p in self.host.later_day_plans(now)
        ]

    def sleep_node(self, model_dict: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
        """``(sleep sensor id, sleep_time, wake_time)`` when the configured sleep sensor is a node of the model, or the
        model's primary is a room node (Issue #1432: then ``_ca`` is always composed, and a sleep hour the bedroom
        node cannot answer is left out instead of being filled from the thermostat's room)."""
        sleep_entity = self.host.config.get("sleep_indoor_temp_entity")
        primary = model_dict.get("primary")
        sleep_node = (
            sleep_entity
            if sleep_entity
            and sleep_entity != primary
            and (sleep_entity in (model_dict.get("sensors") or []) or (isinstance(primary, str) and primary != "_ca"))
            else None
        )
        bedtime, wake = sleep_window_times(self.host.config) if sleep_node else (None, None)
        return sleep_node, bedtime, wake

    def _main_node(self, model_dict: Mapping[str, Any]) -> dict[str, Any]:
        """``ca_main_node`` / ``ca_main_rest_window`` for the v4 display forecast (Issue #1838), or ``{}``.

        With "Main Sensor Location" set to remote, the live loop steers the thermostat on the main sensor all day, so
        the forecast emulates it on that sensor's node -- when it is a node of the model other than its primary (a
        primary node is the room the emulated thermostat already holds, and the stitched ``_ca`` model has no room
        node). The rest window is the sleep window when a sleep sensor is configured (it steers there); without one the
        main sensor steers through the night too. Pure read."""
        if not main_sensor_remote(self.host.config):
            return {}
        entity = self.host.config.get("indoor_temp_entity")
        primary = model_dict.get("primary")
        if not entity or entity == primary or entity not in (model_dict.get("sensors") or []):
            return {}
        rest: tuple[str, str] | None = None
        if self.host.config.get("sleep_indoor_temp_entity"):
            sleep_time, wake_time = sleep_window_times(self.host.config)
            if sleep_time and wake_time:
                rest = (sleep_time, wake_time)
        return {"ca_main_node": entity, "ca_main_rest_window": rest}

    def prediction_inputs(
        self,
        now: datetime,
        row: Mapping[str, Any],
        model_dict: Mapping[str, Any],
        *,
        week: bool = False,
    ) -> dict[str, Any]:
        """Every input of one v4 prediction, as ``v4_shadow.run_cycle`` keywords (plus ``readings``/``inputs`` echoed).

        Shared by the post-chart shadow cycle (``row`` = the chart row it just wrote) and the pre-decision control cycle
        (``row`` = the live readings, ``live_row``), so the two cannot drift. Reads the stored hidden-mass state and
        never writes it. Event loop only (reads entity states and the chart log).

        ``week=True`` (the display cycle only, Issue #1483) predicts up to ``V4_PREDICT_HORIZON_HOURS`` (a week) on the
        real hourly forecast followed by the hours built from the daily highs and lows, with each later day's planned
        window period. The decisions' cycle keeps ``V4_CONTROL_HORIZON_HOURS`` (24 h) on the real hourly forecast, so
        its inputs are unchanged; the first 24 h of both are the same inputs."""
        run_action, run_minutes = v4_shadow.run_state_from_rows(self.host.chart_rows()[-80:], now)
        sleep_node, sleep_time, wake_time = self.sleep_node(model_dict)
        readings: dict[str, float | None] = dict(row.get("indoor_sensors") or {})
        readings["_ca"] = row.get("indoor")
        climate = self.host.hass.states.get(self.host.controlled_thermostat())  # Issue #1546: the source in use
        mode = climate.state if climate is not None else ""
        setpoint = row.get("setpoint")
        sample_fields = {
            "outdoor_f": row.get("outdoor"),
            "forecast_outdoor_f": row.get("pred_outdoor"),
            "hvac_action": row.get("hvac") or None,
            "fan_running": bool(row.get("fan_running")),
            "windows_open": bool(row.get("windows_open")),
            "heat_sp_f": setpoint if mode == "heat" else None,
            "cool_sp_f": setpoint if mode == "cool" else None,
        }

        # The plan v3 follows: raw hourly forecast, target-band setpoints, per-day mode, window span.
        local_tz = now.tzinfo
        hourly = [(d if d.tzinfo is not None else d.replace(tzinfo=local_tz), t) for d, t in self.host.weather.points()]
        if week:
            # Issue #1483: past the real hourly forecast, the chart's own hourly curve from the daily highs and lows
            # (#906). Real hours are kept as they are; only the hours after the last real one are added.
            hourly = self.host.weather.outlook_hourly(hourly, now)
        band: list[tuple[datetime, float | None, float | None]] = []
        lower_now, upper_now = self.host.target_band_now()
        band.append((now, lower_now, upper_now))
        for b in self.host.band_schedule:
            b_ts = dt_util.parse_datetime(b.get("ts", ""))
            if b_ts is not None and b_ts > now:
                band.append((b_ts, b.get("lower"), b.get("upper")))
        c = self.host.classification
        windows = (
            bool(c.windows_recommended) if c else False,
            getattr(c, "window_open_time", None) if c else None,
            getattr(c, "window_close_time", None) if c else None,
        )
        # Tomorrow's own planned window period (the timeline's plan_days[1]) for tomorrow's hours (Issue #1391);
        # unknown -> None -> closed. The plan and control (baseline) cycles share these inputs.
        tomorrow_windows = self.host.tomorrow_window_plan()
        inputs = v4_shadow.build_inputs(
            now=now,
            hourly=hourly,
            band=band,
            day_modes=self.host.day_modes(now, self.host.classification),
            windows=windows,
            tomorrow_windows=tomorrow_windows,
            later_windows=self._later_window_plans(now) if week else (),
            horizon_hours=V4_PREDICT_HORIZON_HOURS if week else V4_CONTROL_HORIZON_HOURS,
            step_min=v4_shadow.step_minutes(),
            # Issue #1914: the ventilator's expected shares per hour (same plan as the v3 forecast); none set -> ().
            ventilation=(
                self.host.ventilation_shares([d for d, _t in hourly], now)
                if vent_input.ventilation_configured(getattr(self.host, "config", None))
                else ()
            ),
            neighbour=self.host.neighbour_forecast(now),  # Issue #1986: None for a zone without a link
        )

        # Hidden thermal-mass node: step it for the time since it was last advanced, or re-seed after a long gap.
        state = self._files
        mass = state.v4_mass_f
        at = dt_util.parse_datetime(state.v4_mass_at) if state.v4_mass_at else None
        step_s = v4_shadow.step_minutes() * 60
        gap = (now - at).total_seconds() if at is not None else None
        if mass is None or gap is None or gap < 0 or gap > V4_MASS_MAX_GAP_S:
            mass, mass_steps = None, 1
        else:
            mass_steps = max(1, round(gap / step_s))
        return {
            "model_dict": model_dict,
            "now": now,
            "tz": now.tzinfo,
            "readings": readings,
            "outdoor_now_f": row.get("outdoor"),
            "forecast_now_f": row.get("pred_outdoor"),
            "hvac_action_now": run_action,
            "run_elapsed_min": run_minutes,
            "ca_sleep_node": sleep_node,
            "ca_sleep_time": sleep_time,
            "ca_wake_time": wake_time,
            **self._main_node(model_dict),
            "mass_f": mass,
            "mass_steps": mass_steps,
            "sample_fields": sample_fields,
            "inputs": inputs,
        }

    async def _shadow_cycle_impl(self) -> None:
        if self.host.shut_down:
            return
        state = self.store
        archive = self.archive
        if state is None or archive is None:
            return  # a partially built coordinator (tests via __new__, headless tools): the shadow is simply off
        model_dict: Any = state.v4_model
        has_model = isinstance(model_dict, dict)
        # Issue #1529: while the last refit was unusable (a usable model kept in use) it is retried the same way.
        if not has_model or model_dict.get("confidence", "none") == "none" or isinstance(state.unusable_fit, dict):
            # First fit once startup coalescing is over (the chart log and forecast archive are loaded by then). A
            # stored "none" model (too little history yet) counts as no model here: retried at most every 6 h instead
            # of waiting for the 03:15 refit.
            if not self.host.settling:
                last = self._last_fit_attempt
                if last is None or _monotonic() - last >= V4_FIT_RETRY_MIN_INTERVAL_S:
                    self.start_fit("first" if not has_model else "retry")
            if not has_model:
                return
        elif (
            state.night_validation is None
            and not self.fit_running
            and not self._night_replay_running
            and not self.host.settling
        ):
            # Issue #1230 R6: a model without a night-strategy record (an upgrade; a failed replay) gets the replay
            # now rather than at the next 03:15 fit, at most every 6 h.
            last = self._last_fit_attempt
            if last is None or _monotonic() - last >= V4_FIT_RETRY_MIN_INTERVAL_S:
                self._start_night_replay("night_replay")
        if model_dict.get("confidence", "none") != "none" and not self.fit_running and not self.host.settling:
            # Issue #1422: a sensor that newly qualifies as a display-only node (3+ days of its own history) is folded
            # in at the 6-hourly retry instead of waiting for 03:15. Display only: the control model is not refitted.
            last_chk = self._last_display_check
            if last_chk is None or _monotonic() - last_chk >= V4_FIT_RETRY_MIN_INTERVAL_S:
                self._last_display_check = _monotonic()
                if self._display_pending(model_dict):
                    self.start_fit(DISPLAY_FIT_REASON)
        started = _perf_counter()
        now = dt_util.now()
        model_dict = self.host.at_current_power(model_dict)  # Issue #2149: every forecast below
        sleep_node, sleep_time, wake_time = self.sleep_node(model_dict)
        archive.set_ca_source(
            model_dict.get("primary"),
            sleep=sleep_node,
            sleep_time=sleep_time,
            wake_time=wake_time,
            tz=getattr(now.tzinfo, "key", None),
        )
        # The row this cycle just wrote: the fit trains on exactly these fields.
        row = self.host.chart_log.last_entry()
        row_ts = dt_util.parse_datetime(row.get("ts", "")) if row else None
        if row is None or row.get("event") is not None or row_ts is None or abs((now - row_ts).total_seconds()) > 120:
            _LOGGER.debug("v4 shadow: no chart row for this cycle; skipped")
            return
        # Issue #1483: the display line runs up to a week, as far as the forecast goes (decisions stay on 24 h).
        cycle = self.prediction_inputs(now, row, model_dict, week=True)
        readings = cycle["readings"]
        inputs = cycle["inputs"]
        # Issue #1553: inside the sleep window the house regulates the bedroom through the remote-sensor outer loop
        # (#1194); the display forecast emulates it with the live rule, so the chart shows what the house will do.
        # Issue #1593: the emulated loop starts from the live one (the offset in force, its raise clock, the live
        # swing and startup wait), and the sleep-window steps carry the band the engine arms at bedtime, not the
        # schedule's ramp into it (the schedule itself is unchanged: the chart, v3 and the comfort score read it).
        # Issue #1610: every home's thermostat gets the flat sleep band at bedtime, with or without a sleep sensor.
        # Issue #1616: and the awake band from wake time (no ramp), and an occupant's own setpoint until the override is
        # due to end (the remote loop's gate is closed while it holds, as live).
        hold = self.override_hold()
        if self.host.classification is not None:
            inputs = cycle["inputs"] = v4_shadow.with_armed_band(
                inputs,
                band_at=band_resolver_for(
                    self.host.classification,
                    self.host.config,
                    self.host.emitter.early_stop_until,
                    hold_at=self.host.hold_at(),
                    peak_at=self.host.peak_at,
                ),
                occupancy_mode=self.host.occupancy_mode,
                hold=hold,
            )
        inputs = cycle["inputs"] = self.observed_inputs(inputs, hold)
        held = sum(1 for i in inputs if hold is not None and hold.holds(i.ts))
        steered = cycle.get("ca_sleep_node") or cycle.get("ca_main_node")
        sleep_loop = self.live_sleep_loop(now, gated_steps=held) if steered else None
        predictions, new_mass = await self.host.executor_job(
            functools.partial(v4_shadow.run_cycle, display=True, sleep_loop=sleep_loop, **cycle)
        )
        if bool(self.host.shut_down):  # asked again: unloaded while predicting
            return
        # Issue #1546 (part 2): the chart and the "Next 24 hours" plan follow the source in use. The main source's
        # files (mass state, archive, scores) keep the main model's own run above; the planning source's forecast is a
        # second run from the same start, shown only.
        two = self.host.sources.router is not None
        shown_loop = self.live_sleep_loop(now, gated_steps=held) if steered and two else None  # a fresh one
        shown = await self.host.source_learning.async_display_run(
            model_dict, predictions, v4_shadow.run_cycle, {**cycle, "display": True, "sleep_loop": shown_loop}
        )
        state.v4_mass_f = new_mass
        state.v4_mass_at = now.isoformat()
        state.dirty = True
        added = 0
        if predictions and inputs:
            added = archive.record(now, predictions, model_dict.get("primary"))
        # Status chart (R2): keep the newest 24 h lines, the corrected outdoor forecast and the no-plan baseline for
        # get_chart_data (display only; each extra fails on its own into an empty line).
        self.last_future = None
        if predictions and inputs:
            try:
                corrected, baseline = await self.host.executor_job(
                    functools.partial(
                        v4_shadow.chart_extras,
                        model_dict=model_dict,
                        now=now,
                        tz=aware_tz(now),
                        readings=readings,
                        mass_f=new_mass,
                        inputs=inputs,
                        outdoor_now_f=row.get("outdoor"),
                        forecast_now_f=row.get("pred_outdoor"),
                        ca_sleep_node=cycle["ca_sleep_node"],
                        ca_sleep_time=cycle["ca_sleep_time"],
                        ca_wake_time=cycle["ca_wake_time"],
                    )
                )
            except Exception:  # noqa: BLE001 - the extra lines are optional; v4 lines still draw
                _LOGGER.debug("v4 shadow: chart extras failed", exc_info=True)
                corrected, baseline = [], {}
            self.last_future = {
                "at": now.isoformat(),
                "predictions": shown,
                "corrected": corrected,
                "baseline": baseline,
                # Issue #1483: the last REAL hourly forecast hour; past it the line runs on the daily highs and lows
                "hourly_until": self.hourly_until(now),
            }
        # The archive file is a few MB: rewrite it at most hourly (and once at shutdown).
        mono = _monotonic()
        last_save = self._last_archive_save
        if (archive.dirty or state.dirty) and (last_save is None or mono - last_save >= V4_ARCHIVE_SAVE_MIN_INTERVAL_S):
            self._last_archive_save = mono
            if archive.dirty:
                await self.host.executor_job(archive.save)
            if state.dirty:
                await self.host.executor_job(self._files.save)
        cost_ms = (_perf_counter() - started) * 1000.0
        self._last_cycle = {
            "at": now.isoformat(),
            "ms": round(cost_ms, 1),
            "predicted": bool(predictions),
            "archived": added,
            "inputs": len(inputs),
        }
        _LOGGER.debug(
            "v4 shadow: predicted=%s inputs=%d archived=%d cost=%.1fms", bool(predictions), len(inputs), added, cost_ms
        )

    async def flush(self) -> None:
        """Write the archive and model file once more on unload if they changed.

        A failed write is retried once; if it still fails the loss is logged at WARNING (shadow data only). The caller
        guards it (``_flush_prediction_files``), together with v3's archive.
        """
        archive = self.archive
        store = self.store
        for attempt in (1, 2):
            if archive is not None and archive.dirty and not await self.host.executor_job(archive.save):
                if attempt == 2:
                    _LOGGER.warning(
                        "v4 archive: could not be written at shutdown; up to %d slots of predictions are lost",
                        sum(archive.slot_count().values()),
                    )
                continue
            break
        for attempt in (1, 2):
            if store is not None and store.dirty and not await self.host.executor_job(self._files.save):
                if attempt == 2:
                    _LOGGER.warning("v4 model: could not be written at shutdown; the last fit state is lost")
                continue
            break

    # ---- what is shown ----

    def accuracy_inputs(self) -> dict[str, Any]:
        """Everything the prediction-accuracy endpoint needs from this zone, read on the event loop (Issue #1230 R1).

        The endpoint builds its payload in the executor from these (shallow copies and the archive object), so no
        coordinator attribute is read off the loop. Read-only: nothing here changes zone state.
        """
        model = self._files.v4_model
        # "_ca" has its own entry below; a _ca-only model also lists it among its sensors (Issue #1400: no duplicate).
        ids = (
            [s for s in (model.get("sensors") or []) if isinstance(s, str) and s != "_ca"]
            if isinstance(model, dict)
            else []
        )
        for sid in self.host.chart_indoor_sensors():
            if sid not in ids:
                ids.append(sid)
        _lang = i18n.hass_language(getattr(self.host, "hass", None))
        _ca_name = i18n.Msg("status.sensor_meta.ca_name")
        _ca_role = i18n.Msg("status.sensor_meta.ca_role")
        meta: list[dict[str, Any]] = [
            {
                "id": "_ca",
                "name": i18n.render(_ca_name, _lang),
                "name_msg": _ca_name.to_wire(),
                "role": i18n.render(_ca_role, _lang),
                "role_code": "ca_reading",
                "role_msg": _ca_role.to_wire(),
            }
        ]
        meta.extend(
            {
                "id": m["id"],
                "name": m["name"],
                "role": m["role"],
                "role_code": m.get("role_code"),
                "role_msg": m.get("role_msg"),
            }
            for m in self.sensors_meta(ids)
        )
        return {
            "zone": self.host.entry_id,
            "unit": self.host.config.get("temp_unit", "fahrenheit"),
            "config_dir": Path(self.host.hass.config.config_dir),
            "chart_rows": self.host.chart_rows(),
            "chart_log": self.host.chart_log,  # Issue #1730: its sorted view is bisected
            "archive": self.archive,
            "v3_archive": self.host.v3_archive,  # Issue #1492: v3 at 1/4/12/24 h for the scorecard
            "model": self.model_summary(),
            "sensors_meta": meta,
            "primary_engine": self.host.primary_engine_id(),
            "shadow_engine": self.host.shadow_engine_id(),
        }

    def sensors_meta(self, ids: Sequence[str]) -> list[dict[str, Any]]:
        """``[{id, name, role, primary}]`` for indoor sensor entity ids: friendly name and a plain-language role.

        Used by the prediction-accuracy page and the Status chart (Issue #1230 R2) so both name a sensor the same way.
        """
        climate = self.host.config.get("climate_entity", "")
        companion = self.host.companion_in_use
        sleep_entity = self.host.config.get("sleep_indoor_temp_entity")
        model = getattr(self.store, "v4_model", None)
        primary = (model.get("primary") if isinstance(model, dict) else None) or climate

        def _name(entity_id: str) -> str:
            try:
                st = self.host.hass.states.get(entity_id)
                friendly = st.attributes.get("friendly_name") if st is not None else None
            except Exception:  # noqa: BLE001 - a name is cosmetic
                friendly = None
            return str(friendly) if isinstance(friendly, str) and friendly else entity_id

        def _role(entity_id: str) -> str:
            if entity_id == companion:
                return "finer_sensor"
            if entity_id == climate:
                return "thermostat"
            if entity_id == sleep_entity:
                return "bedroom_sensor"
            return "room_sensor"

        _lang = i18n.hass_language(getattr(self.host, "hass", None))
        out: list[dict[str, Any]] = []
        for sid in ids:
            code = _role(sid)
            role_msg = i18n.Msg(_SENSOR_ROLE_KEYS[code])
            out.append(
                {
                    "id": sid,
                    "name": _name(sid),
                    "role": i18n.render(role_msg, _lang),
                    "role_code": code,
                    "role_msg": role_msg.to_wire(),
                    "primary": sid == primary,
                }
            )
        return out

    def chart_series(
        self,
        *,
        now: datetime,
        start: float,
        end: float,
        range_str: str,
        unit: str,
        historical: bool,
        sensor_ids: Sequence[str],
        raw_log: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        """The ``v4`` block of ``get_chart_data()`` (Issue #1230 R2). Runs in the chart-data executor job.

        Occupant view: while v4 is the primary or comparison engine the Status chart draws its lines whenever it has
        anything to draw - there is no accuracy gate. That
        includes v4's "Climate Advisor reading" (``_ca``) line, the only line of a ``_ca``-only model (Issue #1400),
        broken at every bedtime / wake-up sensor swap (``breaks["_ca"]``, from ``ca_swap_epochs``: the chart log's
        ``band_sensor`` changes, else the configured sleep window), plus one line per modelled sensor. DISPLAY ONLY:
        no decision reads this, and it never raises (a failure reads as "not ready").
        """
        off: dict[str, Any] = {"ready": False, "reason": "shadow_off", "gate": None, "leads": [], "sensors": []}
        try:
            store = self.store
            archive = self.archive
            if store is None or archive is None:
                return off
            if not self.host.engine_running("v4"):
                return {**off, "reason": "not_running"}
            backtest = load_backtest(Path(self.host.hass.config.config_dir), self.host.entry_id)
            model_dict = store.v4_model if isinstance(store.v4_model, dict) else None
            corrected_past: list[tuple[datetime, float]] = []
            if model_dict is not None:
                rows = [r for r in raw_log if r.get("pred_outdoor") is not None and r.get("ts")]
                times = [parsed for parsed in (dt_util.parse_datetime(r["ts"]) for r in rows) if parsed is not None]
                if times and len(times) == len(rows):
                    try:
                        corrected_past = v4_shadow.corrected_forecast(
                            model_dict=model_dict,
                            times=times,
                            raw_f=[r["pred_outdoor"] for r in rows],
                            tz=aware_tz(now),
                        )
                    except Exception:  # noqa: BLE001 - optional line
                        _LOGGER.debug("v4 chart: past corrected forecast failed", exc_info=True)
            ids = list(sensor_ids)
            for sid in (model_dict.get("sensors") or []) if model_dict else []:
                if isinstance(sid, str) and sid not in ids:
                    ids.append(sid)
            # Issue #1400: the "_ca" line is broken wherever CA swaps the sensor it reads (bedtime / wake-up).
            ca_swaps = self.host.chart_ca_swaps(raw_log, start, end, now=now, historical=historical)
            return build_chart_v4(
                now=now,
                start=start,
                end=end,
                range_str=range_str,
                unit=unit,
                historical=historical,
                archive=archive,
                backtest=backtest,
                model=self.model_summary(),
                last_future=self.last_future,
                sensor_ids=ids,
                corrected_past=corrected_past,
                ca_swaps=ca_swaps,
            )
        except Exception:  # noqa: BLE001 - display only; a failure must never break chart_data
            _LOGGER.debug("v4 chart series failed", exc_info=True)
            return {**off, "reason": "error"}

    def model_summary(self) -> dict[str, Any]:
        """Debug/diagnostics view of the v4 shadow: model confidence, fit time, span, per-lead training MAE.

        Temperatures and errors are shown in the user's unit. Never raises (a bad stored model reads as no model).
        """
        try:
            unit = self.host.config.get("temp_unit", "fahrenheit")
            state = self._files
            assert self.archive is not None  # narrowing
            out = v4_shadow.model_summary(state.v4_model)
            choice = out.pop("node_choice", None)  # raw degrees F: shown below in words, in the user's unit
            out["mae_by_lead"] = {k: display_delta(v, unit, 2) for k, v in out.get("mae_by_lead", {}).items()}
            out["unit"] = UNIT_SYMBOL.get(unit, "°F")
            out["engine_available"] = v4_shadow.predictor_available()
            out["mass"] = display_temp(state.v4_mass_f, unit)
            out["fit_running"] = self.fit_running
            out["last_fit"] = dict(self._last_fit)
            out["last_cycle"] = dict(self._last_cycle)
            out["archive_slots"] = self.archive.slot_count()
            # Issue #1529: the last refit was unusable and the model from an earlier fit is still in use
            unusable = getattr(state, "unusable_fit", None)
            out["unusable_refit"] = (
                {**unusable, "text": v4_shadow.describe_unusable_fit(unusable)} if isinstance(unusable, dict) else None
            )
            # Issue #1399: what the Debug tab needs to say it in words: when the archive starts, the modelled sensors'
            # friendly names, and the primary/shadow engine status (the chart payload's block, display only). Cosmetic,
            # so a failure here only drops these fields.
            try:
                out["prediction_engines"] = self.host.prediction_engines_payload()
                why, by_mode = v4_shadow.describe_grade(out)
                out["grade"] = {"why": why, "by_mode": by_mode}
                oldest = self.archive.oldest_slot()
                out["archive_since"] = (
                    datetime.fromtimestamp(oldest, tz=UTC).isoformat() if oldest is not None else None
                )
                ids = [s for s in out.get("sensors") or [] if s != "_ca"]
                out["sensor_names"] = {m["id"]: m["name"] for m in self.sensors_meta(ids)}
                # Issue #1432: which model the decisions read, and why, in words and the user's unit
                if isinstance(choice, Mapping):
                    c_ids = [s for s in (choice.get("primary"), choice.get("sleep")) if isinstance(s, str)]
                    c_names = {m["id"]: m["name"] for m in self.sensors_meta(c_ids)}
                    headline, why = v4_shadow.describe_node_choice(
                        choice, fmt_delta=lambda f: format_temp_delta(f, unit, 2), names=c_names
                    )
                    out["forecast_model"] = {
                        "model": choice.get("model"),
                        "reason": choice.get("reason"),
                        "text": headline + (f": {why}" if why else ""),
                    }
            except Exception:  # noqa: BLE001 - cosmetic
                _LOGGER.debug("model_summary names/archive start failed", exc_info=True)
            return out
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("model_summary failed", exc_info=True)
            return {"has_model": False, "confidence": "none", "error": True}
