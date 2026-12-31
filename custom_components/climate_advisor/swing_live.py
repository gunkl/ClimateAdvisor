"""How far the room drifts around the thermostat's setpoint in the running zone: the swing and the overshoot.

Occupant view: a thermostat starts the equipment a little past the setpoint and stops it a little beyond (the swing,
Issue #1234), and the room keeps going for a while after the stop (the overshoot or "coast", Issue #1233). Knowing both
keeps Climate Advisor from calling normal behaviour a comfort problem.

``swing`` judges one cycle and one overshoot. This part follows the thermostat's real starts and stops and the room
sensor, and hands what counts to the learning engine. It never commands anything.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import TEMP_SOURCE_CLIMATE_FALLBACK
from .hvac_action import is_hvac_compressor_active
from .swing import (
    build_swing_audit_record,
    coast_feed,
    coast_thermostat_event,
    evaluate_swing_cycle,
    setpoint_or_mode_changed,
    whole_degree_resolution_f,
)
from .time_utils import seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class SwingHost(ZoneHost):
    """What only this part asks of its zone."""

    def learning_indoor_f(self) -> float | None:
        """The room reading learning may use, None while learning is excluded."""
        return self._c.learning_pause.indoor_f()


class SwingLive(ZonePart):
    """One zone's open swing cycles and overshoot windows. Event loop only.

    Nothing here is saved: a restart drops what is open and counts as a setpoint change (Issue #1256).
    """

    host: SwingHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = SwingHost(coordinator)
        # Open heat/cool cycles awaiting their off-transition ("heat"/"cool" -> candidate dict)
        self._cycles: dict[str, dict[str, Any]] = {}
        self._last_off_ts: dict[str, datetime] = {}  # "heat"/"cool" -> last real off-edge (flap guard)
        # When the thermostat's setpoint or HVAC mode last changed
        self._last_setpoint_change_ts: datetime | None = None
        # Issue #1233: open coast windows ("heat"/"cool" -> {ts, off_indoor_f, extreme_f, setpoint_f, n_post, off_dt}):
        # after an equipment stop we watch how far the room keeps going until the next on-edge, a setpoint/mode
        # change or THERMAL_COAST_MAX_S.
        self._coasts: dict[str, dict[str, Any]] = {}

    # ---- what was learned ----

    def learned(self) -> tuple[float | None, float | None]:
        """The learned ``(swing_heat_f, swing_cool_f)`` in degF; ``None`` for a direction not learned yet (#1258)."""
        learning = getattr(self.host, "learning", None)
        if learning is None:
            return None, None
        try:
            model = learning.get_thermal_model() or {}
        except Exception:
            return None, None

        def _num(value: Any) -> float | None:
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        return _num(model.get("swing_heat_f")), _num(model.get("swing_cool_f"))

    # ---- windows dropped from outside ----

    def drop_coasts(self) -> list[str]:
        """Forget the open overshoot windows unrecorded; the modes that had one, for the log."""
        dropped = sorted(self._coasts)
        self._coasts.clear()
        return dropped

    def drop_open(self) -> list[str]:
        """Forget the open swing cycles too, unrecorded (Issue #1545). Answers as ``drop_coasts``."""
        self._cycles.clear()
        return self.drop_coasts()

    # ---- swing cycles ----

    def stamp_startup(self, now: datetime) -> None:
        """Treat startup as a setpoint change for swing sampling (Issue #1256).

        ``_last_setpoint_change_ts`` is in memory only, so after a restart a setpoint change made just
        before it was unknown and the next on-edge inside ``THERMAL_SWING_SETPOINT_CHANGE_WINDOW_S`` was
        learned as hysteresis when it was the command jump. Stamping at setup excludes that one edge:
        at most one legitimate sample is lost per restart and a jump is never accepted. The same age
        also keeps a stop inside the window from opening a coast window (``coast_stop_was_commanded``).
        """
        self._last_setpoint_change_ts = now

    def _note_setpoint_change(self, old_state: Any, new_state: Any, now: datetime) -> bool:
        """Stamp when the thermostat's setpoint or HVAC mode last changed (Issue #1234).

        Both are commands (CA's or the occupant's) that can start equipment at once from wherever
        the room is, so an on-transition shortly after is a jump, not the thermostat's hysteresis.
        Returns True when this event carried such a change (Issue #1233: it also ends a coast window).
        """
        changed = setpoint_or_mode_changed(
            old_state.state, old_state.attributes.get, new_state.state, new_state.attributes.get
        )
        if changed:
            self._last_setpoint_change_ts = now
        return changed

    async def async_note_edges(self, old_state: Any, new_state: Any) -> None:
        """Open/close swing-sample cycles on REAL ``hvac_action`` edges only (Issue #1234).

        On a heating/cooling start: remember the setpoint and the finest indoor reading of the
        thermostat's own temperature. On the matching stop: judge the cycle with the shared pure
        ``swing.evaluate_swing_cycle`` and record the sample in the learning engine. Independent
        of the k_active observation pipeline (a rejected k fit no longer drops the sample), and
        a mode-fallback "phantom" session never has a real edge, so it never opens a cycle.

        Issue #1233: the same edges drive the coast window (how far the room keeps going after the
        equipment stops), which is recorded apart from the swing. Never raises: a bug here must not
        break override detection.
        """
        try:
            now = dt_util.now()
            changed = self._note_setpoint_change(old_state, new_state, now)
            old_action = str(old_state.attributes.get("hvac_action", "")).lower()
            new_action = str(new_state.attributes.get("hvac_action", "")).lower()
            dirs = {"heating": "heat", "cooling": "cool"}
            old_dir = dirs.get(old_action) if is_hvac_compressor_active(old_action) else None
            new_dir = dirs.get(new_action) if is_hvac_compressor_active(new_action) else None
            if self.host.learning_exclusion(now):
                # Issue #1545: paused / learning off / recalibrating: no swing or coast window opens, and one still open
                # is dropped unrecorded (the setpoint-change stamp above is kept). The off edge is still stamped, so the
                # short-restart guard (seconds_since_previous_off) works for the first start after learning resumes.
                if old_dir is not None and old_dir != new_dir:
                    self._last_off_ts[old_dir] = now
                self._coasts.clear()
                self._cycles.clear()
                return
            # Coast windows (Issue #1233): the start/end rules live in swing.coast_thermostat_event (shared with
            # tools/swing_audit.py). Applied here, before any await, so an interleaved event sees them settled.
            since_change = (
                seconds_since(self._last_setpoint_change_ts, now=now)
                if self._last_setpoint_change_ts is not None
                else None
            )
            coast_saved = self._record_coast(
                coast_thermostat_event(
                    self._coasts,
                    now=now,
                    reading=self.host.learning_indoor_f(),
                    changed=changed,
                    old_dir=old_dir,
                    new_dir=new_dir,
                    seconds_since_setpoint_change=since_change,
                    off_setpoint_f=self.host.thermostat_setpoint(new_state, old_dir) if old_dir else None,
                )
            )
            if old_dir == new_dir:
                if coast_saved:
                    await self.host.executor_job(self.host.learning.save_state)
                return
            if old_dir is not None:
                self._last_off_ts[old_dir] = now
                await self._close_cycle(old_dir, new_state, now)
            if new_dir is not None:
                indoor = self.host.learning_indoor_f()
                setpoint = self.host.thermostat_setpoint(new_state, new_dir)
                since = (
                    seconds_since(self._last_setpoint_change_ts, now=now)
                    if self._last_setpoint_change_ts is not None
                    else None
                )
                last_off = self._last_off_ts.get(new_dir)
                self._cycles[new_dir] = {
                    "ts": now.isoformat(),
                    "setpoint_f": setpoint,
                    "on_indoor_f": indoor,
                    "seconds_since_setpoint_change": since,
                    "seconds_since_previous_off": seconds_since(last_off, now=now) if last_off is not None else None,
                    "resolution_f": self._reading_resolution_f(),
                    "indoor_entity": self.host.primary_indoor_entity(),
                }
            # Persist a closed coast window only now: an await before the swing state above is settled
            # would let the next thermostat event run first and lose this edge (Issue #1233).
            if coast_saved:
                await self.host.executor_job(self.host.learning.save_state)
        except Exception:  # noqa: BLE001 - diagnostic learning must never break the listener
            _LOGGER.warning("Swing sampling edge handling failed", exc_info=True)

    async def _close_cycle(self, mode: str, new_state: Any, now: datetime) -> None:
        """Judge the cycle that just ended; keep its inputs and verdict, and its sample if it earned one."""
        cand = self._cycles.pop(mode, None)
        if cand is None or self.host.learning_exclusion(now):  # Issue #1545: excluded at the stop: nothing is recorded
            return
        off_indoor = self.host.learning_indoor_f()
        unit = self.host.config.get("temp_unit", "fahrenheit")
        verdict = evaluate_swing_cycle(
            mode=mode,
            ts=cand["ts"],
            setpoint_f=cand["setpoint_f"],
            on_indoor_f=cand["on_indoor_f"],
            off_indoor_f=off_indoor,
            off_setpoint_f=self.host.thermostat_setpoint(new_state, mode),
            seconds_since_setpoint_change=cand["seconds_since_setpoint_change"],
            resolution_f=cand["resolution_f"],
            seconds_since_previous_off=cand.get("seconds_since_previous_off"),
            reading_unit=unit,
        )
        # Issue #1233: every judged cycle is kept with its inputs, accepted or not.
        record = build_swing_audit_record(
            mode,
            verdict,
            ts=cand["ts"],
            setpoint_f=cand["setpoint_f"],
            setpoint_age_s=cand["seconds_since_setpoint_change"],
            on_indoor_f=cand["on_indoor_f"],
            off_indoor_f=off_indoor,
            indoor_entity=cand.get("indoor_entity"),
            resolution_f=cand["resolution_f"],
            reading_unit=unit,
            since_prev_off_s=cand.get("seconds_since_previous_off"),
        )
        before = (self.host.learning.get_thermal_model() or {}).get(f"swing_{mode}_f")
        self.host.learning.record_swing_audit(mode, record)
        if verdict.sample is not None:
            self.host.learning.record_swing_sample(mode, verdict.sample)
        await self.host.executor_job(self.host.learning.save_state)
        if verdict.sample is None:
            _LOGGER.debug(
                "Swing sample rejected: zone=%s mode=%s reason=%s setpoint=%s setpoint_age_s=%s on=%s off=%s source=%s",
                self.host.log_id,
                mode,
                verdict.reason,
                record["setpoint_f"],
                record["setpoint_age_s"],
                record["on_indoor_f"],
                record["off_indoor_f"],
                record["indoor_entity"],
            )
            return
        model = self.host.learning.get_thermal_model() or {}
        # record_swing_sample() created the cache, but not necessarily still: the awaited save_state above lets
        # learning.reset("thermal_model") (service, executor thread) set it to None. Read it again here and say so
        # in the log instead of failing the handler (Issue #1645).
        _cache_now = self.host.learning._state.thermal_model_cache
        _sample_count: int | str = (
            len(_cache_now.get(f"swing_{mode}_samples") or []) if _cache_now is not None else "unknown (model reset)"
        )
        _LOGGER.info(
            "Swing sample accepted: zone=%s mode=%s value=%.2f setpoint=%.1f setpoint_age_s=%s on=%.2f off=%.2f"
            " source=%s resolution=%.1f off_point=%s median %s->%s (n=%s)",
            self.host.log_id,
            mode,
            verdict.sample["value_f"],
            verdict.sample["setpoint_f"],
            record["setpoint_age_s"],
            verdict.sample["on_indoor_f"],
            verdict.sample["off_indoor_f"],
            record["indoor_entity"],
            verdict.sample["resolution_f"],
            verdict.sample["off_point_f"],
            before,
            model.get(f"swing_{mode}_f"),
            _sample_count,
        )

    # ---- overshoot: the peak after heating stops, the trough after cooling stops (Issue #1233) ----

    def feed_coast(self, now: datetime) -> bool:
        """A dedicated indoor sensor ticked: fold its reading into the open coast windows (``swing.coast_feed``).

        Returns True when a window closed and changed the learning cache (caller persists).
        """
        if not self._coasts:
            return False
        if self.host.learning_exclusion():  # Issue #1545: excluded: an open window is dropped, none is fed
            self._coasts.clear()
            return False
        return self._record_coast(coast_feed(self._coasts, now, self.host.learning_indoor_f()))

    def _record_coast(self, closed: list) -> bool:
        """Log and record the coast windows the shared driver closed. True when a sample was recorded."""
        recorded = False
        for mode, ended_by, verdict in closed:
            if verdict.sample is None:
                _LOGGER.debug(
                    "Coast sample skipped: zone=%s mode=%s reason=%s ended_by=%s",
                    self.host.log_id,
                    mode,
                    verdict.reason,
                    ended_by,
                )
                continue
            self.host.learning.record_coast_sample(mode, verdict.sample)
            recorded = True
            _LOGGER.info(
                "Coast sample recorded: zone=%s mode=%s coast=%.2f past_setpoint=%s off=%.2f %s=%.2f n_post=%d"
                " ended_by=%s",
                self.host.log_id,
                mode,
                verdict.sample["coast_f"],
                verdict.sample["past_setpoint_f"],
                verdict.sample["off_indoor_f"],
                "peak" if mode == "heat" else "trough",
                verdict.sample["extreme_f"],
                verdict.sample["n_post"],
                ended_by,
            )
        return recorded

    def _reading_resolution_f(self) -> float:
        """SOURCE-implied granularity of the primary indoor reading (a fallback only).

        ``swing.summarize_swing_samples`` infers the real granularity from the readings themselves
        (``infer_resolution_f``, in the configured unit) once there are enough distinct ones; this
        value is used only before that: a configured sensor / input_number is taken as fine, the
        climate_fallback ``current_temperature`` as one whole degree of the configured unit.
        """
        if self.host.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) != TEMP_SOURCE_CLIMATE_FALLBACK:
            return 0.0
        if self.host.indoor_reading().companion_entity:  # Issue #1230 R1b: the finer sensor is in use
            return 0.0
        return whole_degree_resolution_f(self.host.config.get("temp_unit", "fahrenheit"))
