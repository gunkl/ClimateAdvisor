"""Each heat source learned on its own, and which one the plans follow (Issue #1546, part 2).

Occupant view: the house is learned once (heat loss, sun, the building's thermal mass: the main source's models,
unchanged) and each source's own response on top (the second source's own v4 or radiator / underfloor model, fitted on
the history when it ran alone). Pre-heat, the early turn-down before bedtime, the time-of-use pre-heat and the chart's
prediction use the source in use for each job; with Both the slower one until enough time with both running has been
seen (``source_learning.BOTH_MIN_RUNS`` / ``BOTH_MIN_HOURS``). A source that has not learned a mode yet plans that mode
on the "still learning" defaults, as a new home does. One thermostat: none of this.

``source_learning`` does the arithmetic and ``source_learning_store`` keeps the file; ``heat_sources_live`` decides
which source has the job.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from time import monotonic as _monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import log_capture, v4_shadow
from . import source_learning as srcl
from .const import (
    CONF_HEATING_SYSTEM,
    CONF_SECOND_HEATING_SYSTEM,
    DEFAULT_HEATING_SYSTEM,
    EMITTER_HEATING_SYSTEMS,
    V4_FIT_RETRY_MIN_INTERVAL_S,
    V4_FIT_TRAIN_DAYS,
    WORKER_TIMEOUT_EMITTER_FIT_S,
    WORKER_TIMEOUT_V4_FIT_S,
)
from .source_learning_store import SourceLearningStore
from .source_router import SourceRouter
from .temperature import display_delta
from .time_utils import restored_attempt_age
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class SourceLearningLive(ZonePart):
    """When each of a zone's two sources ran, the second one's own model, and the source each mode is planned from.

    Its data has a file of its own, so it does not use the saved state's steps: the coordinator loads it with the other
    models (``async_load``), runs it once per cycle after the main model's work (``async_cycle``) and writes it on
    unload with theirs (``async_flush``)."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        # The second heat source's own models and when each source ran. Loaded, written and fitted only for a zone with
        # a second thermostat (``_active_store``): a one-thermostat zone creates no file. Reading it blocks
        # (``async_load``).
        config_dir = getattr(getattr(getattr(self.host, "hass", None), "config", None), "config_dir", None)
        self.store: SourceLearningStore | None = (
            SourceLearningStore(Path(config_dir), entry_id=getattr(self.host, "entry_id", ""))
            if isinstance(config_dir, str)
            else None
        )
        self._fit_running = False
        self._fit_task: asyncio.Task[Any] | None = None
        self._last_fit_attempt: float | None = None
        self._last_save: float | None = None
        self._planning_logged: dict[str, tuple[str | None, str]] = {}

    def second_running(self) -> bool:
        """True while the second source's heat is in the room (the main source's learning mask, Issue #1546).

        The main thermostat's learning describes the main source alone, so it is masked while:

        * the second thermostat runs, whatever the selection (Second, Both, a failover, cooling routed to it, or a
          change by hand);
        * a radiator / underfloor second source still gives off the heat it stored after it stopped (part 2: its
          after-heat, ``source_learning.after_heat_s``), so that heat is credited to it, not to the main source.

        Each source's own ``hvac_action`` decides; one that reports neither heating nor idle (``auto`` or nothing,
        #1756) is credited by the mode it was last left in: the last mode Climate Advisor sent it, the mode the user
        set by hand, else (after a restart) the mode it shows. The main thermostat running on its own (also switched
        on by hand while Second is selected) is the main source's own heat: since part 2 it teaches the main source
        and is masked out of the second source's learning instead (``source_learning.source_view``).
        """
        router = self.host.sources.router
        if router is None:
            return False
        if self.host.sources.is_running(router, router.second):
            return True
        store = self._active_store()
        if store is None:
            return False
        now_ts = dt_util.now().timestamp()
        return srcl.after_heat_present(store.runs, srcl.SOURCE_SECOND, now_ts, self._tails()[srcl.SOURCE_SECOND])

    def _active_store(self) -> SourceLearningStore | None:
        """The per-source learning store while the zone has a second thermostat (None: one thermostat)."""
        if self.host.sources.second_entity is None:
            return None
        return self.store

    def _model_kind(self) -> str:
        """The model the second source learns: the radiator / underfloor model for radiators or underfloor (its
        after-heat), else v4."""
        system = (getattr(self.host, "config", None) or {}).get(CONF_SECOND_HEATING_SYSTEM)
        return "emitter" if system in EMITTER_HEATING_SYSTEMS else "v4"

    def _model(self) -> dict[str, Any] | None:
        """The second source's stored model (None: not fitted yet, or learned for another thermostat)."""
        src_store = self._active_store()
        if src_store is None or src_store.second_entity != self.host.sources.second_entity:
            return None
        model = src_store.models.get(self._model_kind())
        return model if isinstance(model, dict) else None

    def _tails(self) -> dict[str, float]:
        """Seconds of after-heat credited to each source after it stops (radiators / underfloor; 0 for forced air)."""
        config = getattr(self.host, "config", None) or {}
        main_model = self.host.main_emitter_model()
        return {
            srcl.SOURCE_MAIN: srcl.after_heat_s(
                str(config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM)), srcl.model_tau_e(main_model)
            ),
            srcl.SOURCE_SECOND: srcl.after_heat_s(
                config.get(CONF_SECOND_HEATING_SYSTEM), srcl.model_tau_e(self._model())
            ),
        }

    def _run_mode(self, router: SourceRouter, entity: str) -> str | None:
        """``heat`` / ``cool`` while ``entity`` runs (credited as the learning mask credits it), else None."""
        if not self.host.sources.is_running(router, entity):
            return None
        state = self.host.hass.states.get(entity)
        action = str(state.attributes.get("hvac_action", "") or "").lower() if state is not None else ""
        if action in ("heating", "cooling"):
            return "heat" if action == "heating" else "cool"
        last = router.credited_mode(entity, state.state if state else None)
        if last in srcl.MODES:
            return str(last)
        return router.job if router.job in srcl.MODES else None

    def observe(self, now: datetime, *, tick: bool = True) -> None:
        """Record which source runs now (the 5-minute tick and every thermostat change). Never raises.

        The stored runs are pruned when a run started or ended, and on the tick (``tick``), not on every thermostat
        state change (security review N2: a chatty thermostat must not rebuild the run lists each time)."""
        try:
            router = self.host.sources.router
            src_store = self._active_store()
            if router is None or src_store is None:
                return
            if src_store.second_entity != router.second and src_store.adopt_second(router.second, now.timestamp()):
                _LOGGER.info(
                    "Heat sources: the second thermostat is now %s; its own models learn afresh", router.second
                )
            running = {
                srcl.SOURCE_MAIN: self._run_mode(router, router.main),
                srcl.SOURCE_SECOND: self._run_mode(router, router.second),
            }
            changed = src_store.runs.observe(now.timestamp(), running)
            if changed:
                src_store.dirty = True
                _LOGGER.debug(
                    "Heat sources: running now main=%s second=%s (zone=%s)",
                    running[srcl.SOURCE_MAIN],
                    running[srcl.SOURCE_SECOND],
                    self.host.log_id,
                )
            if changed or tick:
                src_store.runs.prune(now.timestamp())
        except Exception:  # noqa: BLE001 - attribution must never break a listener or the tick
            _LOGGER.debug("Heat sources: run attribution failed", exc_info=True)

    async def async_load(self) -> None:
        """Load the per-source store at setup (a two-thermostat zone only). Never raises."""
        try:
            src_store = self._active_store()
            second = self.host.sources.second_entity
            if src_store is None or second is None:
                return
            await self.host.executor_job(src_store.load)
            if src_store.adopt_second(second, dt_util.now().timestamp()):
                _LOGGER.info("Heat sources: the second thermostat is now %s; its own models learn afresh", second)
            age_s = restored_attempt_age(
                src_store.fit_attempt_at, now=dt_util.now(), within_s=V4_FIT_RETRY_MIN_INTERVAL_S
            )
            if age_s is not None:
                self._last_fit_attempt = _monotonic() - age_s
        except Exception:  # noqa: BLE001 - a broken store means "nothing learned yet"
            _LOGGER.warning("Heat sources: could not load the per-source learning", exc_info=True)

    async def async_flush(self) -> None:
        """Write the per-source store once more on unload (its last observation closes an open run). Never raises."""
        try:
            src_store = self._active_store()
            if src_store is not None:
                self.observe(dt_util.now())
                await self.host.executor_job(src_store.write, src_store.snapshot())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - shutdown must continue
            _LOGGER.warning("Heat sources: could not save the per-source learning on shutdown", exc_info=True)

    async def async_cycle(self) -> None:
        """Per 30-minute cycle: the second source's first fit / retry, the planning log line, a throttled save."""
        try:
            src_store = self._active_store()
            if src_store is None:
                return
            model = self._model()
            usable = isinstance(model, dict) and model.get("confidence", "none") != "none"
            if not usable and self.host.settling is not True:
                last = self._last_fit_attempt
                if last is None or _monotonic() - last >= V4_FIT_RETRY_MIN_INTERVAL_S:
                    self.start_fit("first" if model is None else "retry")
            self.note_planning()
            last_save = self._last_save
            if src_store.dirty or last_save is None or _monotonic() - last_save >= 1800.0:
                self._last_save = _monotonic()
                await self.host.executor_job(src_store.write, src_store.snapshot())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never crash the cycle
            _LOGGER.debug("Heat sources: per-source learning cycle failed", exc_info=True)

    def _served_modes(self) -> list[str] | None:
        """The modes the second thermostat reports (the v4 fit's confidence gates); None: both, or unknown."""
        router = self.host.sources.router
        if router is None:
            return None
        view = self.host.engine._source_views(router).get(router.second)
        if view is None or not view.hvac_modes or not view.available:
            # unknown while the thermostat is unavailable: keep the modes the stored model was fitted on (as the main
            # source's ``V4Live._equipment_modes``), so a heat-only second source does not fall to "low" for a night
            model = self._model()
            fit = model.get("fit") if isinstance(model, dict) else None
            stored = fit.get("served_modes") if isinstance(fit, dict) else None
            if isinstance(stored, list) and len(stored) == 1 and stored[0] in srcl.MODES:
                return [str(stored[0])]
            return None
        modes = [m for m in srcl.MODES if view.can_do(m)]
        return modes if len(modes) == 1 else None

    def start_fit(self, reason: str) -> bool:
        """Start one background fit of the second source's model unless one runs. True when started."""
        if self.host.latched:
            return False
        if self._active_store() is None:
            return False
        if self.host.learning_fits_blocked():
            _LOGGER.debug("second source fit (%s): skipped, thermal learning is excluded", reason)
            return False
        if self._fit_running:
            _LOGGER.debug("second source fit (%s): skipped, a fit is already running", reason)
            return False
        if not v4_shadow.predictor_available():
            return False
        self._fit_running = True
        self._last_fit_attempt = _monotonic()
        coro = self._run_fit(reason)
        try:
            self._fit_task = self.host.spawn(coro, background=True)  # HA cancels it on unload
        except Exception:
            coro.close()
            self._fit_running = False
            raise
        return True

    async def _run_fit(self, reason: str) -> None:
        """Fit the second source's model on its own view of the history (a worker process) and measure the combined
        effect of both running; on any failure the previous model is kept."""
        started = _monotonic()
        src_store = self._active_store()
        second = self.host.sources.second_entity
        kind = self._model_kind()
        try:
            assert src_store is not None and second is not None  # narrowing: start_fit checked the store
            with log_capture.zone_scope(self.host.label):
                now = dt_util.now()
                src_store.fit_attempt_at = now.isoformat()  # before any work: a restart does not refit at once
                src_store.dirty = True
                await self.host.executor_job(src_store.write, src_store.snapshot())
                node = self.host.fit_node_inputs()
                runs = srcl.SourceRuns.from_dict(src_store.runs.to_dict())  # a copy: the executor never reads the store
                common: dict[str, Any] = {
                    "rows": self.host.chart_rows(),
                    "runs": runs,
                    "tails": self._tails(),
                    "now": now,
                    "tz": now.tzinfo,
                    "train_days": V4_FIT_TRAIN_DAYS,
                    "snapshots_fn": self.host.forecast_archive.get_snapshots,
                    "raw_snapshots_fn": self.host.forecast_archive.get_snapshots_raw,
                    "primary_aliases": node["aliases"],
                    "sleep_window": node["sleep_window"],
                }
                if kind == "v4":
                    extra: dict[str, Any] = {
                        "primary": node["primary"],
                        "sensors": node["sensors"],
                        "previous_model": src_store.models.get("v4"),
                        "sleep_sensor": node.get("sleep_sensor"),
                        "climate_entity": second,  # the same-HVAC rule, per source: never another thermostat's model
                        "served_modes": self._served_modes(),
                    }
                else:
                    extra = {"heating_system": str(self.host.config.get(CONF_SECOND_HEATING_SYSTEM))}
                async with self.host.fit_lock():
                    if kind == "v4":
                        model_dict, seconds, fit_line = await self.host.process_job(
                            "v4_fit",
                            functools.partial(srcl.second_fit_payload, kind, **common, **extra),
                            WORKER_TIMEOUT_V4_FIT_S,
                        )
                    else:
                        model_dict, seconds, fit_line = await self.host.process_job(
                            "emitter_fit",
                            functools.partial(srcl.second_fit_payload, kind, **common, **extra),
                            WORKER_TIMEOUT_EMITTER_FIT_S,
                        )
                if self.host.shut_down:
                    return
                previous = src_store.models.get(kind)
                usable_before = isinstance(previous, dict) and previous.get("confidence", "none") != "none"
                kept = usable_before and model_dict.get("confidence", "none") == "none"
                if not kept:  # an unusable refit is not evidence against the model in use (as the main source's)
                    src_store.models[kind] = model_dict
                k_passive = (self.host.learned_model() or {}).get("k_passive")
                src_store.both = await self.host.executor_job(
                    functools.partial(
                        srcl.both_stats_all,
                        self.host.chart_rows(),
                        runs,
                        k_passive=(
                            float(k_passive)
                            if isinstance(k_passive, (int, float)) and math.isfinite(k_passive)
                            else None
                        ),
                        now_ts=now.timestamp(),
                    )
                )
                src_store.last_fit = {
                    "at": now.isoformat(),
                    "reason": reason,
                    "seconds": round(seconds, 1),
                    "ok": True,
                    "kind": kind,
                    **({"unusable": True} if kept else {}),
                }
                src_store.last_fit_error = None
                src_store.dirty = True
                _LOGGER.info(
                    "second source fit (%s, %s, %s): %s%s took %.1fs; both running: %s",
                    reason,
                    kind,
                    second,
                    "kept the previous model; " if kept else "",
                    fit_line,
                    seconds,
                    {m: src_store.both[m].to_dict() for m in srcl.MODES},
                )
                await self.host.executor_job(src_store.write, src_store.snapshot())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed fit keeps the previous model; the main source is unaffected
            if src_store is not None:
                src_store.last_fit = {
                    "at": dt_util.now().isoformat(),
                    "reason": reason,
                    "seconds": round(_monotonic() - started, 1),
                    "ok": False,
                    "kind": kind,
                }
                src_store.last_fit_error = "fit failed; see the log"
                src_store.dirty = True
            _LOGGER.warning("second source fit (%s) failed; keeping its previous model", reason, exc_info=True)
        finally:
            self._fit_running = False
            self._fit_task = None

    def _rates(self) -> dict[str, Any] | None:
        """The second source's rates for the decisions (None: no usable model).

        One house for every planning reader: the primary's usable house model (``control_state``, what the stepper
        and the chart step) with the second source's own heating / cooling gains swapped in, so the rates, the house
        stepper and the chart agree. Only while the main source has no house model (a v3 primary, or still learning)
        are the rates rolled out from the second source's own fit (its own house terms)."""
        second = self._model()
        if second is None or second.get("confidence", "none") == "none":
            return None
        main_dict = self.host.primary_house()
        if isinstance(main_dict, Mapping) and isinstance(main_dict.get("house"), Mapping):
            shared = srcl.overlay_house(dict(main_dict), {m: (second, 1.0) for m in srcl.MODES}, heat_tau_e=None)
            rates = srcl.model_rates(shared)
            if rates is not None:
                return rates
        return srcl.model_rates(second)

    def _planning(self) -> dict[str, srcl.PlanningChoice] | None:
        """Per mode, which source it is planned from now (None: one thermostat). Never raises."""
        try:
            router = self.host.sources.router
            store = self._active_store()
            if router is None or store is None:
                return None
            engine = self.host.engine
            views = engine._source_views(router)
            selection = engine.heat_source_selection()
            labels = {router.main: srcl.SOURCE_MAIN, router.second: srcl.SOURCE_SECOND}
            second = self._model()
            second_rates = self._rates()
            main_rates = self.host.primary_rates()
            out: dict[str, srcl.PlanningChoice] = {}
            for mode in srcl.MODES:
                plan = router.plan(selection, views, mode)
                active = [labels[e] for e in plan.active if e in labels]
                rates = {
                    srcl.SOURCE_MAIN: main_rates,
                    srcl.SOURCE_SECOND: second_rates if srcl.mode_learned(second, mode) else None,
                }
                out[mode] = srcl.choose_planning(active, mode, rates, store.both.get(mode))
            return out
        except Exception:  # noqa: BLE001 - planning then reads the main source's models, as one thermostat does
            _LOGGER.debug("Heat sources: planning source failed", exc_info=True)
            return None

    @staticmethod
    def _planning_unchanged(choices: Mapping[str, srcl.PlanningChoice] | None) -> bool:
        """True when every mode plans from the main source's own models (nothing to lay over)."""
        return not choices or all(c.source in (None, srcl.SOURCE_MAIN) and c.scale == 1.0 for c in choices.values())

    def overlay_rates(self, model: dict[str, Any] | None) -> dict[str, Any] | None:
        """``model`` (the rates the decisions read) with each mode's rates from its planning source."""
        choices = self._planning()
        if self._planning_unchanged(choices):
            return model
        assert choices is not None  # narrowing: _planning_unchanged is True for None
        second = self._model()
        second_rates = self._rates()
        out: dict[str, Any] = dict(model or {})
        main_rates = dict(model or {})
        for mode, choice in choices.items():
            if choice.source == srcl.SOURCE_SECOND:
                learned = second_rates if srcl.mode_learned(second, mode) else None
                out = srcl.overlay_rates(out, mode, learned, choice.scale)
            elif choice.source == srcl.SOURCE_MAIN and choice.scale != 1.0:
                out = srcl.overlay_rates(out, mode, main_rates, choice.scale)
        return out

    def planning_gains(self, main_dict: Mapping[str, Any] | None) -> tuple[dict[str, float], float | None]:
        """``({mode: house gain}, heat tau_e)`` for the house model of the planning sources; ``({}, None)`` when
        nothing changes. Per mode: a planning source that has not learned that mode gives it no house-model gain (0),
        so that mode's lead times fall back to the formula on the starting values, as its rates do, while the other
        mode keeps the house model."""
        choices = self._planning()
        if self._planning_unchanged(choices) or not isinstance(main_dict, Mapping):
            return {}, None
        assert choices is not None  # narrowing: _planning_unchanged is True for None
        second = self._model()
        gains: dict[str, float] = {}
        tau: float | None = None
        main_house = main_dict.get("house") if isinstance(main_dict.get("house"), Mapping) else {}
        for mode, choice in choices.items():
            key = srcl.GAIN_KEYS[mode]
            if choice.source == srcl.SOURCE_SECOND:
                if not srcl.mode_learned(second, mode) or second is None:
                    gains[mode] = 0.0  # not learned: this mode plans on the starting values
                    if mode == "heat":
                        tau = 0.0
                    continue
                gains[mode] = float(second["house"][key]) * choice.scale
                if mode == "heat":
                    tau = srcl.model_tau_e(second) if self._model_kind() == "emitter" else 0.0
            elif choice.source == srcl.SOURCE_MAIN and choice.scale != 1.0 and isinstance(main_house, Mapping):
                gains[mode] = float(main_house[key]) * choice.scale
        return gains, tau

    async def async_display_run(
        self, model_dict: dict[str, Any], predictions: Any, run: Any, kwargs: Mapping[str, Any]
    ) -> Any:
        """The forecast the chart and the "Next 24 hours" plan show (Issue #1546, part 2): ``predictions`` (the main
        model's own run, which alone feeds the main source's archive, scores and filter state), or, while a mode is
        planned from another source, ``run(**kwargs)`` again on the planning model (``_planning_model``) from the
        same start. Nothing of that second run is stored. Never raises: the main forecast then shows."""
        if not predictions or self.host.sources.router is None:
            return predictions
        try:
            planned = self._planning_model(model_dict)
            if planned is model_dict:
                return predictions
            out = await self.host.executor_job(functools.partial(run, **{**kwargs, "model_dict": planned}))
            return out[0] if out and out[0] else predictions
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - display only: the main model's forecast shows
            _LOGGER.debug("Heat sources: planning forecast failed", exc_info=True)
            return predictions

    def _planning_model(self, main_dict: dict[str, Any]) -> dict[str, Any]:
        """The model the chart's prediction runs: the shared house (``main_dict``) with each mode's gain from its
        planning source (a mode whose source has not learned keeps the main source's gain on the chart)."""
        try:
            choices = self._planning()
            if self._planning_unchanged(choices):
                return main_dict
            assert choices is not None  # narrowing: _planning_unchanged is True for None
            second = self._model()
            gains: dict[str, tuple[Mapping[str, Any], float]] = {}
            tau: float | None = None
            for mode, choice in choices.items():
                if choice.source == srcl.SOURCE_SECOND and second is not None and srcl.mode_learned(second, mode):
                    gains[mode] = (second, choice.scale)
                    if mode == "heat":
                        own = srcl.model_tau_e(second) if self._model_kind() == "emitter" else None
                        tau = own if own is not None else float(main_dict.get("tau_bounds", [0.05])[0])
                elif choice.source == srcl.SOURCE_MAIN and choice.scale != 1.0:
                    gains[mode] = (main_dict, choice.scale)
            return srcl.overlay_house(main_dict, gains, heat_tau_e=tau) if gains else main_dict
        except Exception:  # noqa: BLE001 - display only: the main source's model draws
            _LOGGER.debug("Heat sources: chart model overlay failed", exc_info=True)
            return main_dict

    def note_planning(self) -> None:
        """One INFO line when the source a mode is planned from changes (and why)."""
        choices = self._planning() or {}
        for mode, choice in choices.items():
            key = (choice.source, choice.basis)
            if self._planning_logged.get(mode) == key:
                continue
            self._planning_logged[mode] = key
            _LOGGER.info(
                "Heat sources: %s is planned from the %s source (%s)%s (zone=%s)",
                "heating" if mode == "heat" else "cooling",
                choice.source or "no",
                choice.basis,
                f", combined rate x{choice.scale:.2f}" if choice.basis == "combined" else "",
                self.host.log_id,
            )

    def second_view(self) -> dict[str, Any] | None:
        """Analysis, *Your house*: the second thermostat's name and its learned rates per hour in the user's unit, sizes
        only (no rates yet: still learning). None with one thermostat."""
        status = self.status()
        if status is None or "error" in status:
            return None
        name = self.host.friendly_name(self.host.sources.second_entity)
        return {"name": name, "rates": {m: abs(r) for m, r in status["second_rates"].items() if r is not None}}

    def status(self) -> dict[str, Any] | None:
        """Debug / diagnostics view of the per-source learning (None: one thermostat). Rates in the user's unit.
        Never raises."""
        try:
            store = self._active_store()
            if store is None:
                return None
            unit = self.host.config.get("temp_unit", "fahrenheit")
            second = self._model()
            rates = self._rates() or {}
            choices = self._planning() or {}
            return {
                "second_model": self._model_kind(),
                "second_confidence": (second or {}).get("confidence", "none"),
                "second_learned": [m for m in srcl.MODES if srcl.mode_learned(second, m)],
                "second_rates": {
                    m: display_delta(r, unit, 2)
                    for m in srcl.MODES
                    if (r := srcl.mode_rate(rates, m)) is not None and srcl.mode_learned(second, m)
                },
                "after_heat_minutes": {k: round(v / 60.0) for k, v in self._tails().items()},
                "planning": {
                    m: {"source": c.source, "basis": c.basis, "scale": round(c.scale, 3)} for m, c in choices.items()
                },
                "both_running": {m: store.both[m].to_dict() for m in srcl.MODES},
                "both_needed": {"runs": srcl.BOTH_MIN_RUNS, "hours": srcl.BOTH_MIN_HOURS},
                "fit_running": self._fit_running,
                "last_fit": dict(store.last_fit or {}),
                "last_fit_error": store.last_fit_error,
            }
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("heat_source_learning_status failed", exc_info=True)
            return {"error": True}
