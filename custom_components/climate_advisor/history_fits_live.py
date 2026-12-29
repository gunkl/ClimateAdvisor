"""Learning from the chart history in the running zone: how fast the house drifts, airs out and warms in the sun.

Occupant view: the first time a version that learns something new starts, it learns from the last weeks at once
instead of waiting for new nights. After that every night with the equipment off, every airing and every sunny day adds
a little.

``history_fits`` holds the pure estimators. This part picks the stretches out of the chart history, gives the results
to the learning engine and remembers which one-time runs are done. The live observations say when a stretch has ended.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import ventilation as vent_input
from .const import (
    THERMAL_CHART_LOG_PASSIVE_MIN_MINUTES,
    THERMAL_CHART_LOG_VENT_MIN_MINUTES,
    THERMAL_SOLAR_PHASE_ALPHA,
    THERMAL_SOLAR_PHASE_MIN_ENTRIES,
)
from .history_fits import (
    entry_hour,
    estimate_ac_duty_solar_phase,
    estimate_solar_phase_offset,
    is_ac_duty_solar_day,
    passive_endpoint_estimate,
    select_estimator,
    vent_endpoint_estimate,
    ventilation_row_states,
)
from .learning import compute_k_passive_blocks
from .learning_exclusion import reasons_from_row
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .chart_log import ChartStateLog
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class HistoryHost(ZoneHost):
    """What only this part asks of its zone."""

    @property
    def chart_log(self) -> ChartStateLog | None:
        """The chart's history; None for a zone built without its files (tests, tools)."""
        return getattr(self._c, "_chart_log", None)


class HistoryFitsLive(ZonePart):
    """One zone's fits over the chart history, and which one-time runs are done. Event loop only."""

    host: HistoryHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = HistoryHost(coordinator)
        self._first_run = True  # until the first cycle after a start
        # Chart_log endpoint estimator backfill flags (Issue #137)
        self._passive_k_backfilled = False  # True after chart_log passive windows processed
        # Issue #587: renamed from _vent_k_backfilled/_vent_k_backfill_v2 — deliberate,
        # not just additive. Reusing the old flag name would make an in-place upgrade
        # silently skip re-backfilling under the new narrower (fan-off-only) definition.
        # The rename forces a fresh one-time 30-day backfill under the new filter on
        # upgrade, which is desirable and costs nothing (backfill is idempotent).
        self._vent_window_k_backfilled = False  # True after vent_window_decay backfill processed
        self._vent_fan_k_backfilled = False  # True after vent_fan_decay backfill processed
        # Dual-estimator backfill flags (v2): runs block-OLS alongside endpoint estimator
        self._passive_k_backfill_v2 = False
        self._vent_window_k_backfill_v2 = False
        self._vent_fan_k_backfill_v2 = False
        # Issue #1505: one-time re-learn of both vent rates under the physical-fan / settle rules
        self._vent_k_relearn_1505 = False
        self._solar_phase_backfill = False  # Issue #147
        self._solar_phase_ac_backfill = False  # Issue #312: AC duty cycle estimator
        # Periodic daily re-fit tracker (Issue #310): date of last incremental fit
        self._last_solar_phase_fit_date: date | None = None

    # ---- life cycle ----

    def load(self, state: Mapping[str, Any]) -> None:
        """Issue #1358: restored on any restart, not only a same-day one."""
        from .coordinator import _restored_part

        self._passive_k_backfilled = bool(state.get("passive_k_backfilled", False))
        # Issue #587: new flag names (not vent_k_backfilled) — see __init__ comment.
        self._vent_window_k_backfilled = bool(state.get("vent_window_k_backfilled", False))
        self._vent_fan_k_backfilled = bool(state.get("vent_fan_k_backfilled", False))
        self._passive_k_backfill_v2 = bool(state.get("passive_k_backfill_v2", False))
        self._vent_window_k_backfill_v2 = bool(state.get("vent_window_k_backfill_v2", False))
        self._vent_fan_k_backfill_v2 = bool(state.get("vent_fan_k_backfill_v2", False))
        self._vent_k_relearn_1505 = bool(state.get("vent_k_relearn_1505", False))
        self._solar_phase_backfill = bool(state.get("solar_phase_backfill", False))
        self._solar_phase_ac_backfill = bool(state.get("solar_phase_ac_backfill", False))
        with _restored_part("solar fit date"):
            stored = state.get("last_solar_phase_fit_date")
            self._last_solar_phase_fit_date = date.fromisoformat(stored) if stored else None

    def save(self) -> dict[str, Any]:
        """The keys these flags have always had in the zone's saved state."""
        fitted = self._last_solar_phase_fit_date
        return {
            "passive_k_backfilled": self._passive_k_backfilled,
            "vent_window_k_backfilled": self._vent_window_k_backfilled,
            "vent_fan_k_backfilled": self._vent_fan_k_backfilled,
            "passive_k_backfill_v2": self._passive_k_backfill_v2,
            "vent_window_k_backfill_v2": self._vent_window_k_backfill_v2,
            "vent_fan_k_backfill_v2": self._vent_fan_k_backfill_v2,
            "vent_k_relearn_1505": self._vent_k_relearn_1505,
            "solar_phase_backfill": self._solar_phase_backfill,
            "solar_phase_ac_backfill": self._solar_phase_ac_backfill,
            "last_solar_phase_fit_date": fitted.isoformat() if fitted else None,
        }

    # ---- when to learn ----

    def first_cycle(self) -> None:
        """First cycle after a restart: run the one-time chart_log backfills.

        No in-flight thermal observation is recovered (Issue #1437): observations are never persisted,
        so a run in progress at a restart is learned from only after it (see
        ``_initialize_hvac_session_from_current_state``).

        Split out of the cycle so it also runs when no forecast exists during a weather outage (Issue #1337);
        none of it reads weather data.
        """
        # Startup safety: on first run, skip override detection — coalescing window handles it (Issue #321)
        if self._first_run:
            self._first_run = False
            # Issue #1437: no in-flight observation is recovered here. A run in progress at a restart is
            # learned from only after the restart (the Issue #96 late start opens a fresh observation), by
            # design: the thermostat keeps running while HA is down and CA cannot see whether the run stopped
            # and restarted, so a fit across that blind gap would be invalid.

            # Chart_log endpoint estimator backfill (Issue #137): run once on first startup
            # after the new code is deployed. The chart_log is loaded in __init__ so entries
            # are already available. Flags survive restart so backfill runs exactly once.
            # Issue #1545: not while a pause / the learning option blocks the fits (the flags stay unset: it runs at a
            # later start); the rows written while excluded are skipped by ``_learning_rows``.
            self.run_backfills()

    def run_backfills(self) -> None:
        """The one-shot chart_log backfills of the first poll after an upgrade (Issues #137, #587, #1505, #310, #312).

        Issue #1545: not while a pause / the learning option blocks the fits. The one-shot flags stay unset, so each
        backfill runs at a later start; rows written while excluded are skipped by ``_learning_rows``."""
        if self.host.learning_fits_blocked():
            return
        if not self._passive_k_backfilled:
            self.fit_passive(backfill=True)
            self._passive_k_backfilled = True
            _LOGGER.info("chart_log_endpoint: passive k_passive backfill complete")
        if not self._vent_window_k_backfilled:
            self.fit_windows(backfill=True)
            self._vent_window_k_backfilled = True
            _LOGGER.info("chart_log_endpoint: vent_window k_vent_window backfill complete")
        if not self._vent_fan_k_backfilled:
            self.fit_fan(backfill=True)
            self._vent_fan_k_backfilled = True
            _LOGGER.info("chart_log_endpoint: vent_fan k_vent_fan backfill complete (Issue #587)")
        if not self._passive_k_backfill_v2:
            self.fit_passive(backfill=True)
            self._passive_k_backfill_v2 = True
            _LOGGER.info("chart_log_endpoint v2: passive k_passive dual-estimator backfill complete")
        if not self._vent_window_k_backfill_v2:
            self.fit_windows(backfill=True)
            self._vent_window_k_backfill_v2 = True
            _LOGGER.info("chart_log_endpoint v2: vent_window k_vent_window dual-estimator backfill complete")
        if not self._vent_fan_k_backfill_v2:
            self.fit_fan(backfill=True)
            self._vent_fan_k_backfill_v2 = True
            _LOGGER.info("chart_log_endpoint v2: vent_fan k_vent_fan dual-estimator backfill complete (Issue #587)")
        if not self._vent_k_relearn_1505:
            # Issue #1505: the stored windows-only and fan rates were learned with a paused session counted
            # as "fan on", from daytime stretches and the hour after the fan stopped, then only nudged 5% a
            # fit, so they never recover on their own. Drop those fits and re-learn both rates once from the
            # last 90 days of the chart log.
            dropped = self.host.learning.reset_vent_rates()
            self.fit_windows(backfill=True, days=90)
            self.fit_fan(backfill=True, days=90)
            self.host.learning.seed_vent_rates_from_fits()
            self._vent_k_relearn_1505 = True
            _cache = self.host.learning.get_thermal_model() or {}
            _LOGGER.info(
                "Vent rates re-learned (Issue #1505): dropped %d old fits; k_vent_window=%s k_vent_fan=%s",
                dropped,
                _cache.get("k_vent_window"),
                _cache.get("k_vent_fan"),
            )
        if not self._solar_phase_backfill:
            self.fit_solar_phase(backfill=True)
            self._solar_phase_backfill = True
            self._last_solar_phase_fit_date = dt_util.now().date()
            _LOGGER.info("chart_log solar_phase: phase offset backfill complete")
        if not self._solar_phase_ac_backfill:
            self.fit_solar_phase_ac()

    def daily_solar_fit(self) -> None:
        """Run the incremental daily solar phase re-fit if due (Issue #310/#312).

        Called once per day from the coordinator's _async_plan_day_for_briefing after the primary backfill has
        completed. Runs both the primary passive-window estimator (backfill=False) and
        the secondary AC duty cycle estimator to pick up any new observations since the
        last backfill.

        No-ops until the initial backfill has been run at least once
        (_solar_phase_backfill must be True).
        """
        if self.host.learning_fits_blocked():  # Issue #1545: paused / learning off: no solar-phase fit (it runs after)
            return
        if not self._solar_phase_backfill:
            return
        _today = dt_util.now().date()
        if self._last_solar_phase_fit_date == _today:
            return
        self.fit_solar_phase(backfill=False)
        self.fit_solar_phase_ac()
        self._last_solar_phase_fit_date = _today
        _LOGGER.info("chart_log solar_phase: daily incremental re-fit complete (date=%s)", _today)

    # ---- the stretches ----

    def _learning_rows(self) -> list[dict]:
        """The chart log as the v3 chart-log fits read it, rows marked ``learn_excl`` (or the legacy ``recal_false``)
        blanked (``indoor`` / ``outdoor`` None) so every window extractor ends its window at them."""
        entries = list(getattr(self.host.chart_log, "_entries", []))
        return [
            {**e, "indoor": None, "outdoor": None} if isinstance(e, dict) and reasons_from_row(e) else e
            for e in entries
        ]

    @staticmethod
    def _is_solar_hour(ts_str: str) -> bool:
        """Return True if the timestamp falls in local hours 08:00–19:59 (solar guard)."""
        try:
            ts = datetime.fromisoformat(ts_str)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            local_hour = dt_util.as_local(ts).hour
            return 8 <= local_hour <= 19
        except ValueError, AttributeError:
            return False

    def _extract_passive_windows(
        self, entries: list[dict], days: int, *, vent_kind: str | None = None
    ) -> list[list[dict]]:
        """Extract passive decay windows from chart_log entries.

        ``vent_kind`` (Issue #1914): ``ventilation.KIND_RECOVERY`` / ``KIND_OUTDOOR_AIR`` extracts the same closed-house
        regime with the mechanical ventilator running in that mode instead (and the house settled after the other
        mode), for ``k_vent_mech`` / ``k_vent_bypass``. None = no ventilation (``k_passive``).

        Regime: HVAC=off/idle, fan=off, windows=closed, no mechanical ventilation (Issue #1914), and the house settled
        after the last fan run / window close / ventilator run (``ventilation_row_states``, Issues #1505, #1914).
        Solar guard: rejects any window whose start OR end timestamp falls in local hours 08–19.
        """
        cutoff = dt_util.now() - timedelta(days=days)
        windows: list[list[dict]] = []
        current: list[dict] = []

        def _flush() -> None:
            if len(current) < 2:
                current.clear()
                return
            try:
                ts0 = datetime.fromisoformat(current[0]["ts"])
                ts1 = datetime.fromisoformat(current[-1]["ts"])
                if ts0.tzinfo is None:
                    ts0 = ts0.replace(tzinfo=UTC)
                if ts1.tzinfo is None:
                    ts1 = ts1.replace(tzinfo=UTC)
                elapsed_min = (ts1 - ts0).total_seconds() / 60.0
                # Solar guard: reject windows that start or end in daytime hours
                if (
                    elapsed_min >= THERMAL_CHART_LOG_PASSIVE_MIN_MINUTES
                    and not self._is_solar_hour(current[0]["ts"])
                    and not self._is_solar_hour(current[-1]["ts"])
                ):
                    windows.append(list(current))
            except ValueError, KeyError:
                pass
            current.clear()

        states = ventilation_row_states(entries)
        for entry, vstate in zip(entries, states, strict=True):
            ts_str = entry.get("ts", "")
            if not ts_str:
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
            except ValueError:
                continue
            if ts < cutoff:
                continue

            indoor = entry.get("indoor")
            outdoor = entry.get("outdoor")
            hvac = entry.get("hvac", "")
            windows_open = entry.get("windows_open")

            if indoor is None or outdoor is None:
                _flush()
                continue

            # Issue #1536: a "fan" row is not a closed-house row: on a thermostat that does not report its runs the
            # furnace/AC may be heating under it (the #109 remap that turned such rows into "heating" is gone), and on
            # one that does it is the blower's overrun / coast. (A row with no hvac_action at all cannot be told
            # apart: chart rows do not record the mode.)
            hvac_idle = hvac in ("idle", "off", "") or (
                hvac != "fan" and "heat" not in (hvac or "") and "cool" not in (hvac or "")
            )
            fan_off = not vstate["running"] and not vstate["paused"]
            win_closed = not windows_open
            settled = not vstate["settling_fan"] and not vstate["settling_close"] and not vstate["settling_hvac"]
            # Issue #1914: mechanical ventilation hours, and its settling tail, are not the closed house; a ventilated
            # fit wants its own mode running and the house settled after the other one.
            if vent_kind is None:
                vent_ok = not (
                    vstate["vent_recovery"]
                    or vstate["vent_outdoor_air"]
                    or vstate["settling_vent_recovery"]
                    or vstate["settling_vent_outdoor_air"]
                )
            else:
                other = (
                    vent_input.KIND_OUTDOOR_AIR if vent_kind == vent_input.KIND_RECOVERY else vent_input.KIND_RECOVERY
                )
                vent_ok = bool(vstate[f"vent_{vent_kind}"]) and not (
                    vstate[f"vent_{other}"] or vstate[f"settling_vent_{other}"]
                )

            if not hvac_idle or not fan_off or not win_closed or not settled or not vent_ok:
                _flush()
                continue

            current.append({"ts": ts_str, "indoor": float(indoor), "outdoor": float(outdoor)})

        _flush()
        return windows

    # ---- the fits ----

    def fit_passive(self, *, backfill: bool = False) -> None:
        """Estimate k_passive from chart_log passive-only windows using dual-estimator.

        Endpoint estimator (A) and block-OLS estimator (B) are both computed for each
        window. select_estimator() picks the best result. The chosen source and grade
        are recorded in the observation.

        Solar guard: windows starting or ending in local hours 08–19 are rejected.

        If backfill=True, processes up to 30 days of history (called once at startup).
        If backfill=False, processes only the most recent complete passive window.
        """
        chart_log = self.host.chart_log
        if chart_log is None:
            return
        entries = self._learning_rows()  # Issue #1545: rows marked learn_excl end every window
        if not entries:
            return

        days = 30 if backfill else 2
        windows = self._extract_passive_windows(entries, days)
        if not windows:
            return

        target_windows = windows if backfill else windows[-1:]
        committed = 0
        today_str = dt_util.now().date().isoformat()

        for window in target_windows:
            result_a = passive_endpoint_estimate(window)
            b_raw = compute_k_passive_blocks(window)
            result_b = (
                {"k": b_raw[0], "r_squared": b_raw[1], "source": "block_ols", "grade": "low"}
                if b_raw is not None and b_raw[0] is not None
                else None
            )
            chosen = select_estimator(result_a, result_b)
            if chosen is None:
                continue

            k = chosen["k"]
            try:
                ts0 = datetime.fromisoformat(window[0]["ts"])
                ts1 = datetime.fromisoformat(window[-1]["ts"])
                if ts0.tzinfo is None:
                    ts0 = ts0.replace(tzinfo=UTC)
                if ts1.tzinfo is None:
                    ts1 = ts1.replace(tzinfo=UTC)
                dt_hours = (ts1 - ts0).total_seconds() / 3600.0
            except ValueError, KeyError:
                continue

            t_start = window[0]["indoor"]
            t_end = window[-1]["indoor"]
            t_out_avg = sum(s["outdoor"] for s in window) / len(window)
            denom = t_start - t_out_avg
            # Diagnostic-only (approximate): the committed k itself comes from
            # passive_endpoint_estimate() above (compute_k_passive_endpoint, Issue #587
            # Defect A), which uses the real per-sample outdoor trace rather than this
            # window-average. `ratio` here is retained purely as a diagnostic field on
            # the observation record, not as the actual k derivation.
            ratio = (t_end - t_out_avg) / denom if abs(denom) >= 0.01 else None

            obs = {
                "hvac_mode": "passive",
                "k_passive": k,
                "window_start": window[0]["ts"],
                "window_end": window[-1]["ts"],
                "confidence_grade": chosen["grade"],
                "date": today_str,
                "source": chosen["source"],
                "r_squared": chosen.get("r_squared"),
                "elapsed_hours": round(dt_hours, 2),
                "delta_t_f": round(t_end - t_start, 2),
                "ratio": round(ratio, 4) if ratio is not None else None,
            }
            if not self.host.learning.record_thermal_observation(obs):
                continue  # Issue #1476: this window is already recorded
            committed += 1
            _LOGGER.debug(
                "chart_log passive: k=%.4f source=%s conf=%s dt=%.1fh dT=%.1fF",
                k,
                chosen["source"],
                chosen["grade"],
                dt_hours,
                t_end - t_start,
            )
            if chosen["source"] == "endpoint":
                # Shadow-log (Issue #587 Part 2.10 / Defect A observability): what the
                # old constant-outdoor closed-form formula would have produced for the
                # same window, alongside the new RK4/bisection k. Grep-able proof the new
                # estimator ran and by how much it diverged — a check that greps for
                # "new_k" and finds none is itself evidence the new code path never ran.
                k_old = math.log(ratio) / dt_hours if ratio is not None and ratio > 0 else None
                _LOGGER.info(
                    "thermal endpoint estimator [Issue #587]: obs_type=passive new_k=%.4f "
                    "old_formula_k=%s delta_pct=%s n=%d dt_hours=%.2f",
                    k,
                    f"{k_old:.4f}" if k_old is not None else "n/a",
                    f"{100 * (k - k_old) / k_old:.1f}%" if k_old else "n/a",
                    len(window),
                    dt_hours,
                )

        if committed > 0:
            _LOGGER.info(
                "chart_log passive: committed %d observations%s",
                committed,
                " (backfill)" if backfill else "",
            )

    def _extract_ventilated_windows(self, entries: list[dict], days: int, *, fan_state: bool) -> list[list[dict]]:
        """Extract ventilated decay windows from chart_log entries.

        Regime: HVAC=off/idle, windows=open, T_out < T_in throughout, fan/WHF state ==
        fan_state (Issue #587 — one parameterized function serving both vent_window_decay
        (fan_state=False) and vent_fan_decay (fan_state=True) call sites, rather than two
        near-duplicate bodies). Issue #1505: the fan state is the PHYSICAL one; a session paused
        between fan cycles is neither, and a windows-only stretch starts only once the house has
        settled after the fan stopped (``ventilation_row_states``).
        Solar guard: rejects any window whose start OR end timestamp falls in local hours 08–19.
        """
        cutoff = dt_util.now() - timedelta(days=days)
        windows: list[list[dict]] = []
        current: list[dict] = []

        def _flush() -> None:
            if len(current) < 2:
                current.clear()
                return
            try:
                ts0 = datetime.fromisoformat(current[0]["ts"])
                ts1 = datetime.fromisoformat(current[-1]["ts"])
                if ts0.tzinfo is None:
                    ts0 = ts0.replace(tzinfo=UTC)
                if ts1.tzinfo is None:
                    ts1 = ts1.replace(tzinfo=UTC)
                elapsed_min = (ts1 - ts0).total_seconds() / 60.0
                # Solar guard: reject windows that start or end in daytime hours
                if (
                    elapsed_min >= THERMAL_CHART_LOG_VENT_MIN_MINUTES
                    and all(s["outdoor"] < s["indoor"] for s in current)
                    and not self._is_solar_hour(current[0]["ts"])
                    and not self._is_solar_hour(current[-1]["ts"])
                ):
                    windows.append(list(current))
            except ValueError, KeyError:
                pass
            current.clear()

        states = ventilation_row_states(entries)
        for entry, vstate in zip(entries, states, strict=True):
            ts_str = entry.get("ts", "")
            if not ts_str:
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
            except ValueError:
                continue
            if ts < cutoff:
                continue

            indoor = entry.get("indoor")
            outdoor = entry.get("outdoor")
            hvac = entry.get("hvac", "")
            windows_open = entry.get("windows_open")
            fan_on = vstate["running"]
            unsettled = vstate["paused"] or (not fan_state and (vstate["settling_fan"] or vstate["settling_hvac"]))

            if indoor is None or outdoor is None:
                _flush()
                continue

            hvac_idle = hvac in ("idle", "off", "", "fan") or (
                "heat" not in (hvac or "") and "cool" not in (hvac or "")
            )
            win_open = bool(windows_open)

            if not hvac_idle or not win_open or fan_on != fan_state or unsettled:
                _flush()
                continue

            current.append({"ts": ts_str, "indoor": float(indoor), "outdoor": float(outdoor)})

        _flush()
        return windows

    def fit_windows(self, *, backfill: bool = False, days: int | None = None) -> None:
        """Thin wrapper: vent_window_decay (fan off) chart_log dual-estimator fit."""
        self._fit_vented(fan_state=False, hvac_mode_tag="vent_window", backfill=backfill, days=days)

    def fit_fan(self, *, backfill: bool = False, days: int | None = None) -> None:
        """Thin wrapper: vent_fan_decay (fan/WHF on) chart_log dual-estimator fit."""
        self._fit_vented(fan_state=True, hvac_mode_tag="vent_fan", backfill=backfill, days=days)

    def _fit_vented(
        self,
        *,
        fan_state: bool,
        hvac_mode_tag: str,
        backfill: bool,
        days: int | None = None,
        vent_kind: str | None = None,
    ) -> None:
        """Estimate k_vent_window/k_vent_fan from ventilated chart_log windows (dual-estimator).

        Endpoint estimator (A) and block-OLS estimator (B) are both computed for each
        window. select_estimator() picks the best result.

        Natural regime filter: only windows where T_out < T_in throughout are used
        (overnight conditions), further filtered by fan_state.
        Solar guard: windows starting or ending in local hours 08–19 are rejected.

        If backfill=True, processes up to 30 days of history (once on startup).
        If backfill=False, processes only the most recent ventilated window.

        Shared body for both vent_window_decay (fan_state=False) and vent_fan_decay
        (fan_state=True) — kept as two thin wrappers (fit_windows /
        fit_fan) around this impl, not one parameterized method with
        branching log lines, so _LOGGER messages and the committed obs["hvac_mode"] stay
        unambiguous per call site (Issue #587).

        ``vent_kind`` (Issue #1914): the windows-closed mechanical-ventilation regime instead
        (``_extract_passive_windows(vent_kind=...)``); ``fan_state`` is then unused.
        """
        chart_log = self.host.chart_log
        if chart_log is None:
            return
        entries = self._learning_rows()  # Issue #1545: rows marked learn_excl end every window
        if not entries:
            return

        if days is None:
            days = 30 if backfill else 2
        if vent_kind is not None:
            windows = self._extract_passive_windows(entries, days, vent_kind=vent_kind)
        else:
            windows = self._extract_ventilated_windows(entries, days, fan_state=fan_state)
        if not windows:
            return

        # Issue #1505: a night is now split wherever the fan pauses or the house is still settling, so the last
        # two days can hold several windows; each is fitted once (``record_thermal_observation`` skips a window it
        # already holds, Issue #1476).
        target_windows = windows
        committed = 0
        today_str = dt_util.now().date().isoformat()

        for window in target_windows:
            result_a = vent_endpoint_estimate(window)
            b_raw = compute_k_passive_blocks(window)
            result_b = (
                {"k": b_raw[0], "r_squared": b_raw[1], "source": "block_ols", "grade": "low"}
                if b_raw is not None and b_raw[0] is not None
                else None
            )
            chosen = select_estimator(result_a, result_b)
            if chosen is None:
                continue

            k = chosen["k"]
            try:
                ts0 = datetime.fromisoformat(window[0]["ts"])
                ts1 = datetime.fromisoformat(window[-1]["ts"])
                if ts0.tzinfo is None:
                    ts0 = ts0.replace(tzinfo=UTC)
                if ts1.tzinfo is None:
                    ts1 = ts1.replace(tzinfo=UTC)
                dt_hours = (ts1 - ts0).total_seconds() / 3600.0
            except ValueError, KeyError:
                continue

            t_start = window[0]["indoor"]
            t_end = window[-1]["indoor"]
            t_out_avg = sum(s["outdoor"] for s in window) / len(window)
            denom = t_start - t_out_avg
            # Diagnostic-only (approximate): the committed k itself comes from
            # vent_endpoint_estimate() above (compute_k_passive_endpoint, Issue #587
            # Defect A), which uses the real per-sample outdoor trace rather than this
            # window-average. `ratio` here is retained purely as a diagnostic field on
            # the observation record, not as the actual k derivation.
            ratio = (t_end - t_out_avg) / denom if abs(denom) >= 0.01 else None

            obs = {
                "hvac_mode": hvac_mode_tag,
                "k_passive": k,
                "window_start": window[0]["ts"],
                "window_end": window[-1]["ts"],
                "confidence_grade": chosen["grade"],
                "date": today_str,
                "source": chosen["source"],
                "r_squared": chosen.get("r_squared"),
                "elapsed_hours": round(dt_hours, 2),
                "delta_t_f": round(t_end - t_start, 2),
                "ratio": round(ratio, 4) if ratio is not None else None,
            }
            if not self.host.learning.record_thermal_observation(obs):
                continue  # Issue #1476: this window is already recorded
            committed += 1
            _LOGGER.debug(
                "chart_log %s: k=%.4f source=%s conf=%s dt=%.1fh dT=%.1fF",
                hvac_mode_tag,
                k,
                chosen["source"],
                chosen["grade"],
                dt_hours,
                t_end - t_start,
            )
            if chosen["source"] == "endpoint":
                # Shadow-log (Issue #587 Part 2.10 / Defect A observability): what the
                # old constant-outdoor closed-form formula would have produced for the
                # same window, alongside the new RK4/bisection k. Grep-able proof the new
                # estimator ran and by how much it diverged — a check that greps for
                # "new_k" and finds none is itself evidence the new code path never ran.
                k_old = math.log(ratio) / dt_hours if ratio is not None and ratio > 0 else None
                _LOGGER.info(
                    "thermal endpoint estimator [Issue #587]: obs_type=%s new_k=%.4f "
                    "old_formula_k=%s delta_pct=%s n=%d dt_hours=%.2f",
                    hvac_mode_tag,
                    k,
                    f"{k_old:.4f}" if k_old is not None else "n/a",
                    f"{100 * (k - k_old) / k_old:.1f}%" if k_old else "n/a",
                    len(window),
                    dt_hours,
                )

        if committed > 0:
            _LOGGER.info(
                "chart_log %s: committed %d observations%s",
                hvac_mode_tag,
                committed,
                " (backfill)" if backfill else "",
            )

    def fit_ventilator(self, vent_kind: str, *, backfill: bool = False, days: int | None = None) -> None:
        """Issue #1914: ``k_vent_mech`` (heat recovery) / ``k_vent_bypass`` (outdoor air) chart_log dual-estimator fit:
        windows closed, HVAC idle, no whole-house fan, the ventilator running in ``vent_kind``."""
        tag = next(m for _t, k, m, _f in vent_input.MECH_VENT_TYPES if k == vent_kind)
        self._fit_vented(fan_state=False, hvac_mode_tag=tag, backfill=backfill, days=days, vent_kind=vent_kind)

    def fit_solar_phase(self, *, backfill: bool = False) -> None:
        """Estimate solar_phase_offset_h from daytime passive chart_log windows.

        Regime: HVAC=off, fan=off, windows_open=False, daytime local hours (8–20).
        Calls estimate_solar_phase_offset() for each qualifying window.
        On success, updates EWMA via self.host.learning.update_solar_phase_offset().

        If backfill=True, processes up to 30 days of history (called once at startup).
        If backfill=False, processes only the most recent qualifying window.
        """
        chart_log = self.host.chart_log
        if chart_log is None:
            _LOGGER.debug("Solar phase fit: chart_log not initialized — skipping")
            return
        entries = self._learning_rows()  # Issue #1545: rows marked learn_excl end every window
        if not entries:
            _LOGGER.debug("Solar phase fit: chart_log empty — skipping")
            return

        days = 30 if backfill else 2
        cutoff = dt_util.now() - timedelta(days=days)

        # Structured entry log: total entries and date range for observability
        try:
            _ts_first = entries[0].get("ts", "?")
            _ts_last = entries[-1].get("ts", "?")
        except IndexError, AttributeError:
            _ts_first = _ts_last = "?"
        _LOGGER.info(
            "Solar phase fit: %d chart_log entries available, scanning last %d day(s) (%s–%s)",
            len(entries),
            days,
            _ts_first,
            _ts_last,
        )

        windows: list[list[dict]] = []
        current: list[dict] = []

        def _flush_solar() -> None:
            if len(current) < THERMAL_SOLAR_PHASE_MIN_ENTRIES:
                current.clear()
                return
            # Only keep windows that are clearly daytime (start hour 8–20)
            try:
                ts0 = datetime.fromisoformat(current[0]["ts"])
                if ts0.tzinfo is None:
                    ts0 = ts0.replace(tzinfo=UTC)
                local0 = dt_util.as_local(ts0)
                if 8 <= local0.hour < 20:
                    windows.append(list(current))
            except ValueError, KeyError:
                pass
            current.clear()

        states = ventilation_row_states(entries)  # Issue #1505: one row rule with the decay extractors
        for entry, vstate in zip(entries, states, strict=True):
            ts_str = entry.get("ts", "")
            if not ts_str:
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
            except ValueError:
                continue
            if ts < cutoff:
                continue

            indoor = entry.get("indoor")
            outdoor = entry.get("outdoor")
            hvac = str(entry.get("hvac", "")).lower()
            fan = str(entry.get("fan", "")).lower()
            windows_open = entry.get("windows_open", False)

            if indoor is None or outdoor is None:
                _flush_solar()
                continue

            # Regime: HVAC off, fan off, windows closed
            _hvac_off = hvac in ("off", "idle", "")
            _fan_off = fan in ("off", "false", "") and not vstate["running"] and not vstate["paused"]
            _settled = not vstate["settling_fan"] and not vstate["settling_close"] and not vstate["settling_hvac"]
            if not (_hvac_off and _fan_off and not windows_open and _settled):
                _flush_solar()
                continue

            # Daytime guard: entry must be in local hours 8–20
            try:
                local_ts = dt_util.as_local(ts)
            except Exception:
                _flush_solar()
                continue
            if not (8 <= local_ts.hour < 20):
                _flush_solar()
                continue

            current.append(entry)

        _flush_solar()

        if not windows:
            _current_offset = (
                getattr(self.host, "learning", None)
                and getattr(self.host.learning, "_state", None)
                and (self.host.learning._state.thermal_model_cache or {}).get("solar_phase_offset_h")
            )
            _LOGGER.info(
                "Solar phase fit: 0 qualifying passive-daytime windows — offset unchanged at %.2fh",
                _current_offset if isinstance(_current_offset, (int, float)) else 0.0,
            )
            return

        _LOGGER.info(
            "Solar phase fit: %d passive-daytime windows found, evaluating%s",
            len(windows),
            " (backfill)" if backfill else "",
        )

        target_windows = windows if backfill else windows[-1:]
        committed = 0
        rejected = 0

        for window in target_windows:
            obs, reject_reason = estimate_solar_phase_offset(window)
            if obs is None:
                _LOGGER.debug(
                    "chart_log solar_phase: rejected window (%d entries): %s",
                    len(window),
                    reject_reason,
                )
                rejected += 1
                continue
            _old_offset = (
                (self.host.learning._state.thermal_model_cache or {}).get("solar_phase_offset_h")
                if hasattr(self.host, "learning") and hasattr(self.host.learning, "_state")
                else None
            )
            if not self.host.learning.update_solar_phase_offset(
                obs, THERMAL_SOLAR_PHASE_ALPHA, window_end=window[-1].get("ts")
            ):
                continue  # Issue #1524: this window was already counted by an earlier run
            _new_offset = (
                (self.host.learning._state.thermal_model_cache or {}).get("solar_phase_offset_h")
                if hasattr(self.host, "learning") and hasattr(self.host.learning, "_state")
                else None
            )
            committed += 1
            _LOGGER.info(
                "Solar phase EWMA: observed=%.2fh old=%.2f→new=%.2fh (window %d entries)",
                obs,
                _old_offset if isinstance(_old_offset, (int, float)) else 0.0,
                _new_offset if isinstance(_new_offset, (int, float)) else obs,
                len(window),
            )
            _LOGGER.debug(
                "chart_log solar_phase: committed obs=%.2f (window %d entries)",
                obs,
                len(window),
            )

        _LOGGER.info(
            "Solar phase fit: %d/%d windows committed%s (%d rejected)",
            committed,
            len(target_windows),
            " (backfill)" if backfill else "",
            rejected,
        )

    def fit_solar_phase_ac(self) -> None:
        """Estimate solar phase offset from AC duty cycle pattern (Issue #312).

        Secondary estimator: displaces the primary (passive window) offset only as its new days arrive (Issue
        #1524, ``learning._resolve_solar_phase_offset``). Reads the chart_log, groups entries by local calendar date,
        applies quality filter, estimates peak-load hour, and updates the EWMA via
        learning.update_ac_duty_solar_phase_offset(), which counts each day once.

        Sets self._solar_phase_ac_backfill = True on completion.
        """
        chart_log = self.host.chart_log
        if chart_log is None:
            _LOGGER.debug("AC duty solar phase fit: chart_log not initialized — skipping")
            return
        entries = list(getattr(chart_log, "_entries", []))
        if not entries:
            _LOGGER.debug("AC duty solar phase fit: chart_log empty — skipping")
            return

        # Group entries by local calendar date
        from collections import defaultdict

        days: dict[str, list[dict]] = defaultdict(list)
        for entry in entries:
            h = entry_hour(entry)
            if h is None:
                continue
            try:
                day_str = datetime.fromisoformat(entry["ts"]).date().isoformat()
            except KeyError, ValueError:
                continue
            days[day_str].append(entry)

        # Only complete days count (Issue #1512 final verification): each day is counted once, so today's partial
        # day counted at startup or at the morning re-fit would shut out the complete day for good. "Today" is taken
        # in the zone of the newest row's stamp, the zone the day keys above are written in.
        try:
            _newest = datetime.fromisoformat(entries[-1]["ts"])
            _now = dt_util.now()
            today_key = (_now.astimezone(_newest.tzinfo) if _newest.tzinfo else _now).date().isoformat()
        except KeyError, ValueError, TypeError:
            today_key = None

        committed = 0
        rejected = 0
        for day_str, day_entries in sorted(days.items()):
            if today_key is not None and day_str >= today_key:
                continue  # today's day is not over yet
            if any(reasons_from_row(e) for e in day_entries if isinstance(e, dict)):
                rejected += 1  # Issue #1545: a day with rows marked learn_excl is not a clean day: never counted
                _LOGGER.debug("AC duty solar phase: skip day=%s reason=learning_excluded", day_str)
                continue
            ok, reason = is_ac_duty_solar_day(day_entries)
            if not ok:
                rejected += 1
                _LOGGER.debug("AC duty solar phase: skip day=%s reason=%s", day_str, reason)
                continue
            offset = estimate_ac_duty_solar_phase(day_entries)
            if offset is None:
                rejected += 1
                continue
            if not self.host.learning.update_ac_duty_solar_phase_offset(offset, day_str):
                continue  # Issue #1524: this day was already counted by an earlier daily run
            committed += 1

        current: float | None = None
        if hasattr(self.host, "learning") and hasattr(self.host.learning, "_state"):
            current = (self.host.learning._state.thermal_model_cache or {}).get("solar_phase_offset_ac_h")
        _LOGGER.info(
            "AC duty solar phase fit: committed=%d rejected=%d current_offset=%s",
            committed,
            rejected,
            f"{current:.2f}h" if current is not None else "none",
        )
        self._solar_phase_ac_backfill = True
