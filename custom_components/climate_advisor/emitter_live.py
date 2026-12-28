"""Radiators and underfloor heating in the running zone (Issues #1775, #1956): heat that keeps coming after the stop.

Occupant view: a radiator stays warm long after the boiler stops, so the room keeps warming. For a zone whose
``heating_system`` is radiators or underfloor, Climate Advisor learns how slowly that heat arrives, stops the heating
ahead of bedtime, and (Radiant overshoot control, an alpha setting) ahead of the target. A forced-air zone runs and
stores nothing of this.

The pure halves: ``emitter_shadow`` / ``emitter_scores`` (fit, forecast, scores), ``emitter_runs`` (what one watched
stop teaches), ``emitter_archive`` (the files). The commands stay in the engine (``maybe_stop_heating_early``,
``overshoot_limit_check``): this part asks it to look every 5 minutes and gives it the model's numbers
(``EmitterAlphaHooks``).
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from time import monotonic as _monotonic
from time import perf_counter as _perf_counter
from typing import TYPE_CHECKING, Any, cast

from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import emitter_runs, emitter_scores, emitter_shadow, log_capture, prediction_engines, v4_shadow
from .automation import band_resolver_for
from .const import (
    CONF_HEATING_SYSTEM,
    DEFAULT_HEATING_SYSTEM,
    EMITTER_ENGINE_LABEL,
    ENGINE_EMITTER,
    HEATING_SYSTEM_UNDERFLOOR,
    V4_ARCHIVE_SAVE_MIN_INTERVAL_S,
    V4_FIT_RETRY_MIN_INTERVAL_S,
    V4_FIT_TRAIN_DAYS,
    V4_MASS_MAX_GAP_S,
    WORKER_TIMEOUT_EMITTER_FIT_S,
)
from .cycle_recorder import CycleRecorder
from .emitter_archive import EmitterArchive, EmitterModelStore
from .engine_inputs import decide
from .prediction_accuracy import build_chart_v4
from .temperature import FAHRENHEIT, UNIT_SYMBOL, display_delta
from .time_utils import restored_attempt_age, seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .chart_log import ChartStateLog
    from .coordinator import ClimateAdvisorCoordinator
    from .fireplace_live import FireplaceRuntime
    from .forecast_archive import ForecastArchive
    from .v4_archive import V4Archive

_LOGGER = logging.getLogger(__name__)


class EmitterHost(ZoneHost):
    """What only this part asks of its zone: the Standard model's (v4's) inputs, plan and fit order.

    The radiator / underfloor model predicts from exactly what v4 predicts from, so the two are scored on the same plan.
    These reads live here, not on ``ZoneHost``, so that no other part reaches v4 by accident.
    """

    # ---- which model runs ----

    def engine_running(self, engine_id: str) -> bool:
        """Whether this prediction engine is the primary or the comparison one."""
        return self._c.engine_running(engine_id)

    def primary_engine_id(self) -> str:
        return self._c.primary_engine_id()

    @property
    def settling(self) -> bool:
        """The zone settles after a restart (not logged, unlike ``starting_up``)."""
        return getattr(self._c, "_startup_coalesce_active", False) is True

    # ---- the fit ----

    @property
    def standard_model_busy(self) -> bool:
        """This zone's v4 fit or night replay runs: the emitter fit waits for its end."""
        return bool(self._c._v4_fit_running or getattr(self._c, "_v4_night_replay_running", False))

    def fit_lock(self) -> asyncio.Lock:
        """One model fit at a time in Home Assistant: every zone, v4 and radiator / underfloor alike."""
        return self._c._v4_fit_lock()

    def fit_nodes(self) -> dict[str, Any]:
        """Which sensor is the main room and which hours are the bedroom's, as v4's fit reads the chart log."""
        return self._c._v4_node_inputs()

    @property
    def chart_log(self) -> ChartStateLog:
        return self._c._chart_log

    @property
    def forecast_archive(self) -> ForecastArchive:
        return self._c._forecast_archive

    @property
    def standard_archive(self) -> V4Archive:
        """What v4 forecast 1/4/12/24 h ahead."""
        return self._c._v4_archive

    # ---- the forecast ----

    def live_row(self, now: datetime) -> dict[str, Any]:
        """The fields of a chart row from the live readings, without writing one."""
        return self._c._v4_live_row(now)

    def prediction_inputs(self, now: datetime, row: Mapping[str, Any], *, week: bool = False) -> dict[str, Any]:
        """Every input of v4's prediction for ``row``: readings, forecast, plan and windows."""
        return self._c._v4_cycle_kwargs(now, row, {}, self._c._v4_store, week=week)

    def override_hold(self) -> Any:
        """The occupant's change the thermostat holds now, for a forecast."""
        return self._c._v4_override_hold()

    def observed_inputs(self, inputs: Sequence[Any], hold: Any) -> list[Any]:
        """The plan steps as the thermostat will really follow them while automation is off."""
        return self._c._v4_observe_inputs(inputs, hold)

    def sleep_node(self, model: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
        """The bedroom sensor, bedtime and wake-up when the sensor is part of ``model``."""
        return self._c._v4_sleep_node(model)

    def live_sleep_loop(self, now: datetime, *, gated_steps: int) -> Any:
        return self._c._v4_live_sleep_loop(now, gated_steps=gated_steps)

    @property
    def plans_from_two_sources(self) -> bool:
        """A second thermostat's own model plans one of the modes (Issue #1546)."""
        return self._c._source_router() is not None

    async def planning_display_run(
        self, model: dict[str, Any], predictions: Any, run: Callable[..., Any], kwargs: Mapping[str, Any]
    ) -> Any:
        """The forecast to show: ``predictions``, or a run of the model that plans."""
        return await self._c._planning_display_run(model, predictions, run, kwargs)

    def hourly_until(self, now: datetime) -> str | None:
        """Where the real hourly weather forecast ends."""
        return self._c._v4_hourly_until(now)

    def chart_ca_swaps(
        self, raw_log: Sequence[dict[str, Any]], start: float, end: float, *, now: datetime, historical: bool
    ) -> Any:
        """When the chart's main line changed its sensor."""
        return self._c._chart_ca_swaps(raw_log, start, end, now=now, historical=historical)

    # ---- the house ----

    @property
    def fireplace(self) -> FireplaceRuntime | None:
        return getattr(self._c, "_fireplace", None)

    def coast_view(self) -> dict[str, Any] | None:
        """The setpoint adjustment that a stop ahead of the target or of bedtime has in force, None without one."""
        return el.coast_view_of(self._c)

    async def decide(self, method: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """Run an engine decision with the zone's facts (``engine_inputs.decide``)."""
        return await decide(self._c, method, *args)

    def push_entities(self) -> None:
        """The zone's entities follow now, without a planning cycle."""
        self._c.async_update_listeners()


class EmitterLive(ZonePart):
    """One zone's radiator / underfloor model, watched runs and early stops. Event loop only."""

    host: EmitterHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = EmitterHost(coordinator)
        # None until ``open_files``: a zone built without its files (tests, tools) has no model
        self.archive: EmitterArchive | None = None
        self.store: EmitterModelStore | None = None
        self.fit_running = False
        self._fit_task: asyncio.Task[Any] | None = None
        self._fit_pending: str | None = None
        self._last_fit_attempt: float | None = None
        self._last_archive_save: float | None = None
        self._cycle_failed_logged = False
        # The model's 24 h (or a week, while it is shown) for the Status chart and the plan, and the forecast made
        # this cycle before the decisions: v4's ``_v4_last_future`` / ``_v4_control_future`` for this model.
        self.last_future: dict[str, Any] | None = None
        self.control_future: dict[str, Any] | None = None
        self.run_recorder: CycleRecorder | None = None  # the run observer's own (Issue #1956)
        self._run_contexts: dict[str, dict[str, Any]] = {}
        self._last_setpoint_ts: float | None = None

    # ---- life cycle ----

    def open_files(self, config_dir: Path, entry_id: str) -> None:
        """This zone's files and the run observer. Nothing is read yet (``async_load``)."""
        # The objects exist for every zone but are only loaded, written and fitted while ``heating_system`` is
        # radiators or underfloor (``active``): a forced-air zone creates no file. load() is blocking.
        self.archive = EmitterArchive(config_dir, entry_id=entry_id)
        self.store = EmitterModelStore(config_dir, entry_id=entry_id)
        # Issue #1956: a second recorder, used only on a radiator / underfloor zone (``_obs_recorder``): heat runs with
        # a two-hour coast that a commanded stop keeps, for the run observer (``emitter_runs``). Fed beside the main
        # recorder, never instead of it (the main recorder and its cycles are unchanged). No effect on control.
        self.run_recorder = CycleRecorder(
            True, window_s=emitter_runs.EMITTER_OBS_WINDOW_S, keep_coast_after_setpoint=True
        )

    async def async_load(self) -> None:
        """Read the files; called while the zone's state is restored, after v4's."""
        if self.active() and self.archive is not None and self.store is not None:
            # Issue #1775: only a radiators / underfloor zone reads (or writes) the emitter files; loads never raise
            await self.host.executor_job(self.archive.load)
            await self.host.executor_job(self.store.load)
            self._restore_attempt_throttle()

    def cancel_fit(self) -> None:
        """Unload, with v4's fit: cancelling kills the worker process."""
        if self._fit_task is not None and not self._fit_task.done():
            self._fit_task.cancel()
        self._fit_task = None
        self.fit_running = False
        self._fit_pending = None

    @property
    def _files(self) -> EmitterModelStore:
        """The model store, for the callers that have asked ``active()``."""
        assert self.store is not None  # narrowing
        return self.store

    @property
    def model(self) -> dict[str, Any] | None:
        """The fitted model, or None before the first fit."""
        return getattr(self.store, "model", None)

    def active(self) -> bool:
        """True when this zone's ``heating_system`` is radiators or underfloor (no option stored: forced air)."""
        return prediction_engines.is_emitter_system(getattr(self.host, "config", None))

    # ---- the nightly fit ----
    #
    # Beside v4, on the same history. A failure here is caught and logged and never reaches v4 or the house.

    def start_fit(self, reason: str) -> bool:
        """Start one background emitter fit unless one is running or the zone is not a radiators / underfloor zone.

        The check-and-set of ``fit_running`` happens on the event loop, so two emitter fits never overlap; the
        fit itself waits for the domain-wide fit lock (one fit at a time across v4 and emitter fits, every zone)."""
        if self.host.closing:
            return False  # no worker is started once Home Assistant is stopping
        if not self.active() or self.store is None:
            return False
        if self.host.learning_fits_blocked():  # Issue #1545: paused / learning off: no emitter refit either
            _LOGGER.debug("emitter fit (%s): skipped, thermal learning is excluded", reason)
            return False
        if self.fit_running:
            _LOGGER.debug("emitter fit (%s): skipped, a fit is already running", reason)
            return False
        if self.host.standard_model_busy:
            # Never ahead of this zone's v4 work (it would take the shared FIFO lock first and delay v4 and the other
            # zones' fits): remembered, and started by the tail of the v4 fit / replay (``run_pending_fit``).
            self._fit_pending = reason
            _LOGGER.debug("emitter fit (%s): waits for this zone's v4 fit or replay to finish", reason)
            return False
        self.fit_running = True
        self._last_fit_attempt = _monotonic()
        coro = self._run_fit(reason)
        try:
            self._fit_task = self.host.spawn(coro, background=True)  # HA cancels it on unload
        except Exception:
            coro.close()
            self.fit_running = False
            raise
        return True

    def run_pending_fit(self) -> None:
        """The tail of a v4 fit or night replay: start the emitter fit that was waiting for it. Never raises."""
        reason = self._fit_pending
        if reason is None:
            return
        self._fit_pending = None
        try:
            self.start_fit(reason)  # waits again when the other v4 task (fit vs replay) is still running
        except Exception:  # noqa: BLE001 - the shadow model must never affect v4
            _LOGGER.warning("emitter fit (%s): could not start; v4 is unaffected", reason, exc_info=True)

    def _restore_attempt_throttle(self) -> None:
        """Seed the 6 h fit-retry throttle from the stored attempt stamp after a restart (as v4's): no refit at once."""
        raw = getattr(self.store, "fit_attempt_at", None)
        age_s = restored_attempt_age(raw, now=dt_util.now(), within_s=V4_FIT_RETRY_MIN_INTERVAL_S)
        if age_s is not None:
            self._last_fit_attempt = _monotonic() - age_s

    async def _run_fit(self, reason: str) -> None:
        """Fit off the event loop (a worker process) and store the model; on any failure the previous model is kept."""
        started = _monotonic()
        store = self._files
        try:
            with log_capture.zone_scope(self.host.zone_label):
                now = dt_util.now()
                store.fit_attempt_at = now.isoformat()  # before any work: a restart does not refit at once
                store.dirty = True
                await self.host.executor_job(store.save)
                node = self.host.fit_nodes()
                async with self.host.fit_lock():
                    model_dict, seconds, fit_line = await self.host.process_job(
                        "emitter_fit",
                        functools.partial(
                            emitter_shadow.fit_job_payload,
                            chart_entries=self.host.chart_log.raw_entries(),
                            snapshots_fn=self.host.forecast_archive.get_snapshots,
                            raw_snapshots_fn=self.host.forecast_archive.get_snapshots_raw,
                            chart_window_fn=self.host.chart_log.rows_between,
                            tz=cast(tzinfo, now.tzinfo),
                            now=now,
                            heating_system=str(self.host.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM)),
                            primary_aliases=node["aliases"],
                            sleep_window=node["sleep_window"],
                            train_days=V4_FIT_TRAIN_DAYS,
                        ),
                        WORKER_TIMEOUT_EMITTER_FIT_S,
                    )
                if self.host.unloaded:
                    return  # unloaded while fitting: drop the result
                previous = store.model
                usable_before = isinstance(previous, dict) and previous.get("confidence", "none") != "none"
                kept = usable_before and model_dict.get("confidence", "none") == "none"
                if not kept:  # an unusable refit is not evidence against the model in use (as v4's)
                    store.model = model_dict
                    store.mass_f = store.emitter_f = store.state_at = None  # the filters re-seed from the next reading
                store.last_fit = {
                    "at": now.isoformat(),
                    "reason": reason,
                    "seconds": round(seconds, 1),
                    "ok": True,
                    **({"unusable": True} if kept else {}),
                }
                store.last_fit_error = None
                store.dirty = True
                _LOGGER.info(
                    "emitter fit (%s): %s%s took %.1fs",
                    reason,
                    "kept the previous model; " if kept else "",
                    fit_line,
                    seconds,
                )
                await self.host.executor_job(store.save)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed shadow fit keeps the previous model; v4 and the house are unaffected
            store.last_fit = {
                "at": dt_util.now().isoformat(),
                "reason": reason,
                "seconds": round(_monotonic() - started, 1),
                "ok": False,
            }
            store.last_fit_error = "fit failed; see the log"
            store.dirty = True
            _LOGGER.warning(
                "emitter fit (%s) failed; keeping the previous model (v4 is unaffected)", reason, exc_info=True
            )
            if not self.host.unloaded:
                try:
                    await self.host.executor_job(store.save)
                except Exception:  # noqa: BLE001 - save() never raises; this only guards a closing executor
                    _LOGGER.debug("emitter fit: could not save the failure record", exc_info=True)
        finally:
            self.fit_running = False
            self._fit_task = None

    # ---- the forecast of every planning cycle ----

    async def shadow_cycle(self) -> None:
        """Per 30-minute cycle: predict 24 h with the emitter model, archive 1/4/12/24 h. Never raises into the cycle.

        Does nothing unless the zone's heating_system is radiators or underfloor."""
        if not self.active():
            return
        try:
            await self._shadow_cycle_impl()
            self._cycle_failed_logged = False
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the shadow model must never affect the cycle, v4 or the house
            if not self._cycle_failed_logged:
                self._cycle_failed_logged = True
                _LOGGER.warning("emitter shadow cycle failed (v4 and the house are unaffected)", exc_info=True)
            else:
                _LOGGER.debug("emitter shadow cycle failed again", exc_info=True)

    async def _shadow_cycle_impl(self) -> None:
        if self.host.unloaded:
            return
        store = self.store
        archive = self.archive
        if store is None or archive is None:
            return  # a partially built coordinator (tests via __new__, headless tools): the shadow is simply off
        model_dict = store.model
        if not isinstance(model_dict, dict) or model_dict.get("confidence", "none") == "none":
            # First fit once startup coalescing is over; a stored "none" model (too little history yet) is retried at
            # most every 6 h instead of waiting for the 03:15 refit, like v4's.
            self.last_future = None  # nothing usable to draw from
            if not self.host.settling and not self.fit_running:
                last = self._last_fit_attempt
                if last is None or _monotonic() - last >= V4_FIT_RETRY_MIN_INTERVAL_S:
                    self.start_fit("first" if not isinstance(model_dict, dict) else "retry")
            return
        started = _perf_counter()
        now = dt_util.now()
        row = self.host.chart_log.last_entry()  # the row this cycle just wrote: the fit trains on exactly these fields
        row_ts = dt_util.parse_datetime(row.get("ts", "")) if row else None
        if row is None or row.get("event") is not None or row_ts is None or abs(seconds_since(row_ts, now=now)) > 120:
            _LOGGER.debug("emitter shadow: no chart row for this cycle; skipped")
            return
        # The inputs v4's display cycle predicts from (same forecast, band, windows and hold), so the two are scored on
        # the same plan. 24 h is the longest look-ahead the archive keeps; while the model is the primary or the
        # comparison engine the display line runs as far as v4's does (a week, Issue #1483).
        shown = self.host.engine_running(ENGINE_EMITTER)
        cycle = self.host.prediction_inputs(now, row, week=shown)
        inputs = cycle["inputs"]
        hold = self.host.override_hold()
        if self.host.classification is not None:
            inputs = v4_shadow.with_armed_band(
                inputs,
                band_at=band_resolver_for(
                    self.host.classification,
                    self.host.config,
                    self.early_stop_until,
                    hold_at=self.host.hold_at(),
                    peak_at=self.host.peak_at,
                ),
                occupancy_mode=self.host.occupancy_mode,
                hold=hold,
            )
        inputs = self.host.observed_inputs(inputs, hold)
        # Issue #1553 / #1775 (phase 3): v4 emulates the bedroom-sensor loop only when the sleep sensor is a node of its
        # model (``_v4_sleep_node``); the radiator / underfloor model has the one ``_ca`` node and no such node, so the
        # same rule leaves it with the plain forecast. The hook stays so a model with a bedroom node can use it.
        sleep_time, wake_time = self._sleep_window(model_dict)
        held = sum(1 for i in inputs if hold is not None and hold.holds(i.ts))
        sleep_loop = self.host.live_sleep_loop(now, gated_steps=held) if sleep_time else None
        mass, emitter, steps = self._filter_state(now, store)
        run_kwargs: dict[str, Any] = {
            "model_dict": model_dict,
            "now": now,
            "tz": cast(tzinfo, now.tzinfo),
            "reading": cycle["readings"].get("_ca"),
            "mass_f": mass,
            "emitter_f": emitter,
            "steps": steps,
            "sample_fields": cycle["sample_fields"],
            "inputs": inputs,
            "outdoor_now_f": row.get("outdoor"),
            "forecast_now_f": row.get("pred_outdoor"),
            "hvac_action_now": cycle["hvac_action_now"],
            "run_elapsed_min": cycle["run_elapsed_min"],
            "step_min": v4_shadow.step_minutes(),
            "ca_sleep_time": sleep_time,
            "ca_wake_time": wake_time,
            "sleep_loop": sleep_loop,
        }
        predictions, new_mass, new_emitter = await self.host.executor_job(
            functools.partial(emitter_shadow.run_cycle, **run_kwargs)
        )
        # Issue #1546 (part 2): the filter states and the archive stay the main model's own; the planning source's
        # forecast (the chart, the "Next 24 hours" plan) is a second run from the same start, shown only.
        two = self.host.plans_from_two_sources
        shown_loop = self.host.live_sleep_loop(now, gated_steps=held) if sleep_time and two else None  # a fresh one
        shown = await self.host.planning_display_run(
            model_dict, predictions, emitter_shadow.run_cycle, {**run_kwargs, "sleep_loop": shown_loop}
        )
        if self.host.unloaded or store.model is not model_dict:
            return  # unloaded, or a refit replaced the model meanwhile: these filter states belong to the old one
        store.mass_f, store.emitter_f, store.state_at = new_mass, new_emitter, now.isoformat()
        store.dirty = True
        # What the Status chart and the "Next 24 hours" plan read while the model is the primary or comparison engine.
        self.last_future = (
            {"at": now.isoformat(), "predictions": shown, "hourly_until": self.host.hourly_until(now)}
            if predictions and inputs
            else None
        )
        added = archive.record(now, predictions, str(model_dict.get("primary") or "_ca")) if predictions else 0
        # The files are rewritten at most hourly (and once at shutdown); the scores are refreshed just before.
        mono = _monotonic()
        last_save = self._last_archive_save
        if (archive.dirty or store.dirty) and (last_save is None or mono - last_save >= V4_ARCHIVE_SAVE_MIN_INTERVAL_S):
            self._last_archive_save = mono
            await self._refresh_scores(now)
            if archive.dirty:
                await self.host.executor_job(archive.save)
            if store.dirty:
                await self.host.executor_job(store.save)
        _LOGGER.debug(
            "emitter shadow: predicted=%s inputs=%d archived=%d cost=%.1fms",
            bool(predictions),
            len(inputs),
            added,
            (_perf_counter() - started) * 1000.0,
        )

    def _filter_state(self, now: datetime, store: Any) -> tuple[float | None, float | None, int]:
        """``(mass_f, emitter_f, steps)`` to start from: the stored filter states and the 15-minute steps to
        advance them to ``now``, or ``(None, None, 1)`` to re-seed from the reading after a long gap (as v4's mass).

        Deliberately not shared with v4's inline mass-gap block in ``_v4_cycle_kwargs``: that one subtracts the two
        datetimes raw (wall-clock across a DST change), this one uses ``seconds_since`` (the exact elapsed time), so
        folding them together would change one engine's stepping around a clock change."""
        at = dt_util.parse_datetime(store.state_at) if store.state_at else None
        step_s = v4_shadow.step_minutes() * 60
        gap = seconds_since(at, now=now) if at is not None else None
        if store.mass_f is None or gap is None or gap < 0 or gap > V4_MASS_MAX_GAP_S:
            return None, None, 1
        return store.mass_f, store.emitter_f, max(1, round(gap / step_s))

    def stepper(self) -> Any:
        """The radiator / underfloor model's own ``HouseStepper`` whatever the primary engine (Issue #1956: the bedtime
        early stop with Radiant overshoot control on), or None without a usable fit."""
        return prediction_engines.emitter_stepper(self.host, self.host.config)

    def coast_now(self, reading_f: float, now: datetime) -> el.CoastView | None:
        """What the radiator / underfloor model expects if the heating stopped now (Issue #1956): the first peak and
        the minutes to it, from the stored filter states advanced to ``now`` with the heating minutes since. None
        without a usable model, with a time constant too small to matter, or a filter state older than an hour.
        Cheap (at most 24 model steps); never raises."""
        try:
            store = self.store
            model_dict = getattr(store, "model", None)
            if store is None or not isinstance(model_dict, dict) or model_dict.get("confidence", "none") == "none":
                return None
            at = dt_util.parse_datetime(store.state_at) if store.state_at else None
            if at is None or store.emitter_f is None:
                return None
            elapsed_min = seconds_since(at, now=now) / 60.0
            if elapsed_min < 0 or elapsed_min > 60.0:
                return None
            engine = self.host.engine
            on_min = min(elapsed_min, engine.heating_minutes_in_window(now, hours=max(elapsed_min, 1e-3) / 60.0))
            outdoor = self.host.outdoor_at(now)
            if outdoor is None:
                return None
            local = dt_util.as_local(now)
            coast = prediction_engines.emitter_coast_from_state(
                model_dict,
                reading_f=float(reading_f),
                mass_f=store.mass_f,
                emitter_f=float(store.emitter_f),
                elapsed_min=elapsed_min,
                on_min=on_min,
                outdoor_f=float(outdoor),
                hour=local.hour + local.minute / 60.0,
            )
            if coast is None:
                return None
            minutes, peak = coast
            return el.CoastView(peak_f=float(peak), coast_min=float(minutes), confidence=model_dict.get("confidence"))
        except Exception:  # noqa: BLE001 - no prediction: the limiter does not start
            _LOGGER.debug("emitter coast view failed", exc_info=True)
            return None

    def _sleep_window(self, model_dict: Mapping[str, Any]) -> tuple[str | None, str | None]:
        """``(sleep_time, wake_time)`` when the sleep sensor is a node of the model, else ``(None, None)``: v4's
        own rule (``_v4_sleep_node``). The radiator / underfloor model has only the ``_ca`` node, so today this is
        always ``(None, None)`` and its forecast carries no bedroom-loop emulation."""
        _node, sleep_time, wake_time = self.host.sleep_node(model_dict)
        return sleep_time, wake_time

    async def control_cycle(self) -> None:
        """Before the decisions: predict 24 h with the radiator / underfloor model from the live readings, as
        ``_v4_control_cycle`` does for v4 (Issue #1775, phase 3). Same baseline (the house's own drift, no thermostat
        acting), same inputs, same freshness rule; writes no filter state, archive or chart extras (the post-chart cycle
        owns those). A failure leaves ``control_future`` unset: the decisions use the schedule estimate."""
        self.control_future = None
        store = self.store
        model_dict = store.model if store is not None else None
        if not self.active() or not isinstance(model_dict, dict) or model_dict.get("confidence", "none") == "none":
            return
        started = _perf_counter()
        try:
            now = dt_util.now()
            cycle = self.host.prediction_inputs(now, self.host.live_row(now))
            mass, emitter, steps = self._filter_state(now, store)
            predictions, _mass, _emitter = await self.host.executor_job(
                functools.partial(
                    emitter_shadow.run_cycle,
                    model_dict=model_dict,
                    now=now,
                    tz=cycle["tz"],
                    reading=cycle["readings"].get("_ca"),
                    mass_f=mass,
                    emitter_f=emitter,
                    steps=steps,
                    sample_fields=cycle["sample_fields"],
                    inputs=cycle["inputs"],
                    outdoor_now_f=cycle["outdoor_now_f"],
                    forecast_now_f=cycle["forecast_now_f"],
                    hvac_action_now=cycle["hvac_action_now"],
                    run_elapsed_min=cycle["run_elapsed_min"],
                    step_min=v4_shadow.step_minutes(),
                    baseline=True,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the decisions use the schedule estimate for this cycle
            _LOGGER.warning(
                "radiator / underfloor model prediction for the decisions failed; using the schedule estimate",
                exc_info=True,
            )
            return
        if self.host.unloaded or not predictions or not cycle["inputs"]:
            return
        self.control_future = {"at": now.isoformat(), "predictions": predictions}
        _LOGGER.debug(
            "emitter control prediction: %d points, cost=%.1fms",
            len(next(iter(predictions.values()), [])),
            (_perf_counter() - started) * 1000.0,
        )

    # ---- files and what is shown ----

    async def _refresh_scores(self, now: datetime) -> None:
        """Recompute the running scores in the executor and keep them in the model file. Never raises."""
        try:
            v4_archive = self.host.standard_archive  # empty when v4 does not run: its numbers are then simply absent
            assert self.archive is not None  # narrowing
            scores = await self.host.executor_job(
                functools.partial(
                    emitter_scores.compute_scores,
                    now=now,
                    chart_rows=self.host.chart_log.raw_entries(),
                    emitter_archive=self.archive,
                    v4_archive=v4_archive,
                )
            )
            self._files.scores = scores
            self._files.dirty = True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the previous scores stay; scoring is information only
            _LOGGER.debug("emitter scores: could not be computed this time", exc_info=True)

    async def flush(self) -> None:
        """Write the emitter archive and model file once more on unload if they changed. Never raises."""
        try:
            if not self.active():
                return
            archive = self.archive
            store = self.store
            if archive is not None and archive.dirty:
                await self.host.executor_job(archive.save)
            if store is not None and store.dirty:
                await self.host.executor_job(store.save)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - shutdown must continue
            _LOGGER.warning("emitter shadow: could not flush on shutdown", exc_info=True)

    def model_summary(self) -> dict[str, Any] | None:
        """Debug view of the emitter model in shadow, or ``None`` when this zone is not radiators / underfloor.

        Errors are shown in the user's unit. Never raises (a bad stored model reads as no model)."""
        if not self.active():
            return None
        try:
            unit = self.host.config.get("temp_unit", "fahrenheit")
            store = self._files
            out = emitter_shadow.model_summary(store.model)
            # "(shadow)" only while it is not the engine in charge: as the primary it is the model, not a shadow of it
            out["primary"] = self.host.primary_engine_id() == ENGINE_EMITTER
            out["label"] = EMITTER_ENGINE_LABEL if out["primary"] else emitter_shadow.SHADOW_LABEL
            out["heating_system"] = self.host.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM)
            out["unit"] = UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT])
            out["fit_running"] = self.fit_running
            out["last_fit"] = dict(store.last_fit or {})
            out["last_fit_error"] = store.last_fit_error
            assert self.archive is not None  # narrowing
            out["archive_slots"] = self.archive.slot_count()
            out["scores"] = emitter_shadow.display_scores(store.scores, lambda f: display_delta(f, unit, 2))
            out["observed"] = self.runs_view()  # Issue #1956: watched runs and what was learned
            return out
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("model_summary failed", exc_info=True)
            return {"has_model": False, "confidence": "none", "error": True, "label": emitter_shadow.SHADOW_LABEL}

    def chart_series(
        self,
        *,
        now: datetime,
        start: float,
        end: float,
        range_str: str,
        unit: str,
        historical: bool,
        raw_log: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        """The ``emitter`` block of ``get_chart_data()`` (Issue #1775, phase 3): the v4 block's shape for the radiator /
        underfloor model's one line (``_ca``), drawn while it is the primary or comparison engine. Runs in the
        chart-data executor job. DISPLAY ONLY; never raises (a failure reads as "not ready")."""
        off: dict[str, Any] = {"ready": False, "reason": "not_running", "leads": [], "sensors": []}
        try:
            store = self.store
            archive = self.archive
            if store is None or archive is None or not self.host.engine_running(ENGINE_EMITTER):
                return off
            return build_chart_v4(
                now=now,
                start=start,
                end=end,
                range_str=range_str,
                unit=unit,
                historical=historical,
                archive=archive,
                backtest=None,
                model=emitter_shadow.model_summary(store.model),
                last_future=self.last_future,
                sensor_ids=[],
                ca_swaps=self.host.chart_ca_swaps(raw_log, start, end, now=now, historical=historical),
            )
        except Exception:  # noqa: BLE001 - display only; a failure must never break chart_data
            _LOGGER.debug("emitter chart series failed", exc_info=True)
            return {**off, "reason": "error"}

    # ---- watched runs (Issue #1956) ----
    #
    # Every radiator / underfloor heating stop is watched and the overshoot learned. Observation only: nothing here
    # changes what the house does. The alpha actions read the two learned numbers (``overshoot_k`` /
    # ``early_stop_fraction``) and say they stopped the heating with ``record_ca_stop``. Records and the learned numbers
    # live in the emitter model file (``EmitterModelStore``), which the forecast cycle saves at most hourly and the
    # unload flush once more.

    def record_ca_stop(
        self,
        t: datetime | float,
        reason: str,
        *,
        drop_at: datetime | float | None = None,
        predicted_at_drop_f: float | None = None,
    ) -> None:
        """Climate Advisor stopped the heating itself (``"ca_early_stop"`` / ``"ca_limiter"``): forwarded to
        ``AutomationEngine.record_ca_stop`` (writers in the engine call that directly). Never raises."""
        engine = getattr(self.host, "engine", None)
        fn = getattr(engine, "record_ca_stop", None)
        if not callable(fn):
            return
        try:
            fn(t, reason, drop_at=drop_at, predicted_at_drop_f=predicted_at_drop_f)
        except Exception:  # noqa: BLE001 - a record must never break a writer
            _LOGGER.debug("record_ca_stop failed", exc_info=True)

    def overshoot_k(self) -> float:
        """The learned overshoot correction for the overshoot limiter: the factor on the model's predicted rise after a
        stop. 1.0 until 5 clean runs were learned against a model like the current one, then 0.5-1.5; 1.0 on a
        forced-air zone or on any doubt. Never raises."""
        try:
            store = self.store
            if store is None or not self.active():
                return 1.0
            return emitter_runs.overshoot_k(store.overshoot, store.model)
        except Exception:  # noqa: BLE001
            return 1.0

    def early_stop_fraction(self) -> float:
        """The share of the expected coast a bedtime early stop uses: 0.75, or 0.5 once 5 early stops were measured and
        the room at the drop missed the model's expectation by more than 0.25 F on average. Never raises."""
        try:
            store = self.store
            if store is None or not self.active():
                return emitter_runs.EARLY_FRACTION
            return emitter_runs.early_stop_fraction(store.early_stop)
        except Exception:  # noqa: BLE001
            return emitter_runs.EARLY_FRACTION

    def _obs_recorder(self) -> CycleRecorder | None:
        """The run observer's recorder while this zone is radiators / underfloor and learning records cycles."""
        rec = self.run_recorder
        if rec is None or self.store is None:
            return None
        try:
            return rec if self.active() and self.host.cycles.enabled() else None
        except Exception:  # noqa: BLE001
            return None

    def observe(self, method: str, *args: Any, **kwargs: Any) -> None:
        """Feed one event to the observer's recorder (same events as the main one). Never raises."""
        rec = self._obs_recorder()
        if rec is None:
            return
        try:
            self._collect_runs(getattr(rec, method)(*args, **kwargs))
        except Exception:  # noqa: BLE001 - the observer must never break the main recorder or a listener
            _LOGGER.debug("emitter run observer: %s failed", method, exc_info=True)

    def _new_context(self) -> dict[str, Any]:
        return {
            "fireplace": False,
            "occupancy": getattr(self.host, "occupancy_mode", None),
            "occupancy_changed": False,
            "manual": False,
            "defrost": False,
        }

    def run_started(self, on_args: tuple[Any, ...]) -> None:
        """A run started: feed it and open its context (heat runs only). Never raises."""
        rec = self._obs_recorder()
        if rec is None:
            return
        try:
            self._collect_runs(rec.on_edge(*on_args))
            c = rec.open_cycle("heat")
            if on_args[1] == "heat" and c is not None and c.get("t_off") is None:
                ctx = self._run_contexts.setdefault(str(c["id"]), self._new_context())
                self._note_context(ctx, None, coasting=False)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("emitter run observer: on edge failed", exc_info=True)

    def setpoint_changed(self, ts: float, old_state: Any, new_state: Any, sp_dir: str | None) -> None:
        """A setpoint change for the observer's own open cycles (the coast can outlive the main recorder's). The
        humid-overcool echo is not a change, as for the main recorder. Never raises."""
        rec = self._obs_recorder()
        if rec is None:
            return
        try:
            modes = set(rec.open_modes) | ({sp_dir} if sp_dir else set())
            changed = any(
                self.host.thermostat_setpoint(old_state, m) != self.host.thermostat_setpoint(new_state, m)
                for m in sorted(modes)
            )
            if not changed or self.host.cycles.overcool_echo(new_state):
                return
            self._last_setpoint_ts = ts
            self._collect_runs(rec.setpoint_change(ts, self.host.thermostat_setpoint(new_state, sp_dir or "heat")))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("emitter run observer: setpoint change failed", exc_info=True)

    def run_stopped(self, ts: float, old_state: Any, new_state: Any) -> None:
        """A run stopped: feed the edge, then note why it stopped and what the model expects of the coast (the filter
        state is the shadow cycle's, carried to the stop). Never raises."""
        rec = self._obs_recorder()
        if rec is None:
            return
        try:
            before = rec.open_cycle("heat")
            running_id = before.get("id") if before is not None and before.get("t_off") is None else None
            self._collect_runs(rec.off_edge(ts, self.host.cycles.indoor_f()))
            c = rec.open_cycle("heat")
            if running_id is None or c is None or c.get("id") != running_id or c.get("t_off") is None:
                return
            ctx = self._run_contexts.setdefault(str(running_id), self._new_context())
            engine = getattr(self.host, "engine", None)
            mark_fn = getattr(engine, "ca_stop_mark", None)
            mark = mark_fn() if callable(mark_fn) else None
            mark = mark if isinstance(mark, dict) else None
            sp_times = [v for v in (c.get("stop_sp"), self._last_setpoint_ts) if isinstance(v, int | float)]
            reason = emitter_runs.classify_stop(
                t_off=ts,
                ca_mark=mark,
                mode_changed=str(getattr(old_state, "state", "")) != str(getattr(new_state, "state", "")),
                last_setpoint_ts=max(sp_times) if sp_times else None,
            )
            level = emitter_runs.stop_level(c.get("samples") or [], ts)
            store = self._files
            at = dt_util.parse_datetime(store.state_at) if isinstance(store.state_at, str) else None
            local = dt_util.as_local(dt_util.now())
            outdoor = self.host.outdoor_temp
            pred = (
                emitter_runs.predict_coast(
                    store.model,
                    emitter_f=store.emitter_f,
                    mass_f=store.mass_f,
                    state_at_ts=at.timestamp() if at is not None else None,
                    t_on=float(c["t_on"]),
                    t_off=ts,
                    level=level,
                    outdoor_f=outdoor if isinstance(outdoor, int | float) else None,
                    hour=local.hour + local.minute / 60.0,
                )
                if level is not None
                else None
            )
            ctx.update(
                {
                    "stop_reason": reason,
                    "sp_after": self.host.thermostat_setpoint(new_state, "heat"),
                    "pred": pred,
                    "outdoor_f": outdoor if isinstance(outdoor, int | float) else None,
                    "ca": mark if reason in emitter_runs.CA_STOP_REASONS else None,
                }
            )
            if reason == emitter_runs.STOP_CA_EARLY and mark is not None and mark.get("drop_at") is not None:
                ctx["drop"] = {"at": mark.get("drop_at"), "pred_f": mark.get("pred_f")}
            _LOGGER.debug(
                "emitter run observer: heating stopped reason=%s level=%s predicted_rise=%s coast_min=%s",
                reason,
                None if level is None else round(level, 2),
                None if pred is None else pred.get("rise_f"),
                None if pred is None else pred.get("coast_min"),
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("emitter run observer: off edge failed", exc_info=True)

    def note(self, climate_state: Any = None) -> None:
        """Note what happened during the open heat run or its coast (fireplace, occupancy, an occupant's change,
        defrost) on its context. Called from the 5-minute tick and every thermostat event. Never raises."""
        rec = self._obs_recorder()
        if rec is None:
            return
        try:
            c = rec.open_cycle("heat")
            if c is None:
                return
            ctx = self._run_contexts.get(str(c.get("id")))
            if ctx is not None:
                self._note_context(ctx, climate_state, coasting=c.get("t_off") is not None)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("emitter run observer: note failed", exc_info=True)

    def _note_context(self, ctx: dict[str, Any], climate_state: Any, *, coasting: bool) -> None:
        fireplace = self.host.fireplace
        if fireplace is not None and (getattr(fireplace, "active", False) is True or fireplace.off_at is not None):
            ctx["fireplace"] = True
        if getattr(self.host, "occupancy_mode", None) != ctx.get("occupancy"):
            ctx["occupancy_changed"] = True
        engine = getattr(self.host, "engine", None)
        if (
            coasting
            and engine is not None
            and (
                getattr(engine, "_manual_override_active", False) is True
                or getattr(engine, "_override_confirm_pending", False) is True
            )
        ):
            ctx["manual"] = True
        attrs = getattr(climate_state, "attributes", None)
        if isinstance(attrs, Mapping) and str(attrs.get("hvac_action", "")).lower() == "defrosting":
            ctx["defrost"] = True

    def _collect_runs(self, closed: list[dict[str, Any]] | None) -> None:
        """Turn each closed heat run of the observer's recorder into a record, learn from it, keep it. Never raises.

        Cheap (a few hundred minute steps over prefix sums), so it runs on the event loop; the file is written by
        the existing hourly / unload saves."""
        if not closed:
            return
        store = self.store
        for cyc in closed:
            ctx = self._run_contexts.pop(str(cyc.get("id")), None)
            if store is None or cyc.get("mode") != "heat" or cyc.get("t_off") is None:
                continue
            try:
                prev = store.runs[-1].get("t_stop") if store.runs else None
                run = emitter_runs.build_run(cyc, ctx, prev_t_stop=prev)
                if run is None:
                    continue
                k_before = self.overshoot_k()
                frac_before = self.early_stop_fraction()
                system = self.host.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM)
                underfloor = system == HEATING_SYSTEM_UNDERFLOOR
                store.overshoot = emitter_runs.learn_overshoot(store.overshoot, run, underfloor=underfloor)
                store.early_stop = emitter_runs.learn_early_stop(store.early_stop, run)
                store.add_run(run, dt_util.now().timestamp())
                _LOGGER.debug(
                    "emitter run observed: label=%s reasons=%s stop=%s rise=%s predicted=%s overshoot=%s end=%s",
                    run["label"],
                    ",".join(run["reasons"]) or "-",
                    run["stop_reason"],
                    run["rise_f"],
                    (run.get("pred") or {}).get("rise_f"),
                    run["overshoot_f"],
                    run["window_end"],
                )
                k_after = self.overshoot_k()
                frac_after = self.early_stop_fraction()
                if abs(k_after - k_before) >= 0.05 or (k_before == 1.0) != (k_after == 1.0):
                    _LOGGER.info("Radiator overshoot correction updated: k=%.2f (was %.2f)", k_after, k_before)
                if frac_after != frac_before:
                    _LOGGER.info(
                        "Bedtime early stop fraction changed: %.2f (was %.2f, mean drop miss %s F)",
                        frac_after,
                        frac_before,
                        (store.early_stop or {}).get("ewma_abs_f"),
                    )
            except Exception:  # noqa: BLE001 - observation must never break the recorder or a listener
                _LOGGER.debug("emitter run observer: could not build a run record", exc_info=True)
        rec = self.run_recorder
        if len(self._run_contexts) > 8 and rec is not None:  # contexts of cycles closed elsewhere (a gap)
            open_ids = {str(c.get("id")) for m in ("heat", "cool") if (c := rec.open_cycle(m)) is not None}
            self._run_contexts = {k: v for k, v in self._run_contexts.items() if k in open_ids}

    def runs_view(self) -> dict[str, Any] | None:
        """Watched runs and the learned numbers in the user's unit (Debug tab, assistant), or None when this zone is
        not radiators / underfloor. Never raises."""
        if not self.active():
            return None
        try:
            store = self._files
            unit = self.host.config.get("temp_unit", "fahrenheit")
            raw = emitter_runs.summary(store.runs, store.overshoot, store.early_stop, store.model)

            def conv(key: str) -> float | None:
                v = raw.get(key)
                return display_delta(v, unit, 2) if isinstance(v, int | float) else None

            return {
                "runs": raw.get("runs", 0),
                "clean_runs": raw.get("clean_runs", 0),
                "mean_overshoot": conv("mean_overshoot_f"),
                "mean_rise": conv("mean_rise_f"),
                "mean_time_to_peak_min": raw.get("mean_time_to_peak_min"),
                "overshoot_k": raw.get("overshoot_k", 1.0),
                "overshoot_k_learned": raw.get("overshoot_k_learned") is True,
                "overshoot_runs_used": raw.get("overshoot_runs_used", 0),
                "overshoot_min_runs": emitter_runs.K_MIN_RUNS,
                "early_stop_fraction": raw.get("early_stop_fraction", emitter_runs.EARLY_FRACTION),
                "early_stop_events": raw.get("early_stop_events", 0),
                "early_stop_resid": conv("early_stop_resid_f"),
                "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
            }
        except Exception:  # noqa: BLE001 - a debug field must never break the payload
            _LOGGER.debug("runs_view failed", exc_info=True)
            return None

    def observation_diagnostics(self) -> dict[str, Any] | None:
        """The diagnostics block (degrees F): the learned numbers and the last 50 run records; None on a forced-air
        zone. Never raises."""
        if not self.active():
            return None
        try:
            store = self._files
            out = emitter_runs.summary(store.runs, store.overshoot, store.early_stop, store.model)
            out.pop("last_run", None)
            out["overshoot_state"] = store.overshoot
            out["early_stop_state"] = store.early_stop
            out["recent_runs"] = [dict(r) for r in store.runs[-50:]]
            return out
        except Exception:  # noqa: BLE001
            return None

    # ---- stopping the heat ahead (Issues #1775, #1956) ----

    def early_stop_until(self) -> datetime | None:
        """The bedtime an early stop (phase 4b) is armed until, or None when none is in force."""
        engine = getattr(self.host, "engine", None)
        try:
            if engine is not None and engine.stop_early_active(dt_util.now()) is True:
                until = getattr(engine, "_stop_early_until", None)
                return until if isinstance(until, datetime) else None
        except Exception:  # noqa: BLE001 - a plan read must never fail on this
            return None
        return None

    async def check_early_stop(self) -> None:
        """Start the bedtime setback ahead of bedtime on the same 5-minute check (Issue #1775, phase 4b).

        A radiator / underfloor home keeps warming after the heating stops, so the engine arms the sleep band that many
        minutes before ``sleep_time`` (``AutomationEngine.maybe_stop_heating_early``). No other timer: this is a cheap
        no-op everywhere but the last 90 minutes before bedtime on a zone whose primary is the emitter model; the
        bedtime trigger itself is unchanged and finds the band already armed."""
        try:
            engine = getattr(self.host, "engine", None)  # getattr: tests build coordinators via __new__
            if engine is None or getattr(self.host, "classification", None) is None:
                return
            if self.host.starting_up("stop-early check"):
                return
            before = self.host.coast_view()
            await self.host.decide(engine.maybe_stop_heating_early, dt_util.now(), self.host.outdoor_at)
            if self.host.coast_view() != before:
                self.host.push_entities()  # Issue #1956: the thresholds and Target Temperature follow at once
        except Exception:  # noqa: BLE001 - an early stop is an optimisation: bedtime applies the setback regardless
            _LOGGER.debug("stop-early check failed", exc_info=True)

    async def check_overshoot_limit(self) -> None:
        """Radiant overshoot control (alpha, Issue #1956) on the same 5-minute check: the engine's overshoot limiter
        (``AutomationEngine.overshoot_limit_check``). A cheap no-op unless the setting is on or a limit is in force."""
        try:
            engine = getattr(self.host, "engine", None)  # getattr: tests build coordinators via __new__
            if engine is None or getattr(self.host, "classification", None) is None:
                return
            if self.host.starting_up("overshoot limit check"):
                return
            before = self.host.coast_view()
            await self.host.decide(engine.overshoot_limit_check)
            if self.host.coast_view() != before:
                self.host.push_entities()  # the thresholds, Target Temperature and group demand follow at once
        except Exception:  # noqa: BLE001 - the limiter is an optimisation: the thermostat holds the target regardless
            _LOGGER.debug("overshoot limit check failed", exc_info=True)
