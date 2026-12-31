"""Stopping the heating in time on radiators and underfloor heating: the engine part ``radiator``.

* The heating runs of the last hours (Issue #1872; the one saved state here).
* The overshoot limiter (Issue #1956): lowers the heat setpoint a little while the stored heat will carry the room past
  the target. It only decides the lowering: ``setpoint_steering`` adds it to each write.
* The bedtime early stop (Issue #1775): the sleep band is armed before bedtime while the room keeps warming.
* The mark of Climate Advisor's own latest stop, for the run records.

The pure rules are in ``emitter_limiter`` and ``thermal_lead_time``; the zone's side (the learned model, the watched
runs, the 5-minute check) is ``emitter_live``.
"""

from __future__ import annotations

import contextlib
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from .comfort_band import select_comfort_band
from .const import (
    CONF_EMITTER_OVERSHOOT_CONTROL,
    CONF_HEATING_SYSTEM,
    DEFAULT_EMITTER_OVERSHOOT_CONTROL,
    DEFAULT_HEATING_SYSTEM,
    EMITTER_HEATING_SYSTEMS,
    NAT_VENT_RECENT_HEAT_WINDOW_H,
    THERMAL_SWING_DEFAULT_F,
)
from .desired_state import ScheduledBandGate, decide_scheduled_band_gate
from .engine_part import EngineHost, EnginePart
from .record_text import _R
from .schedule_times import _in_sleep_window
from .thermal_lead_time import emitter_room_at_drop, emitter_stop_early_minutes
from .time_utils import _parse_iso_utc, seconds_since

if TYPE_CHECKING:
    from . import i18n
    from .automation import AutomationEngine
    from .classifier import DayClassification
    from .comfort_band import ComfortBand
    from .engine_inputs import EngineFacts
    from .hvac_command_result import HvacCommandResult

_LOGGER = logging.getLogger(__name__)

# Issue #1872: how long heating runs are kept (the start guard reads 3 h) and how many at most.
HEATING_RUNS_KEEP_H = 6.0
HEATING_RUNS_MAX = 64


class RadiatorStopHost(EngineHost):
    """What the radiator stop may ask of the engine."""

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        return self._engine.decision_facts(facts)

    @property
    def role(self) -> str:
        return self._engine.role

    def t(self, value_f: float, decimals: int = 1) -> str:
        return self._engine._t(value_f, decimals)

    def td(self, delta_f: float, decimals: int = 1) -> str:
        return self._engine._td(delta_f, decimals)

    def tdp(self, delta_f: float, decimals: int = 1) -> i18n.TempDelta:
        return self._engine._tdp(delta_f, decimals)

    def band_num(self, value_f: float) -> str:
        return self._engine._band_num(value_f)

    @property
    def emit_event_callback(self) -> Callable[[str, dict[str, Any]], Any] | None:
        return self._engine._emit_event_callback

    # The room and the thermostat
    @property
    def climate_entity(self) -> str:
        return self._engine.climate_entity

    def live_hvac_action(self) -> str | None:
        return self._engine._live_hvac_action()

    @property
    def last_hvac_heating_active(self) -> str | None:
        """When heating was last seen (ISO)."""
        return self._engine._last_hvac_heating_active

    def get_indoor_temp_f(self) -> float | None:
        return self._engine._get_indoor_temp_f()

    @property
    def last_outdoor_temp(self) -> float | None:
        return self._engine._last_outdoor_temp

    def control_model(self) -> Mapping[str, Any]:
        """The thermal model the decisions read."""
        return self._engine._control_model()

    def control_stepper(self) -> Any:
        """The primary engine's house model for lead times, or None."""
        return self._engine._control_stepper()

    # Who holds the thermostat now
    @property
    def occupancy_mode(self) -> str:
        return self._engine._occupancy_mode

    @property
    def manual_override_active(self) -> bool:
        return self._engine._manual_override_active

    @property
    def resume_restore_pending(self) -> bool:
        return self._engine.resume_restore_pending

    def scheduled_routine_waits_for_pending_override(self, routine: str) -> bool:
        return self._engine._scheduled_routine_waits_for_pending_override(routine)

    @property
    def paused_by_door(self) -> bool:
        return self._engine._paused_by_door

    def sync_paused_by_door_with_live_sensors(self) -> Awaitable[None]:
        return self._engine._sync_paused_by_door_with_live_sensors()

    @property
    def natural_vent_active(self) -> bool:
        return self._engine._natural_vent_active

    def whf_owns_hvac(self) -> bool:
        return self._engine._whf_owns_hvac()

    def tou_precondition_active(self, now: datetime) -> bool:
        return self._engine._tou_precondition_active(now)

    # The band, the setpoint and its sending
    @property
    def classification(self) -> DayClassification | None:
        return self._engine._current_classification

    def next_bedtime(self, now: datetime) -> datetime | None:
        return self._engine._next_bedtime(now)

    def band_edges(self) -> tuple[float, float]:
        """The comfort band's (floor, ceiling) in force now."""
        return self._engine._remote_band_edges()

    @property
    def target_f(self) -> float | None:
        """The comfort target of the engine's last heat/cool write, before any adjustment."""
        return self._engine._remote_target_f

    @property
    def target_mode(self) -> str | None:
        """``"heat"`` or ``"cool"``: the mode of that write."""
        return self._engine._remote_target_mode

    @property
    def temp_command_pending(self) -> bool:
        return self._engine._temp_command_pending

    def write_adjustment_gate(self, now: datetime, mode: str) -> tuple[str, str | None]:
        """Whether the setpoint may be adjusted now (``SetpointSteering.write_adjustment_gate``)."""
        return self._engine.steering.write_adjustment_gate(now, mode)

    def set_temperature(self, target_f: float, **kwargs: Any) -> Awaitable[HvacCommandResult]:
        """The one setpoint path, with the comfort target: it asks for the adjustments itself."""
        return self._engine._set_temperature(target_f, **kwargs)

    def apply_comfort_band(self, band: ComfortBand, *, reason: str) -> Awaitable[HvacCommandResult | None]:
        return self._engine._apply_comfort_band(band, reason=reason)


class RadiatorStop(EnginePart):
    """The heating runs, the overshoot limiter and the bedtime early stop."""

    def __init__(self, engine: AutomationEngine) -> None:
        super().__init__(engine)
        self.host: RadiatorStopHost = RadiatorStopHost(engine)
        # Issue #1872: the heating runs (hvac_action "heating") of the last hours as [start ISO, end ISO or None while
        # running], so the nat-vent start guard can ask "how many minutes did the house heat in the last 3 h?".
        # Persisted (a restart must not forget the morning's heating); pruned to HEATING_RUNS_KEEP_H.
        self._heating_runs: list[list[str | None]] = []
        # Issue #1775 (phase 4b): set while the heating setpoint has been lowered ahead of bedtime because the radiators
        # keep the room warm (``maybe_stop_heating_early``); the bedtime it stops early for. None = not stopped early.
        self._stop_early_until: datetime | None = None
        # Issue #1956 (Radiant overshoot control, alpha): the overshoot limiter's state, its recent readings and the
        # coordinator's emitter hooks (``el.EmitterAlphaHooks``; None: a bare engine).
        self._limiter: el.LimiterState = el.LimiterState()
        self._limiter_samples: list[tuple[datetime, float]] = []
        self._limiter_check_running: bool = False
        self._emitter_alpha_hooks: el.EmitterAlphaHooks | None = None
        # Issue #1956: Climate Advisor's own latest heating stop on a radiator / underfloor zone (``record_ca_stop``),
        # so the run observer tells it from the thermostat's own stop. None = none recorded.
        self._ca_stop_mark: dict[str, Any] | None = None

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        """The coordinator's facts for a call into this part (``engine_inputs.decide``, Issue #1443)."""
        return self.host.decision_facts(facts)

    @property
    def stop_early_until(self) -> datetime | None:
        """The bedtime the heating was stopped early for."""
        return self._stop_early_until

    def saved_heating_runs(self) -> list[list[str | None]]:
        return [list(run) for run in self._heating_runs]

    def note_heating_state(self, heating: bool, stamp: datetime) -> None:
        """The thermostat reports heating (``hvac_action``) or not at ``stamp`` (Issue #1872): open or close a run.

        Fed by the coordinator's one equipment hook (``day_record.note_equipment_activity``: every thermostat
        event, both sources of a two-source zone, and the cycle's read). Only ``hvac_action`` counts, never the mode."""
        runs = self.__dict__.setdefault("_heating_runs", [])
        running = bool(runs) and runs[-1][1] is None
        iso = stamp.isoformat()
        if heating and not running:
            runs.append([iso, None])
        elif not heating and running:
            runs[-1][1] = iso
        self._prune_heating_runs(stamp)

    def _prune_heating_runs(self, now: datetime) -> None:
        """Drop runs that ended more than ``HEATING_RUNS_KEEP_H`` ago and cap the list (Issue #1872)."""
        now = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
        keep_after = now - timedelta(hours=HEATING_RUNS_KEEP_H)
        kept: list[list[str | None]] = []
        for start, end in self._heating_runs:
            end_dt = _parse_iso_utc(end) if end is not None else None
            if end is not None and (end_dt is None or end_dt < keep_after):
                continue
            kept.append([start, end])
        self._heating_runs = kept[-HEATING_RUNS_MAX:]

    def heating_minutes_in_window(self, now: datetime, hours: float = NAT_VENT_RECENT_HEAT_WINDOW_H) -> float:
        """Minutes of hvac_action heating within ``(now - hours, now]`` (Issue #1872). A run still open counts to
        ``now``. 0.0 with no record (a fresh install, or an upgrade before the first heating run is seen)."""
        # UTC (review A5): a zoneinfo ``now`` minus 3 h is wall-clock arithmetic, 2 or 4 real hours across DST.
        now = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
        window_start = now - timedelta(hours=hours)
        total = 0.0
        for start, end in getattr(self, "_heating_runs", ()):
            start_dt = _parse_iso_utc(start)
            end_dt = _parse_iso_utc(end) if end is not None else now
            if start_dt is None or end_dt is None:
                continue
            lo, hi = max(start_dt, window_start), min(end_dt, now)
            if hi > lo:
                total += (hi - lo).total_seconds() / 60.0
        return total

    # ------------------------------------------------------------------
    # Issue #1956: Radiant overshoot control (alpha) -- the overshoot limiter, a heat-side command adjustment
    # ------------------------------------------------------------------
    # The decision is the pure ``emitter_limiter.decide_limiter``; the gate is the shared write-adjustment gate in
    # heat (``write_adjustment_gate``); the lowering is applied only inside ``_set_temperature_impl``
    # (``command_adjustments`` -> ``limiter_for_write``, its own floor clamp), so every writer keeps it while it is in
    # force. ``temperature`` stays the comfort TARGET everywhere. Observe-only takes the same decisions (Heat
    # Threshold, Target Temperature and the heating group demand show them) and writes nothing. In memory only.

    def emitter_alpha_enabled(self) -> bool:
        """The zone's ``emitter_overshoot_control`` setting is on and its heating is radiators or underfloor."""
        cfg = getattr(self.host, "config", None) or {}
        return bool(cfg.get(CONF_EMITTER_OVERSHOOT_CONTROL, DEFAULT_EMITTER_OVERSHOOT_CONTROL)) and (
            cfg.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) in EMITTER_HEATING_SYSTEMS
        )

    def set_emitter_alpha_hooks(self, hooks: el.EmitterAlphaHooks | None) -> None:
        """The coordinator's radiator / underfloor model sources for Radiant overshoot control (Issue #1956)."""
        self._emitter_alpha_hooks = hooks

    def _alpha_hooks(self) -> el.EmitterAlphaHooks | None:
        return getattr(self, "_emitter_alpha_hooks", None)  # getattr: tests build engines via __new__

    def _record_ca_stop(
        self,
        now: datetime,
        reason: str,
        *,
        drop_at: datetime | None = None,
        predicted_at_drop_f: float | None = None,
    ) -> None:
        """CA stopped the heating itself (``"ca_limiter"`` / ``"ca_early_stop"``): ``record_ca_stop`` (the run
        observer learns the overshoot correction and the early-stop share from it). Never raises."""
        try:
            self.record_ca_stop(now, reason, drop_at=drop_at, predicted_at_drop_f=predicted_at_drop_f)
        except Exception:  # noqa: BLE001 - a run record never breaks a decision
            _LOGGER.debug("record_ca_stop failed", exc_info=True)

    def limiter_for_write(
        self, target_f: float, mode: str, remote_f: float, *, skip_setpoint_sanity_check: bool
    ) -> float:
        """Signed limiter term (internal F, <= 0) for THIS write; 0 unless a heat write on the target the limiter was
        started on while it is in force. A TOU bank write never carries it."""
        st: el.LimiterState = getattr(self, "_limiter", el.LimiterState())
        if not st.active or mode != "heat" or skip_setpoint_sanity_check or st.target_f is None:
            return 0.0
        if abs(float(target_f) - st.target_f) > 0.05:
            return 0.0  # a new target (bedtime, a new band): its writer lands it plain, the next check releases
        floor, _ceiling = self.host.band_edges()
        return el.limiter_term_f(
            target_f=float(target_f), remote_f=float(remote_f), lowered_by_f=st.lowered_by_f, floor_f=floor
        )

    def _heating_run_minutes(self, now: datetime) -> float | None:
        """Minutes of the heating run in progress (the engine's ``_heating_runs``), None when none is open."""
        runs = getattr(self, "_heating_runs", None) or []
        if not runs or runs[-1][1] is not None:
            return None
        start = _parse_iso_utc(runs[-1][0])
        if start is None:
            return None
        return max(0.0, (now.astimezone(UTC) - start).total_seconds() / 60.0)

    def _note_limiter_sample(self, now: datetime, reading: float | None) -> None:
        samples = self.__dict__.setdefault("_limiter_samples", [])
        if reading is not None:
            samples.append((now, float(reading)))
        keep_after = now - timedelta(seconds=el.LIMITER_SAMPLES_KEEP_S)
        samples[:] = [(t, v) for t, v in samples if t > keep_after][-30:]

    def _limiter_inputs(self, now: datetime, gate: str, reason: str | None) -> el.LimiterInputs:
        indoor = self.host.get_indoor_temp_f()
        self._note_limiter_sample(now, indoor)
        samples = self._limiter_samples
        mean5 = el.mean_since(samples, now, el.LIMITER_MEAN_SHORT_S)
        mean10 = el.mean_since(samples, now, el.LIMITER_MEAN_LONG_S)
        live = (
            self.host.hass.states.get(self.host.climate_entity)
            if getattr(self.host, "hass", None) is not None
            else None
        )
        heat_mode = self.host.target_mode == "heat" and getattr(live, "state", None) == "heat"
        target = self.host.target_f if heat_mode else None
        min_run, min_off = el.run_minimums(self.host.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM))
        heating = self.host.live_hvac_action() == "heating"
        hooks = self._alpha_hooks()
        view: el.CoastView | None = None
        k = el.DEFAULT_OVERSHOOT_K
        if hooks is not None and heating and mean5 is not None and not self._limiter.active:
            try:
                view = hooks.coast(mean5, now)
                k = el.clamp_k(hooks.k())
            except Exception:  # noqa: BLE001 - no prediction: no limiter start
                _LOGGER.debug("overshoot limiter: coast view failed", exc_info=True)
                view = None
        return el.LimiterInputs(
            now=now,
            enabled=self.emitter_alpha_enabled(),
            gate_open=gate == "open",
            gate_reason=reason,
            heat_mode=heat_mode,
            heating=heating,
            target_f=float(target) if isinstance(target, (int, float)) else None,
            mean5_f=mean5,
            mean10_f=mean10,
            run_minutes=self._heating_run_minutes(now) if heating else None,
            min_run_min=min_run,
            min_off_min=min_off,
            predicted_peak_f=view.peak_f if view is not None else None,
            coast_min=view.coast_min if view is not None else None,
            k=k,
            confidence=view.confidence if view is not None else None,
        )

    def end_limiter(self, reason: str) -> None:
        """Forget an active limiter without a write of its own (automation is being switched off: the release
        write that follows carries no limiter term). Emits ``overshoot_limit_ended``."""
        st: el.LimiterState = getattr(self, "_limiter", el.LimiterState())
        if not st.active:
            return
        self._limiter = el.LimiterState()
        self._emit_limiter_ended(st, reason, dt_util.now())

    def _emit_limiter_ended(self, before: el.LimiterState, reason: str, now: datetime) -> None:
        minutes = round(seconds_since(before.started_at, now=now) / 60.0, 1) if before.started_at is not None else None
        _LOGGER.info(
            "Overshoot limit ended: reason=%s minutes=%s target=%s observe_only=%s role=%s",
            reason,
            minutes,
            self.host.t(before.target_f) if before.target_f is not None else None,
            self.host.dry_run is True,
            self.host.role,
        )
        if self.host.emit_event_callback:
            self.host.emit_event_callback(
                "overshoot_limit_ended",  # el.EVENT_ENDED (a literal: the Activity renderer coverage guard reads it)
                {
                    "reason": reason,
                    "lowered_by_f": before.lowered_by_f,
                    "minutes": minutes,
                    "target": before.target_f,
                    "observe_only": self.host.dry_run is True,
                },
            )

    async def overshoot_limit_check(self) -> None:
        """One overshoot-limiter decision (Issue #1956), from the coordinator's 5-minute check. Lowers the heat
        setpoint ``LIMITER_LOWER_F`` while the stored heat will carry the room past the target, and puts it back when
        the room has peaked, fallen to the comfort guard or after 4 h. Writes only the comfort target again (the one
        setpoint path applies the term). Observe-only decides the same and writes nothing (dry-run log only)."""
        st: el.LimiterState = getattr(self, "_limiter", el.LimiterState())
        if getattr(self, "_limiter_check_running", False) or self.host.refuse_if_shut_down("overshoot limit check"):
            return
        if not self.emitter_alpha_enabled() and not st.active:
            return
        if self.host.temp_command_pending:
            return  # another writer's setpoint is in flight: the next check decides on what it landed
        self._limiter_check_running = True
        try:
            now = dt_util.now()
            gate, reason = self.host.write_adjustment_gate(now, "heat")
            if gate == "frozen":
                self._note_limiter_sample(now, self.host.get_indoor_temp_f())
                return  # a door/window inside its debounce: hold everything as it is
            inputs = self._limiter_inputs(now, gate, reason)
            decision = el.decide_limiter(st, inputs)
            self._limiter = decision.state
            if decision.action == el.ACTION_START:
                await self._limiter_started(decision.state, inputs)
            elif decision.action == el.ACTION_RELEASE:
                await self._limiter_released(st, str(decision.reason), inputs)
        finally:
            self._limiter_check_running = False

    async def _limiter_started(self, st: el.LimiterState, inputs: el.LimiterInputs) -> None:
        target = st.target_f
        _LOGGER.info(
            "Overshoot limit started: indoor=%s predicted_peak=%s target=%s lowered_by=%s k=%.2f run_min=%.0f "
            "confidence=%s observe_only=%s role=%s",
            self.host.t(inputs.mean5_f) if inputs.mean5_f is not None else None,
            self.host.t(st.predicted_peak_f) if st.predicted_peak_f is not None else None,
            self.host.t(target) if target is not None else None,
            self.host.td(st.lowered_by_f),
            inputs.k,
            inputs.run_minutes or 0.0,
            st.confidence,
            self.host.dry_run is True,
            self.host.role,
        )
        if self.host.emit_event_callback:
            self.host.emit_event_callback(
                "overshoot_limit_started",  # el.EVENT_STARTED (a literal, as above)
                {
                    "lowered_by_f": st.lowered_by_f,
                    "target": target,
                    "indoor": inputs.mean5_f,
                    "predicted_peak": st.predicted_peak_f,
                    "until": st.until.isoformat() if st.until is not None else None,
                    "observe_only": self.host.dry_run is True,
                },
            )
        if target is None:
            return
        if self.host.dry_run is not True:
            self._record_ca_stop(inputs.now, "ca_limiter")
        await self.host.set_temperature(
            float(target),
            reason=_R("reason_overshoot_limit_start", lowering=self.host.tdp(st.lowered_by_f)),
            mode="heat",
        )

    async def _limiter_released(self, before: el.LimiterState, reason: str, inputs: el.LimiterInputs) -> None:
        self._emit_limiter_ended(before, reason, inputs.now)
        # An owner took the thermostat (the gate closed for it), or a new target's writer already landed it plain:
        # that owner's value stands. A window open past its debounce has no owner, so it gets one plain write.
        owner_writes = reason in (el.END_TARGET_CHANGED, el.END_NOT_HEATING_MODE) or (
            reason.startswith(el.END_GATE) and reason != f"{el.END_GATE}:window_open"
        )
        if owner_writes or before.target_f is None:
            return
        await self.host.set_temperature(
            float(before.target_f),
            reason=_R("reason_overshoot_limit_end"),
            mode="heat",
        )

    def coast_adjustment_view(self, now: datetime | None = None) -> dict[str, Any] | None:
        """While the alpha is on and the heating is being let to coast: ``{"reason": "overshoot" | "bedtime",
        "lowered_by_f", "until", "heat_f"}`` (internal F; ``heat_f`` is the heat target the house is held to now),
        else None. The one answer behind the Heat Threshold, Target Temperature and heating group demand (Issue #1956
        v4: hardware Climate Advisor does not drive follows these). A pure read; never with the alpha off."""
        if not self.emitter_alpha_enabled():
            return None
        now = now or dt_util.now()
        st: el.LimiterState = getattr(self, "_limiter", el.LimiterState())
        if st.active and st.target_f is not None:
            floor, _ceiling = self.host.band_edges()
            heat = max(st.target_f - st.lowered_by_f, floor - el.LIMITER_LOWER_F)
            return {
                "reason": el.REASON_OVERSHOOT,
                "lowered_by_f": round(st.target_f - heat, 2),
                "until": st.until.isoformat() if st.until is not None else None,
                "heat_f": heat,
            }
        if self.stop_early_active(now):
            c = self.host.classification
            until = self._stop_early_until
            if c is None or until is None or c.hvac_mode != "heat":
                return None
            aggressive = bool(self.host.config.get("aggressive_savings", False))
            day = select_comfort_band(
                c,
                self.host.config,
                occupancy_mode=self.host.occupancy_mode,
                in_sleep_window=False,
                aggressive_savings=aggressive,
            )
            sleep = select_comfort_band(
                c,
                self.host.config,
                occupancy_mode=self.host.occupancy_mode,
                in_sleep_window=True,
                aggressive_savings=aggressive,
            )
            return {
                "reason": el.REASON_BEDTIME,
                "lowered_by_f": round(max(0.0, day.floor - sleep.floor), 2),
                "until": until.isoformat(),
                "heat_f": sleep.floor,
            }
        return None

    def record_ca_stop(
        self,
        t: datetime | float,
        reason: str,
        *,
        drop_at: datetime | float | None = None,
        predicted_at_drop_f: float | None = None,
    ) -> None:
        """A writer of Climate Advisor's own heating stop on a radiator / underfloor zone says so (Issue #1956).

        ``reason`` is ``"ca_early_stop"`` (the bedtime early stop) or ``"ca_limiter"`` (the overshoot limiter); call it
        when the lowered setpoint is written. The run observer (``emitter_runs``) labels the next off edge within 15
        minutes with it. For an early stop, ``drop_at`` (the scheduled drop, e.g. bedtime) and ``predicted_at_drop_f``
        (the room the model expected there when stopping) let it measure the drop residual that steers the early-stop
        fraction. Record only: nothing here changes what the engine does. An unknown reason is ignored."""
        from .emitter_runs import CA_STOP_REASONS  # noqa: PLC0415 - keep the engine's import list unchanged

        if reason not in CA_STOP_REASONS:
            _LOGGER.debug("record_ca_stop: unknown reason %r ignored", reason)
            return

        def _ts(v: datetime | float | None) -> float | None:
            if isinstance(v, datetime):
                return v.timestamp()
            return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) else None

        at = _ts(t)
        if at is None:
            return
        pred = predicted_at_drop_f
        self._ca_stop_mark = {
            "t": at,
            "reason": reason,
            "drop_at": _ts(drop_at),
            "pred_f": float(pred) if isinstance(pred, int | float) and math.isfinite(pred) else None,
        }

    def ca_stop_mark(self) -> dict[str, Any] | None:
        """Climate Advisor's latest own heating stop (``record_ca_stop``), or None. A copy."""
        mark = getattr(self, "_ca_stop_mark", None)  # getattr: tests build engines via __new__
        return dict(mark) if isinstance(mark, dict) else None

    def stop_early_active(self, now: datetime) -> bool:
        """True from the moment the heating setpoint was lowered ahead of bedtime until that bedtime (Issue #1775,
        phase 4b). While true, the sleep band is the band in force (``apply_classification`` and every reader)."""
        until = getattr(self, "_stop_early_until", None)  # getattr: tests build engines via __new__
        return until is not None and now < until

    def reconcile_stop_early(self, now: datetime, *, source_changed: bool = False) -> str | None:
        """After the bedtime or the heat source changed: None (no early turn-down), "restarted" or "kept" (#890, #1546).

        An early turn-down is armed until the bedtime it was started for. When the next bedtime is now LATER than that
        (compared as moments, so 23:30 -> 00:30 counts, #1376), the sleep band would end before the real bedtime and the
        heat would run: the turn-down is forgotten and the next 5-minute check decides again. A bedtime that moved
        earlier leaves it in place (the sleep window starts at the new bedtime anyway).

        ``source_changed`` (Issue #1546, part 2: the Heat source selector changed): the turn-down was started on the old
        source's after-heat. It stays only while the source now planned from still carries the room to that bedtime
        (``_stop_early_still_carries``); a forced-air source, or one whose after-heat is shorter than the time left,
        ends it, so the day band holds the room until bedtime again.
        """
        if not self.stop_early_active(now):
            return None
        new_bed = self.host.next_bedtime(now)
        until = self._stop_early_until
        if new_bed is not None and until is not None and new_bed > until:
            self._stop_early_until = None
            return "restarted"
        if source_changed and not self._stop_early_still_carries(now):
            self._stop_early_until = None
            return "restarted"
        return "kept"

    def _stop_early_still_carries(self, now: datetime) -> bool:
        """True when the house model planned from now (``_control_stepper``) says the heat still stored carries the
        room to the bedtime the early turn-down was started for, judged as ``maybe_stop_heating_early`` judges a start
        (``emitter_stop_early_minutes`` against the day band's floor, from the room now). Never raises."""
        try:
            until = self._stop_early_until
            stepper = self._early_stop_stepper()
            c = self.host.classification
            indoor = self.host.get_indoor_temp_f()
            if until is None or c is None or indoor is None or stepper is None:
                return False
            day_band = select_comfort_band(
                c,
                self.host.config,
                occupancy_mode=self.host.occupancy_mode,
                in_sleep_window=False,
                aggressive_savings=bool(self.host.config.get("aggressive_savings", False)),
            )
            minutes_left = (until - now).total_seconds() / 60.0
            early = self._early_stop_minutes(
                stepper,
                indoor=indoor,
                comfort_floor=day_band.floor,
                outdoor_at=lambda _t: self.host.last_outdoor_temp,
                now=now,
                minutes_to_drop=minutes_left,
            )
            return early > 0.0 and minutes_left <= early
        except Exception:  # noqa: BLE001 - unknown: the day band holds the room (never colder than planned)
            return False

    def _early_stop_stepper(self) -> Any:
        """The house model the bedtime early stop reads, or None (no early stop): the primary engine's stepper when it
        carries the emitter fields (the radiator / underfloor model as primary, Issue #1775 phase 4b), else, with
        Radiant overshoot control on (Issue #1956, any engine), the radiator / underfloor model's own stepper."""
        stepper = self.host.control_stepper()
        if stepper is not None and getattr(stepper, "step_heat", None) is not None:
            return stepper
        hooks = self._alpha_hooks()
        if hooks is None or not self.emitter_alpha_enabled():
            return None
        try:
            alt = hooks.stepper()
        except Exception:  # noqa: BLE001 - no model: no early stop
            return None
        return alt if alt is not None and getattr(alt, "step_heat", None) is not None else None

    def _early_stop_fraction(self) -> float:
        """The share of the expected coast the bedtime early stop uses (0.75; the coordinator's learned value)."""
        hooks = self._alpha_hooks()
        if hooks is None:
            return el.DEFAULT_EARLY_STOP_FRACTION
        try:
            return el.clamp_fraction(hooks.fraction())
        except Exception:  # noqa: BLE001 - the default share
            return el.DEFAULT_EARLY_STOP_FRACTION

    def _early_stop_minutes(
        self,
        stepper: Any,
        *,
        indoor: float,
        comfort_floor: float,
        outdoor_at: Callable[[datetime], float | None],
        now: datetime,
        minutes_to_drop: float,
    ) -> float:
        """``emitter_stop_early_minutes`` with the zone's numbers (Issue #1956): 0.75 of the coast, at most 90 min
        (radiators) / 60 min (underfloor), the room never more than min(learned swing, 1 F) under the floor."""
        swing = self.host.control_model().get("swing_heat_f")
        return emitter_stop_early_minutes(
            stepper,
            indoor=indoor,
            comfort_floor=comfort_floor,
            tolerance_f=el.early_stop_tolerance_f(swing, THERMAL_SWING_DEFAULT_F),
            outdoor_at=outdoor_at,
            now=now,
            minutes_to_drop=minutes_to_drop,
            max_early=el.early_stop_cap_minutes(self.host.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM)),
            fraction=self._early_stop_fraction(),
        )

    async def maybe_stop_heating_early(
        self, now: datetime, outdoor_at: Callable[[datetime], float | None] | None = None
    ) -> bool:
        """Lower the heating setpoint a little before bedtime when the radiators / floor will carry the room (Issue
        #1775, phase 4b). Returns True when the sleep band was armed early.

        Occupant view: on a radiator or underfloor home using the Radiator / underfloor model, the boiler stopping at
        bedtime leaves the room warming for half an hour or more. So the setback starts that many minutes before the
        scheduled bedtime and the room is as warm at bedtime as it would have been, with less heat spent. Called from
        the coordinator's existing 5-minute check, and the bedtime handler itself is untouched: this only brings the
        same sleep band forward.

        Only on a heating day, awake, with the day band holding its floor and the sleep band lower (a real setback),
        no gate deferring (occupancy, override, door pause, nat-vent / fan, a time-of-use bank), and the primary
        engine's stepper carrying the emitter fields; ``thermal_lead_time.emitter_stop_early_minutes`` bounds the lead
        (at most 90 minutes) and refuses it when the room would fall under the comfort floor before bedtime. Forced
        air, v4 and v3 have no emitter fields, so the answer is always "no" there."""
        c = self.host.classification
        if c is None or c.hvac_mode != "heat" or self.stop_early_active(now) or _in_sleep_window(now, self.host.config):
            return False
        bed = self.host.next_bedtime(now)
        if bed is None:
            return False
        minutes_to_drop = (bed - now).total_seconds() / 60.0
        if minutes_to_drop > el.early_stop_cap_minutes(
            self.host.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM)
        ):
            return False
        stepper = self._early_stop_stepper()
        if stepper is None:
            return False
        if self.host.tou_precondition_active(now):
            return False
        # An occupant's change that is not confirmed yet is theirs to keep (#1119, as bedtime / wake-up / pre-cool and
        # apply_classification): writing the sleep setpoint now would be read by the confirm timer as the automation
        # value and drop the change. A dashboard Resume restore in flight is the one writer too (#1312).
        if self.host.scheduled_routine_waits_for_pending_override("bedtime setback (early)"):
            return False
        if self.host.resume_restore_pending:
            return False
        await self.host.sync_paused_by_door_with_live_sensors()  # #620, as the other scheduled routines
        gate = decide_scheduled_band_gate(
            occupancy_mode=self.host.occupancy_mode,
            manual_override_active=self.host.manual_override_active,
            paused_by_door=self.host.paused_by_door,
            natural_vent_active=self.host.natural_vent_active,
            whf_owns_hvac=self.host.whf_owns_hvac(),
        )
        if gate != ScheduledBandGate.PROCEED:
            return False
        aggressive = bool(self.host.config.get("aggressive_savings", False))
        day_band = select_comfort_band(
            c,
            self.host.config,
            occupancy_mode=self.host.occupancy_mode,
            in_sleep_window=False,
            aggressive_savings=aggressive,
        )
        sleep_band = select_comfort_band(
            c,
            self.host.config,
            occupancy_mode=self.host.occupancy_mode,
            in_sleep_window=True,
            aggressive_savings=aggressive,
        )
        if day_band.active != "floor" or not sleep_band.floor < day_band.floor:
            return False
        indoor = self.host.get_indoor_temp_f()
        if indoor is None:
            return False
        early = self._early_stop_minutes(
            stepper,
            indoor=indoor,
            comfort_floor=day_band.floor,
            outdoor_at=outdoor_at if outdoor_at is not None else (lambda _t: self.host.last_outdoor_temp),
            now=now,
            minutes_to_drop=minutes_to_drop,
        )
        if early <= 0.0 or minutes_to_drop > early:
            return False
        _LOGGER.info(
            "Bedtime setback starting early: radiator / underfloor model, the room keeps warming about %.0f min after "
            "the heating stops; bedtime in %.0f min, indoor %.1f F, sleep floor %.1f F",
            early,
            minutes_to_drop,
            indoor,
            sleep_band.floor,
        )
        self._stop_early_until = bed
        if (
            self.host.dry_run is not True
        ):  # Issue #1956: the run records keep this coast as CA's stop, with its prediction
            self._record_ca_stop(
                now,
                "ca_early_stop",
                drop_at=bed,
                predicted_at_drop_f=emitter_room_at_drop(
                    stepper,
                    indoor=indoor,
                    outdoor_at=outdoor_at if outdoor_at is not None else (lambda _t: self.host.last_outdoor_temp),
                    now=now,
                    minutes_to_drop=minutes_to_drop,
                ),
            )
        await self.host.apply_comfort_band(
            sleep_band,
            reason=_R(
                "reason_bedtime_sleep_band",
                floor=self.host.band_num(sleep_band.floor),
                ceiling=self.host.band_num(sleep_band.ceiling),
            ),
        )
        return True

    def restore_heating_runs(self, raw: Any) -> None:
        """Restore the persisted heating runs (Issue #1872), validated. A run still open at shutdown is closed at the
        last time heating was seen (``_last_hvac_heating_active``): the outage is not counted as heating; the first
        live read reopens it if the burner is still on."""
        runs: list[list[str | None]] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            start, end = item
            if _parse_iso_utc(start) is None or (end is not None and _parse_iso_utc(end) is None):
                continue
            runs.append([start, end])
        if runs and runs[-1][1] is None:
            last_seen = self.host.last_hvac_heating_active
            start_dt, seen_dt = _parse_iso_utc(runs[-1][0]), _parse_iso_utc(last_seen)
            runs[-1][1] = (
                last_seen if seen_dt is not None and start_dt is not None and seen_dt >= start_dt else runs[-1][0]
            )
        self._heating_runs = runs[-HEATING_RUNS_MAX:]
