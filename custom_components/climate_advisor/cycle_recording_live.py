"""Recording heating and cooling runs in the running zone (Issues #1512, #1516): from the thermostat's reports to rates.

Occupant view: every heating or cooling run the thermostat reports is written down with the room readings during and
after it, and from all of them Climate Advisor learns how fast this home warms up and cools down.

``cycle_recorder`` (the state machine), ``cycle_store`` (the file) and ``cycle_model`` (the fit) are pure; this part
feeds them. The coordinator says when the thermostat, a room sensor, a window or a fan changed, and when the
thermostat's report cannot be trusted (``gap``). Each closed run is stored and judged at once; the fit over all stored
runs is throttled and runs in a worker process. Nothing here commands anything, and a failure never breaks the
listener that called it.

The radiator / underfloor part watches the same runs for longer (``EmitterLive``): it is told of every event here.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import cycle_model, log_capture, prediction_engines
from .const import (
    CYCLE_FILE,
    CYCLE_REFIT_MIN_INTERVAL_S,
    CYCLE_REFIT_MIN_NEW_ELIGIBLE,
    CYCLE_STORE_SAVE_INTERVAL_S,
    ENGINE_V3,
    OBS_TYPE_HVAC_COOL,
    OBS_TYPE_HVAC_HEAT,
    REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    THERMAL_MIN_R_SQUARED,
    WORKER_TIMEOUT_CYCLE_REFIT_S,
    is_unavailable_state,
)
from .cycle_recorder import CycleRecorder
from .cycle_store import CycleStore
from .learning_exclusion import REASON_RECAL
from .storage_paths import resolve_entry_scoped_path
from .temperature import display_delta
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

_FIT_LOCK_KEY = "climate_advisor_cycle_fit_lock"  # hass.data key: domain-wide cycle refit worker lock (#1722)


class CycleRecordingLive(ZonePart):
    """One zone's heating and cooling runs: recorded, stored and fitted. Event loop only."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        # None until ``open_files``: a zone built without its files (tests, tools) records nothing
        self.recorder: CycleRecorder | None = None
        self.store: CycleStore | None = None
        self._fit_lock: asyncio.Lock | None = None
        # Refit throttle and save debounce (Issue #1512 verifier findings 5 and 7): per-mode new cycles waiting for a
        # refit and the last refit time; the last cycle-file save. Event loop only.
        self._pending: dict[str, dict[str, int]] = {}
        self._last_refit: dict[str, float] = {}
        self._last_save: float | None = None
        # Finding 1: the climate-fallback companion sensors the recorder listens to (entity ids, unsubscribe).
        self._companion_entities: tuple[str, ...] = ()
        self._companion_unsub: Any = None
        self._refit_task: asyncio.Task[Any] | None = None  # Issue #1722: the running cycle refit's task

    # ---- life cycle ----

    def open_files(self, config_dir: Path, entry_id: str) -> None:
        """The recorder and this zone's file. Nothing is read yet (``async_load``)."""
        # Issue #1512/#1516: the pooled cycle model's raw material. The recorder is a pure state machine fed from the
        # thermostat/sensor listeners and the 5-minute tick; the store keeps the closed cycles (90 days) so every
        # closed cycle refits the heat/cool rate from all of them. load() is blocking -> async_load().
        self.recorder = CycleRecorder(True)
        self.store = CycleStore(resolve_entry_scoped_path(config_dir, CYCLE_FILE, entry_id))

    async def async_load(self) -> None:
        """Read the stored cycles; called while the zone's state is restored, before the learned rates are read."""
        if self.store is not None:  # load() never raises
            await self.host.executor_job(self.store.load)

    def start_recording(self) -> None:
        """Setup, before the first listener exists: called by the coordinator, not in ``async_start``, which runs only
        after the thermostat's listener may already have reported a run."""
        # Issue #1512 (#1437): in-flight cycles are not persisted; the first reading after startup carries gap_before.
        self.gap("restart")
        # Issue #1512 finding 7: one refit of each mode with stored cycles at startup (the current prior, the stored
        # cycles), then refits are throttled. Finding 1: listen to the companion sensor when it is the band reading.
        self._spawn_refit(startup=True)
        self._sync_companion_listener()

    def stop(self) -> None:
        self._unsub_companion()

    # ---- what is fed ----

    def enabled(self) -> bool:
        """The recorder exists (``open_files`` was called) and learning is on."""
        return self.recorder is not None and bool(self.host.config.get("learning_enabled", True))

    @property
    def _rec(self) -> CycleRecorder:
        """The recorder, for the callers that have asked ``enabled()``."""
        assert self.recorder is not None  # narrowing
        return self.recorder

    def _primary_is_v3(self) -> bool:
        """True when v3 is the primary engine: the cycle model's fit is then what the decisions' rates hold.

        Read from the engine setting the way ``decision_rates_summary`` does (Issue #1512 finding 8: the old identity
        probe of ``control_thermal_model`` depended on an undocumented object-identity detail). A failure reads as not
        v3, so the decisions' rates are never overwritten on doubt."""
        try:
            return prediction_engines.primary_id(self.host.config) == ENGINE_V3
        except Exception:  # noqa: BLE001
            return False

    def indoor_f(self) -> float | None:
        """The reading the cycle recorder is fed: the real one while learning is only paused or off (the cycles it
        records then carry the excluded flag, Issue #1545), None while the thermostat recalibrates (false reading)."""
        if self.host.thermostat_recalibrating():
            return None
        return self.host.primary_indoor_temp()

    def _flag_state(self) -> tuple[bool, bool, bool]:
        """(window open, fan running, nat-vent active) now: the exclusion flags stamped on open cycles."""
        ae = self.host.engine
        return (
            bool(self.host.any_sensor_open()),
            bool(ae._fan_active or ae._fan_override_active),
            bool(ae._natural_vent_active),
        )

    def _collect(self, closed: list[dict] | None) -> None:
        """Hand cycles the recorder closed to the async processor (store, rejection, refit, save)."""
        if closed:
            coro = self._process(list(closed))
            try:
                self.host.spawn(coro)
            except Exception:  # noqa: BLE001 - e.g. no running loop / shutting down: drop, never leak the coroutine
                coro.close()
                _LOGGER.debug("cycle processing not scheduled (%d closed cycle(s) dropped)", len(closed), exc_info=True)

    def flags(self) -> None:
        """Stamp the window/fan/nat-vent state on the open cycles (the recorder keeps only changes). Never raises."""
        if not self.enabled():
            return
        try:
            win, fan, nat = self._flag_state()
            now = dt_util.now()
            # Issue #1545: a cycle recorded while thermal learning is paused / off carries the excluded flag (it is
            # never fitted, now or in a later refit); ``recal`` is not stamped: its readings are withheld instead
            excluded = bool(self.host.learning_exclusion(now) - {REASON_RECAL})
            self._collect(self._rec.flags(now.timestamp(), win, fan, nat, excluded=excluded))
            self.host.observe_run("feed", "flags", now.timestamp(), win, fan, nat, excluded=excluded)  # Issue #1956
        except Exception:  # noqa: BLE001 - recording must never break a listener
            _LOGGER.debug("cycle recorder flags failed", exc_info=True)

    def _outdoor(self, ts: float) -> None:
        out = self.host.outdoor_temp
        if isinstance(out, int | float) and not isinstance(out, bool):
            self._collect(self._rec.outdoor(ts, float(out)))
            self.host.observe_run("feed", "outdoor", ts, float(out))  # Issue #1956

    def reading(self, source: str | None = None) -> None:
        """The band sensor changed: record the reading with its seconds (flags first). Never raises.

        ``source``: the entity whose change triggered this. Recorded only when it IS the band reading's entity
        (``ZoneHost.primary_indoor_entity``), so the thermostat's attribute updates and a companion sensor's changes
        never double-record or mix (Issue #1512 finding 1). None: the caller already knows it is (a sensor or an
        input_number)."""
        if not self.enabled():
            return
        try:
            if source is not None and source != self.host.primary_indoor_entity():
                return
            ts = dt_util.now().timestamp()
            self.flags()
            self._collect(self._rec.reading(ts, self.indoor_f(), self.host.primary_indoor_entity()))
            self.host.observe_run("feed", "reading", ts, self.indoor_f(), self.host.primary_indoor_entity())  # #1956
        except Exception:  # noqa: BLE001
            _LOGGER.debug("cycle recorder reading failed", exc_info=True)

    def tick(self) -> None:
        """5-minute tick: flags, outdoor, and close coast windows that elapsed. Never raises."""
        if not self.enabled():
            return
        try:
            ts = dt_util.now().timestamp()
            self.flags()
            self._outdoor(ts)
            self._collect(self._rec.tick(ts))
            self.host.observe_run("feed", "tick", ts)  # Issue #1956
            self.host.observe_run("note")
            self._sync_companion_listener()
            if self._refit_due_modes(ts) or self._save_due(ts):
                self._spawn_refit()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("cycle recorder tick failed", exc_info=True)

    def _companion_wanted(self) -> tuple[str, ...]:
        """Companion temperature sensors the recorder must hear in climate-fallback mode (Issue #1512 finding 1).

        In climate-fallback mode the band reading is the thermostat's finer companion sensor whenever the resolver
        uses it (#1230 R1b), and that sensor ticks between thermostat events: its changes are the readings a cycle
        is made of. Every candidate is subscribed (the resolver can switch between them); ``reading`` keeps
        only the one in use. Empty for sensor/input_number sources (their own listener feeds the recorder) or with
        the companion option Off."""
        if self.host.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) != TEMP_SOURCE_CLIMATE_FALLBACK:
            return ()
        return tuple(sorted(self.host.companion_temp_sensors()))

    def _sync_companion_listener(self) -> None:
        """(Re)subscribe the recorder to the companion sensors when the set changed (setup, then every 5 minutes)."""
        if self.host.unloaded or not self.enabled():
            return
        try:
            wanted = self._companion_wanted()
            if wanted == self._companion_entities:
                return
            self._unsub_companion()
            self._companion_entities = wanted
            if wanted:

                @callback
                def _companion_changed(event: Any) -> None:
                    self._companion_changed(event)

                self._companion_unsub = async_track_state_change_event(
                    self.host.hass, list(wanted), self.host.scoped_sync(_companion_changed)
                )
                _LOGGER.debug("cycle recorder listens to companion sensor(s) %s", ", ".join(wanted))
        except Exception:  # noqa: BLE001 - a listener problem must never break the tick
            _LOGGER.debug("cycle recorder companion listener sync failed", exc_info=True)

    def _companion_changed(self, event: Any) -> None:
        """A companion sensor changed: a band reading when it is the one the resolver uses now (finding 1)."""
        self.reading((getattr(event, "data", None) or {}).get("entity_id") or "")

    def _unsub_companion(self) -> None:
        """Drop the companion-sensor subscription (unload; or before re-subscribing a changed set)."""
        unsub = self._companion_unsub
        self._companion_unsub = None
        self._companion_entities = ()
        if unsub is not None:
            with contextlib.suppress(Exception):
                unsub()

    def gap(self, reason: str) -> None:
        """A gap (``"restart"`` | ``"unavailable"`` | ``"learning_excluded"``) is NOT an off edge: open cycles close
        with ``cut=reason``."""
        if not self.enabled():
            return
        try:
            ts = dt_util.now().timestamp()
            self._collect(self._rec.gap(ts, reason))
            self.host.observe_run("feed", "gap", ts, reason)  # Issue #1956
        except Exception:  # noqa: BLE001
            _LOGGER.debug("cycle recorder gap failed", exc_info=True)

    @staticmethod
    def _direction(state: Any, running: bool) -> str | None:
        """``"heat"`` / ``"cool"`` for a reported heating / cooling run, else None (owner decision 2026-11-13: a run
        exists only when the thermostat reports it; the mode is never read as one)."""
        if not running:
            return None
        action = str(state.attributes.get("hvac_action", "")).lower()
        if action == "heating":
            return "heat"
        if action == "cooling":
            return "cool"
        return None

    def start_midrun(self, mode: str, climate_state: Any) -> None:
        """HA restarted while the equipment ran (#1437): record the post-restart part as a cycle (gap flagged)."""
        if not self.enabled():
            return
        try:
            ts = dt_util.now().timestamp()
            self.flags()
            on_args = (
                ts,
                mode,
                self.indoor_f(),
                self.host.outdoor_temp,
                self.host.thermostat_setpoint(climate_state, mode),
            )
            self._collect(self._rec.on_edge(*on_args))
            self.host.observe_run("on_edge", on_args)  # Issue #1956
        except Exception:  # noqa: BLE001
            _LOGGER.debug("cycle recorder mid-run start failed", exc_info=True)

    def thermostat_event(self, old_state: Any, new_state: Any, was_running: bool, is_running: bool) -> None:
        """Feed one thermostat state change to the recorder. Never raises.

        ``unavailable``/``unknown`` is a gap, never an off edge. A setpoint change is passed to the recorder BEFORE the
        edge of the same event (Issue #1512 finding 3): it ends a run at the change and keeps the run portion, the
        action edge arriving with it or within ``CYCLE_SETPOINT_OFF_WINDOW_S`` being the run's real end (the
        recorder's module docs); a run that starts with the change is a valid new cycle. The thermostat's own reading
        is a band reading when it is the indoor source."""
        if not self.enabled():
            return
        try:
            ts = dt_util.now().timestamp()
            unavail_new = is_unavailable_state(new_state.state)
            unavail_old = is_unavailable_state(old_state.state)
            if unavail_new:
                if not unavail_old:
                    self.gap("unavailable")
                return
            self.flags()
            old_dir = None if unavail_old else self._direction(old_state, was_running)
            new_dir = self._direction(new_state, is_running)
            rec = self._rec
            sp_dir = new_dir or old_dir
            # Only the setpoint that governs a cycle being recorded counts (heat: ``temperature`` else
            # ``target_temp_low``; cool: ``temperature`` else ``target_temp_high``): on a heat_cool thermostat a
            # change of the cooling target does not cut a heating run, and the mirror.
            sp_modes = set(rec.open_modes) | ({sp_dir} if sp_dir else set())
            if (
                not unavail_old
                and any(
                    self.host.thermostat_setpoint(old_state, m) != self.host.thermostat_setpoint(new_state, m)
                    for m in sorted(sp_modes)
                )
                and not self.overcool_echo(new_state)
            ):
                self._collect(
                    rec.setpoint_change(ts, self.host.thermostat_setpoint(new_state, sp_dir) if sp_dir else None)
                )
            if not unavail_old:
                self.host.observe_run("setpoint", ts, old_state, new_state, sp_dir)  # Issue #1956: its own open cycles
            if old_dir != new_dir:
                if new_dir is None:
                    self._collect(rec.off_edge(ts, self.indoor_f()))
                    self.host.observe_run("off_edge", ts, old_state, new_state)  # Issue #1956
                else:
                    on_args = (
                        ts,
                        new_dir,
                        self.indoor_f(),
                        self.host.outdoor_temp,
                        self.host.thermostat_setpoint(new_state, new_dir),
                    )
                    self._collect(rec.on_edge(*on_args))
                    self.host.observe_run("on_edge", on_args)  # Issue #1956
            self.host.observe_run("note", new_state)
            if self.host.config.get(
                "indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK
            ) == TEMP_SOURCE_CLIMATE_FALLBACK and (
                new_state.attributes.get("current_temperature") != old_state.attributes.get("current_temperature")
            ):
                # recorded only while the thermostat's own reading IS the band reading (a finer companion sensor in
                # use is recorded from its own listener instead; finding 1)
                self.reading(self.host.config.get("climate_entity"))
        except Exception:  # noqa: BLE001 - recording must never break override detection
            _LOGGER.debug("cycle recorder thermostat event failed", exc_info=True)

    def overcool_echo(self, new_state: Any) -> bool:
        """The setpoint change is CA's own write that moved ONLY a command adjustment: the humid-overcool term (Issue
        #1694, cool) or the overshoot limiter's lowering and its release (Issue #1956, heat). The comfort target did not
        change, so the run is the same run and is not cut (#1512 cycle samples stay whole, coast included)."""
        engine = getattr(self.host, "engine", None)
        check = getattr(engine, "overcool_adjustment_echo", None)
        if not callable(check):
            return False
        try:
            return any(check(self.host.thermostat_setpoint(new_state, m)) is True for m in ("cool", "heat"))
        except Exception:  # noqa: BLE001 - recording must never break the listener
            return False

    def _lock(self) -> asyncio.Lock:
        lock: asyncio.Lock | None = self._fit_lock
        if lock is None:
            lock = self._fit_lock = asyncio.Lock()
        return lock

    def _worker_lock(self) -> asyncio.Lock:
        """The lock every zone's cycle-refit WORKER takes (one per Home Assistant instance, in ``hass.data``).

        Issue #1722: at most one refit worker process runs at a time, whatever the number of zones (each worker is a
        whole interpreter; every zone refits at startup). Taken inside the zone's ``_lock`` and held only for
        the worker job, never for the store/apply steps, so a zone waiting here keeps no one else but itself out of its
        own cycle lock (unload cancels the waiting refit)."""
        worker_lock: asyncio.Lock = self.host.hass.data.setdefault(_FIT_LOCK_KEY, asyncio.Lock())
        return worker_lock

    def _refit_due_modes(self, now_ts: float) -> list[str]:
        """Modes whose waiting cycles are due a full refit (Issue #1512 finding 7: Pi CPU).

        A mode is refitted when cycles wait and either ``CYCLE_REFIT_MIN_NEW_ELIGIBLE`` new eligible cycles wait, or
        nothing is learned for it yet (its first eligible cycle is used at once), or ``CYCLE_REFIT_MIN_INTERVAL_S``
        passed since its last refit. Between refits the rate is the last fit's, and every waiting cycle is in the
        next refit."""
        if self.host.learning_fits_blocked():
            return []  # Issue #1545: paused / learning off: the stored rates stay, the waiting cycles wait
        out = []
        cache = getattr(getattr(self.host.learning, "_state", None), "thermal_model_cache", None)
        for mode, pend in self._pending.items():
            if not pend.get("n"):
                continue
            fit = cache.get(f"cycle_fit_{mode}") if isinstance(cache, dict) else None
            learned = isinstance(fit, dict) and (fit.get("ne") or 0) > 0
            last = self._last_refit.get(mode)
            if (
                pend.get("eligible", 0) >= CYCLE_REFIT_MIN_NEW_ELIGIBLE
                or (pend.get("eligible", 0) > 0 and not learned)
                or last is None
                or now_ts - last >= CYCLE_REFIT_MIN_INTERVAL_S
            ):
                out.append(mode)
        return out

    def _save_due(self, now_ts: float) -> bool:
        """The cycle file is written at most every ``CYCLE_STORE_SAVE_INTERVAL_S`` (and at HA stop / unload)."""
        store = self.store
        if store is None or not store.dirty:
            return False
        last = self._last_save
        return last is None or now_ts - last >= CYCLE_STORE_SAVE_INTERVAL_S

    def _spawn_refit(self, *, startup: bool = False) -> None:
        """Schedule the due refits / save (``_process`` with no new cycle). Never raises."""
        if not self.enabled() or self.host.closing:
            return  # Issue #1722: no refit worker is started once Home Assistant is stopping
        coro = self._process([], startup=startup)
        try:
            self.host.spawn(coro)
        except Exception:  # noqa: BLE001 - no running loop / shutting down: nothing to do, never leak the coroutine
            coro.close()

    async def _process(self, closed: list[dict], *, startup: bool = False) -> None:
        """Store each closed cycle, judge it, refit the modes that are due, apply, save when due (never raises).

        Each closed cycle is judged alone at once (its rejection reason, and whether it is eligible); the full refit
        of its mode is throttled (``_refit_due_modes``) and always runs once at ``startup`` for every mode with
        stored cycles. The cycle file is saved on its own cadence (``_save_due``; Issue #1512 finding 5), and
        learning.json only after a refit."""
        try:
            assert self.store is not None  # narrowing: only an open recorder closes cycles
            async with self._lock():
                now_ts = dt_util.now().timestamp()
                by_mode: dict[str, list[dict]] = {}
                for cycle in closed:
                    mode = cycle.get("mode")
                    if mode not in ("heat", "cool"):
                        continue
                    self.store.add(cycle)
                    by_mode.setdefault(mode, []).append(cycle)
                pending = self._pending
                for mode, new in by_mode.items():
                    eligible = await self._judge(mode, new, now_ts)
                    pend = pending.setdefault(mode, {"n": 0, "eligible": 0})
                    pend["n"] += len(new)
                    pend["eligible"] += eligible
                due = set(self._refit_due_modes(now_ts))
                if startup and not self.host.learning_fits_blocked():  # Issue #1545: no startup refit while paused
                    due.update(m for m in ("heat", "cool") if self.store.has_cycles(m))
                for mode in sorted(due):
                    if self.host.closing:
                        break  # Issue #1722: a cycle that closed during the stop/unload is stored; no worker starts
                    await self._refit(mode, now_ts)
                    pending.pop(mode, None)
                    self._last_refit[mode] = now_ts
                if self._save_due(now_ts) and await self.host.executor_job(self.store.save):
                    self._last_save = now_ts
                if due:
                    await self.host.executor_job(self.host.learning.save_state)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed fit keeps the previous rates
            _LOGGER.warning("Cycle model update failed; the previous heating/cooling rates stay", exc_info=True)

    def _resolution(self, mode: str) -> float | None:
        cache = getattr(getattr(self.host.learning, "_state", None), "thermal_model_cache", None)
        res = cache.get(f"swing_{mode}_resolution_f") if isinstance(cache, dict) else None
        return float(res) if isinstance(res, int | float) and not isinstance(res, bool) and res > 0 else None

    def _prior_snapshot(self, mode: str) -> dict:
        """The cache parts ``cycle_model.prior_from_cache`` reads, copied on the event loop for the executor job."""
        cache = self.host.learning._state.thermal_model_cache
        if not isinstance(cache, dict):
            return {}
        other = "cool" if mode == "heat" else "heat"
        keys = ("rate_prior", f"cycle_fit_{mode}", f"cycle_fit_{other}", "k_passive", "observation_count_passive")
        return copy.deepcopy({k: cache[k] for k in keys if k in cache})

    async def _judge(self, mode: str, new_cycles: list[dict], now_ts: float) -> int:
        """Judge each just-closed cycle alone (the model's own ``reasons``; no second eligibility rule).

        A cycle that did not qualify records a rejection with the model's code and the values behind it. Returns how
        many were eligible (each counts as a thermal session)."""
        snap = self._prior_snapshot(mode)

        def _job() -> list[dict]:
            prior = cycle_model.prior_from_cache(snap, mode, now_ts)
            return [cycle_model.fit_cycles([c], mode, prior, now_ts=now_ts) for c in new_cycles]

        solo = await self.host.executor_job(_job)
        res_f = self._resolution(mode)
        eligible = 0
        for cycle, one in zip(new_cycles, solo, strict=True):
            reasons = one.get("reasons") or {}
            if one.get("ne", 0) > 0 and not reasons:
                eligible += 1
                self.host.count_thermal_session()
                continue
            code = next(iter(reasons), None) or REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION
            self._record_rejection(mode, cycle, code, cycle_model.cycle_values(cycle, res_f))
        return eligible

    def cancel_refit(self) -> None:
        """Unload (Issue #1722): cancel a cycle refit waiting on its worker process (cancelling kills the worker).

        The refit holds the cycle lock for up to ``WORKER_TIMEOUT_CYCLE_REFIT_S``, and ``persist`` (shutdown)
        needs that lock. The previous rates stay; the next refit (startup) redoes it."""
        refit = self._refit_task
        if refit is not None and not refit.done():
            refit.cancel()

    async def _refit(self, mode: str, now_ts: float) -> None:
        """Refit ``mode`` from its stored cycles and apply it (v3 primary: the decisions' rate).

        The pool is every stored cycle of the mode (the store keeps CYCLE_RETENTION_DAYS back from the mode's newest
        cycle, not from today: a quiet season removes nothing, owner decision 2026-11-11). Built, prior computed and
        fitted in the executor (finding 7: nothing heavy on the event loop); the prior sees the pool, so a held fit
        is its prior only when its cycles left it (finding 4).

        Issue #1722: the fit itself runs in a worker process (``cycle_refit``: a pooled fit over every stored cycle is
        seconds of GIL-holding Python on a Pi); the cycles are copied out of the store in the executor and the weights
        are applied after the job returns. A failed or timed-out worker raises into ``_process``'s handler,
        which keeps the previous rates."""
        snap = self._prior_snapshot(mode)
        assert self.store is not None  # narrowing: ``_process`` has checked
        store = self.store

        def _payload() -> dict:
            return cycle_model.refit_job_payload(store.cycles(mode), mode, snap, now_ts)

        self._refit_task = asyncio.current_task()  # async_shutdown cancels it (kills the worker)
        try:
            with log_capture.zone_scope(
                self.host.zone_label
            ):  # the cycle task starts outside one; tags the relayed logs
                async with self._worker_lock():  # one refit worker at a time across zones (Issue #1722)
                    result = await self.host.process_job("cycle_refit", _payload, WORKER_TIMEOUT_CYCLE_REFIT_S)
        finally:
            self._refit_task = None
        # Issue #1512 reopened: the store keeps cycles by their weight in this fit, not by their age (set_weights
        # takes the store's lock, which a save holds during its write: executor)
        if self.host.unloaded:
            return  # Issue #1722: unloaded while the worker ran: drop the result, as the v4 fits do
        await self.host.executor_job(store.set_weights, result.get("w_by_id") or {})
        applied = self.host.learning.apply_cycle_fit(mode, result, self._primary_is_v3())
        _LOGGER.info(
            "Cycle model fit: zone=%s mode=%s q=%s sd=%s k_p_cycle=%s coast=%sF grade=%s eligible=%s/%s prior=%s "
            "applied=%s",
            self.host.zone_log_id(),
            mode,
            result.get("q"),
            result.get("sd_q"),
            result.get("k_p_cycle"),
            result.get("coast_area_f"),
            result.get("grade"),
            result.get("ne"),
            result.get("n_cycles"),
            result.get("prior_source"),
            applied,
        )

    def exclusions_for_day(self, day: str) -> dict[str, int]:
        """Reason code -> number of heating/cooling cycles excluded on ``day`` (local ``YYYY-MM-DD``), Issue #1775.

        Read from the stored rejection log (the same entries ``_record_rejection`` writes), so a restart
        during the day does not lose the count. The log keeps the newest 100 per type, plenty for one day."""
        counts: dict[str, int] = {}
        for obs_type in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
            for ev in self.host.rejections(obs_type):
                if not isinstance(ev, dict) or not str(ev.get("reason_code", "")).startswith("cycle_"):
                    continue
                ts = dt_util.parse_datetime(str(ev.get("timestamp") or ""))
                if ts is None or dt_util.as_local(ts).date().isoformat() != day:
                    continue
                code = str(ev["reason_code"])
                counts[code] = counts.get(code, 0) + 1
        return counts

    def _record_rejection(self, mode: str, cycle: dict, code: str, values: dict) -> None:
        """Record why a cycle did not feed the fit: its code and the values behind it (learning_health lists them)."""
        obs_type = OBS_TYPE_HVAC_COOL if mode == "cool" else OBS_TYPE_HVAC_HEAT
        minutes = values.get("minutes")
        _LOGGER.info(
            "Thermal HVAC cycle excluded: zone=%s mode=%s reason=%s %s",
            self.host.zone_log_id(),
            mode,
            code,
            " ".join(f"{k}={v}" for k, v in values.items()),
        )
        self.host.append_rejection(
            obs_type,
            {
                "obs_type": obs_type,
                "reason_code": code,
                "n_samples": len(cycle.get("samples") or []),
                "n_required": None,
                "r_squared": None,
                "r_squared_required": THERMAL_MIN_R_SQUARED,
                "delta_t_f": values.get("signal_f") or 0.0,
                "delta_t_required": None,
                "elapsed_minutes": int(minutes) if isinstance(minutes, int | float) else None,
                "sf_range": 0.0,
                "indoor_direction": "flat",
                "signal_f": values.get("signal_f"),
                "minutes": minutes,
                "k_passive_source": None,
                "cycle_id": cycle.get("id"),
                "cut": cycle.get("cut"),
                "steps": values.get("steps"),
                "resolution_f": values.get("resolution_f"),
                "timestamp": dt_util.now().isoformat(),
            },
        )

    async def persist(self) -> None:
        """Shutdown / HA stop: close open cycles as a restart gap (their clean pre-gap part is kept) and save.

        Under the cycle lock (Issue #1512 finding 5): a save inside a running ``_process`` can never finish
        after this one with an older snapshot. The cycles the debounced save was still holding are written here."""
        store = self.store
        rec = self.recorder
        if store is None or rec is None:
            return
        async with self._lock():
            for cycle in rec.gap(dt_util.now().timestamp(), "restart"):
                store.add(cycle)
            if await self.host.executor_job(store.save):
                self._last_save = dt_util.now().timestamp()

    def model_rows(
        self, unit: str, decisions: str | None = None, fit_applied: bool = True, engine_learning: str | None = None
    ) -> list[dict[str, Any]]:
        """The pooled cycle model's rows for the Debug/Analysis/AI surfaces, source ``"cycle"`` (Issue #1512).

        One row per mode, every field on the row and ``mode`` set. ``q`` / ``sd_q`` are rates in the user's DISPLAY
        unit (``display_delta``, like the other rate rows here); ``coast_area_f`` stays a degF delta (the front end
        converts it) and ``k_p_cycle`` is per hour. Shown whichever engine is primary (v3 primary: ``q`` IS the
        decisions' ``k_active_*``). Never raises."""
        cache = getattr(getattr(getattr(self.host, "learning", None), "_state", None), "thermal_model_cache", None)
        rows: list[dict[str, Any]] = []
        if not isinstance(cache, dict):
            return rows

        def _num(v: Any) -> bool:
            return isinstance(v, int | float) and not isinstance(v, bool)

        for mode in ("heat", "cool"):
            fit = cache.get(f"cycle_fit_{mode}")
            if not isinstance(fit, dict):
                continue
            row: dict[str, Any] = {"key": f"cycle_{mode}", "mode": mode, "kind": "cycle", "source": "cycle"}
            for field in ("q", "sd_q"):
                raw = fit.get(field)
                row[field] = display_delta(raw, unit, 3) if _num(raw) else None
            for field in ("grade", "coast_area_f", "k_p_cycle", "ne", "n_cycles", "resolution_f", "applied"):
                row[field] = fit.get(field)
            # Issue #1512 reopened: the sensor class, the sensor lag, and why the grade is held down
            for field in ("sensor_class", "lag_min", "lag_identified", "k_source", "grade_caps"):
                row[field] = fit.get(field)
            notice = cycle_model.coarse_sensor_notice(
                fit, mode, decisions=decisions, fit_applied=fit_applied, engine_learning=engine_learning
            )
            row["coarse_sensor"] = notice
            rows.append(row)
        return rows
