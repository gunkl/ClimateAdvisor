"""What the house is expected to do, for one zone: the learned house model, the predicted indoor curve and which engine
makes it (Issues #137, #376, #1230, #1398, #1443, #1492).

Occupant view: pre-heat and setback timing, the "turn the AC on ahead of the heat" guard, the end of the natural
ventilation plan and the lead time for high-cost periods all read the prediction engine chosen in Settings. While that
engine has not finished learning your home they behave as on a fresh install.

The pure halves: ``indoor_prediction`` (the first model, v3), ``outdoor_curve`` and ``prediction_engines`` (which
engine, and what the decisions read from it). The Standard model (``v4``) and the radiator / underfloor model
(``emitter``) are parts of their own; the band the curves follow is the coordinator's.

Saved: ``pred_archive`` in the zone's state (the coordinator asks for it at its place in the file) and v3's own
look-ahead file.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable, Coroutine, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic as _monotonic
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import prediction_engines
from .const import (
    ENGINE_V3,
    PRED_ARCHIVE_HORIZON_HOURS,
    THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT,
    V3_ARCHIVE_SAVE_MIN_INTERVAL_S,
)
from .indoor_prediction import _build_predicted_indoor_future, _solar_factor
from .outdoor_curve import _build_future_forecast_outdoor
from .schedule_times import _parse_time
from .temperature import display_delta
from .time_utils import instant_after
from .v4_archive import V3Archive
from .v4_live import ForecastHost
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

_PRED_ARCHIVE_DAYS = 7  # what was predicted is kept for a week


class PredictionsHost(ForecastHost):
    """What only this part asks of its zone. The engine registry reads the zone's models by name, so those calls are
    made here."""

    # ---- the primary engine, read for the decisions ----

    @property
    def control_cycles(self) -> Mapping[str, Callable[[], Coroutine[Any, Any, None]]]:
        """Each house model's prediction before the decisions, by engine id."""
        return {"v4": self._c.v4.control_cycle, "emitter": self._c.emitter.control_cycle}

    def control_ready(self) -> bool:
        """The primary engine has learned enough to drive decisions."""
        return prediction_engines.control_ready(self._c, self._c.config)

    def control_model(self, base: dict[str, Any] | None) -> Any:
        """``base`` with the primary engine's rates, blank ones while it is still learning."""
        return prediction_engines.control_model(self._c, self._c.config, base)

    def control_stepper(self, **planned: Any) -> Any:
        """The primary engine's house model, None while it is still learning."""
        return prediction_engines.control_stepper(self._c, self._c.config, **planned)

    def engine_state(self) -> dict[str, Any]:
        """Primary, comparison and each engine's status, for what is shown."""
        return prediction_engines.engine_state(self._c, self._c.config)

    def engine_control_path(self, now: datetime) -> list[tuple[datetime, float]] | None:
        """The primary engine's indoor curve of this cycle."""
        return prediction_engines.control_path(self._c, self._c.config, now)


class PredictionsLive(ZonePart):
    """One zone's predictions: what is learned, what is expected and what was expected before."""

    host: PredictionsHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = PredictionsHost(coordinator)
        # Issue #1443: the only copy; the engine asks for it at each decision (``engine_inputs``).
        self.thermal_model: dict = {}  # learning.get_thermal_model()'s last answer; replaced, never mutated in place
        self.solar_phase_offset: float = THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT
        self.last_predicted_indoor: list[dict] = []  # v3's curve of this cycle
        self.pred_archive: dict[int, float] = {}
        # Issue #1492: what v3 said 1/4/12/24 h ahead, same first-write-wins format in its own file, so the live
        # scorecard can compare v3 at every look-ahead. Written only while v3's curve is built; read by nothing that
        # decides. None until ``open_files``: a zone built without its files has none.
        self.v3_archive: V3Archive | None = None
        self._last_archive_save: float | None = None
        # Issue #1230 R6b: the primary engine drives the decisions. This is what they read as the predicted indoor
        # curve (None = v3's own ``last_predicted_indoor``, read live).
        self.control_path: list[dict] | None = None
        self.control_mode: str | None = None  # last logged: "defaults" | "<engine id>"
        self._fallback_logged = False  # told that the primary engine has no usable fit; once per episode

    # ---- the files ----

    def open_files(self, config_dir: Path, entry_id: str) -> None:
        """This zone's file of v3's look-aheads. Nothing is read yet (``async_load``)."""
        self.v3_archive = V3Archive(config_dir, entry_id=entry_id)

    async def async_load(self) -> None:
        """Read the file (blocking, so in an executor thread); never raises: a damaged file is an empty archive."""
        if self.v3_archive is not None:
            await self.host.executor_job(self.v3_archive.load)

    async def async_flush(self) -> None:
        """Write the file once more on unload if it changed."""
        archive = self.v3_archive
        if archive is not None and archive.dirty and not await self.host.executor_job(archive.save):
            _LOGGER.warning("v3 archive: could not be written at shutdown; the last hour of v3 predictions is lost")

    def archive_to_state(self) -> dict[str, float]:
        """What was predicted for each half hour, for the saved state."""
        return {str(k): v for k, v in self.pred_archive.items()}

    def restore_archive(self, raw: Any) -> None:
        """Take over ``archive_to_state`` (Issue #1359): time-stamped (epoch keys) and self-expiring, so restored on any
        restart. Entries older than the 7-day expiry used in the update cycle are dropped."""
        if isinstance(raw, dict):
            restored: dict[int, float] = {}
            for k, v in raw.items():
                try:
                    restored[int(k)] = float(v)
                except ValueError, TypeError:
                    continue
            self.pred_archive = restored
            self.expire_old()

    # ---- the learned house model ----

    def refresh_thermal_model(self) -> None:
        """Refresh the engine's thermal model from the last outdoor reading (30-min cycle; no weather fetch, #1337)."""
        # Refresh the thermal model on every 30-min cycle, not just at the daily
        # briefing. get_thermal_model() is a pure computation (no I/O), so calling it
        # 48×/day is negligible. Refreshing here:
        #   1. Restores the model after HA restart (daily briefing is the only other
        #      writer, so thermal_model is {} for the rest of the day after a restart)
        #   2. Keeps thermal_equilibrium_f current as outdoor_temp and solar_factor
        #      change through the day (6 AM conditions are wrong by afternoon)
        #   3. Applies mid-day observation commits to same-day automation decisions
        if self.host.config.get("learning_enabled", True) and self.host.engine:
            self.thermal_model = self.host.learning.get_thermal_model(
                outdoor_temp_f=self.host.outdoor_temp,
                solar_factor=_solar_factor(dt_util.now().hour),
            )
            self.solar_phase_offset = (
                self.thermal_model.get("solar_phase_offset_h") or THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT
            )
            _LOGGER.debug(
                "thermal model refreshed (30-min cycle): confidence=%s k_passive=%s solar_phase_offset=%.1f",
                self.thermal_model.get("confidence", "none"),
                self.thermal_model.get("k_passive"),
                self.solar_phase_offset,
            )

    def refresh_thermal_model_for_briefing(self, now: datetime) -> None:
        """The same before a briefing, with how learning goes; an empty model with learning turned off."""
        if self.host.config.get("learning_enabled", True):
            thermal_model = self.host.learning.get_thermal_model(
                learning_health=self.host.observations.learning_health(),
                # the same reading forecast.current_outdoor_temp would give this cycle — set by _apply_outdoor_temp()
                # on a real fetch, or by the regular update cycle moments earlier when reusing.
                outdoor_temp_f=self.host.outdoor_temp,
                solar_factor=_solar_factor(now.hour),
            )
            self.thermal_model = thermal_model
            self.solar_phase_offset = thermal_model.get("solar_phase_offset_h") or THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT
        else:
            thermal_model = {}
            self.thermal_model = {}
        confidence = thermal_model.get("confidence", "none")
        obs_count = thermal_model.get("observation_count_heat", 0) + thermal_model.get("observation_count_cool", 0)
        _LOGGER.debug(
            "Thermal model: confidence=%s observations=%d heat_rate=%s cool_rate=%s",
            confidence,
            obs_count,
            thermal_model.get("heating_rate_f_per_hour"),
            thermal_model.get("cooling_rate_f_per_hour"),
        )

    def control_thermal_model(self, base: dict | None) -> dict | None:
        """The thermal-model dict the RATE decisions read (``base`` = the v3 model the learning engine holds).

        v3 primary: ``base`` itself. A usable primary: ``base`` with that engine's rate/confidence scalars laid over it.
        No usable fit: ``base`` with them blanked (a home that has not finished learning). Live, per call, so a fit that
        lands between cycles takes effect at the next decision. Never raises: a failure reads as "not learned"."""
        try:
            model: dict | None = self.host.control_model(base)
            # Issue #1546 (part 2): each mode's rates from the source it is planned from (one thermostat: unchanged)
            return self.host.source_learning.overlay_rates(model) if self.host.sources.router is not None else model
        except Exception:  # noqa: BLE001 - a decision never crashes on the engine layer; defaults apply
            _LOGGER.debug("control_thermal_model failed", exc_info=True)
            return {**dict(base or {}), **prediction_engines.CONTROL_BLANK_MODEL}

    def control_house_stepper(self) -> Any:
        """The primary engine's own house model for lead times (Issue #1517): an engine-neutral ``HouseStepper``, or
        None on a v3 zone or while the primary is still learning (the leak-aware formula then applies). Never raises."""
        if self.host.sources.router is None:
            main = self.host.neighbour_forecast(dt_util.now())  # Issue #1986: None for a zone without a link
            if main is None:
                return self.host.control_stepper()
            return self.host.control_stepper(near=main.at_hour)
        # Issue #1546 (part 2): the shared house with the planning sources' own gains and after-heat
        try:
            planned = self.host.source_learning.planning_gains(self.host.primary_house())
        except Exception:  # noqa: BLE001 - the formula then applies
            _LOGGER.debug("Heat sources: planning stepper failed", exc_info=True)
            planned = None
        if planned is None:
            return None
        gains, tau = planned
        return self.host.control_stepper(gains=gains or None, heat_tau_e=tau)

    def decision_rates_summary(self) -> list[dict[str, Any]]:
        """Debug tab: each rate the decisions read now, in the user's unit, and where it comes from.

        ``source`` is the primary engine's id for the scalars it lays over the v3 model (``control_model`` with an
        empty base returns exactly those), ``"v3"`` for a value the learning observations hold, ``"default"`` for a
        rate blanked while the primary is still learning, ``"none"`` when nothing is learned yet. Never raises."""
        try:
            unit = self.host.config.get("temp_unit", "fahrenheit")
            base = dict(self.thermal_model or {})
            model = dict(self.control_thermal_model(dict(base)) or {})
            engine = prediction_engines.primary_id(self.host.config)
            ready = self.host.control_ready()
            v3 = engine == ENGINE_V3
            own = set() if v3 or not ready else set(self.host.control_model({}) or {})
            blank = set() if v3 or ready else set(prediction_engines.CONTROL_BLANK_MODEL)
            rows: list[dict[str, Any]] = []
            for key, kind in (
                ("confidence", "grade"),
                ("k_passive", "per_hour"),
                ("k_active_heat", "rate"),
                ("k_active_cool", "rate"),
                ("k_solar", "rate"),
                ("solar_phase_offset_h", "hours"),
                ("k_vent_window", "per_hour"),
                ("k_vent_fan", "per_hour"),
            ):
                raw = model.get(key)
                value = display_delta(raw, unit, 3) if kind == "rate" and isinstance(raw, (int, float)) else raw
                if key in own:
                    source = engine
                elif key in blank:
                    source = "default"
                elif raw is None or (key == "confidence" and raw == "none"):
                    source = "none"
                else:
                    source = ENGINE_V3
                rows.append({"key": key, "kind": kind, "value": value, "source": source})
            # the notices name the rates the decisions actually use (display only): another primary engine's own while
            # it is in control (ready); while it is still learning the blank default model (CONTROL_BLANK_MODEL), so
            # the defaults; on a v3 zone v3's rates, which hold the cycle fit
            in_control = engine if engine != ENGINE_V3 and ready else None
            learning_engine = engine if engine != ENGINE_V3 and not ready else None
            rows.extend(
                self.host.cycles.model_rows(
                    unit, decisions=in_control, fit_applied=engine == ENGINE_V3, engine_learning=learning_engine
                )
            )
            # owner decision 2026-11-13: a thermostat that never reports heating/cooling is told so (display only)
            no_report = self.host.thermostat.no_report_notice(in_control, learning_engine)
            if no_report:
                rows.append(
                    {"key": "thermostat_reports", "kind": "notice", "source": "notice", "value": None, **no_report}
                )
            return rows
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("decision_rates_summary failed", exc_info=True)
            return []

    # ---- the curve ----

    def tomorrow_window_plan(self) -> tuple[bool, Any, Any] | None:
        """Tomorrow's planned window period ``(recommended, open, close)`` for the prediction engines' inputs (Issue
        #1391: ``plan_days[1]``'s source, ``tomorrow_plan``), or None when unknown (windows closed)."""
        try:
            tm = self.host.tomorrow_plan()
            if tm is None:
                return None
            return (
                bool(tm["windows_recommended"]),
                _parse_time(tm["window_open_time"]) if tm["window_open_time"] else None,
                _parse_time(tm["window_close_time"]) if tm["window_close_time"] else None,
            )
        except Exception:  # noqa: BLE001 - optional context: tomorrow stays windows-closed
            return None

    async def async_predict_with_v3(self, *, briefing: bool = False) -> None:
        """The indoor temperature ahead by the v3 model, for the ceiling guard and the chart: in the planning cycle and
        before a briefing."""
        # Compute and cache ODE prediction for ceiling guard + chart reuse.
        # Offloaded to executor — ODE integration + OLS math blocks the event loop otherwise.
        # Issue #1230 R6 (X5): v3's modelled curve (and its archive below) exist only while v3 is the primary or
        # the shadow; with v4 primary and no v3 comparison nothing reads it and nothing may act on it.
        if self._v3_curve_wanted():
            self.last_predicted_indoor = await self.host.executor_job(
                functools.partial(
                    _build_predicted_indoor_future,
                    self.host.weather.hourly,
                    self.host.config,
                    dt_util.now(),
                    current_indoor_temp=self.host.indoor_temp(),
                    thermal_model=self.thermal_model if self.host.engine else {},
                    occupancy_mode=self.host.occupancy_mode,
                    classification=self.host.classification,
                    band_schedule=self.host.target_band,
                    tou_precondition_window=self.host.tou.bank_window(),
                    zone_service=self.host.zone_service(),
                    ventilation=self.host.ventilation_forecast(),  # Issue #1914
                )
            )
        else:
            self.last_predicted_indoor = []
        if briefing:
            _LOGGER.debug("Caching predicted indoor curve (briefing): %d points", len(self.last_predicted_indoor))
            return
        _LOGGER.debug(
            "Caching predicted indoor curve: %d points, [0]=%s",
            len(self.last_predicted_indoor),
            f"{self.last_predicted_indoor[0]['temp']:.1f}°F" if self.last_predicted_indoor else "none",
        )

    def control_predicted_indoor(self) -> list[dict] | None:
        """The predicted indoor curve every decision reads (``predicted_indoor=``): the primary engine's, this cycle's.

        ``control_path`` is ``None`` while v3 is the primary: v3's own curve, ``last_predicted_indoor``, read live.
        Otherwise it is the primary's path (resampled to v3's hourly + 30-minute grid, in degrees F) or, while the
        primary has no usable fit, the engine-agnostic no-model schedule estimate. Before the first refresh with another
        engine primary there is no curve (``None``: the ceiling guard has nothing to judge) -- never v3's (Issue #1230
        R6, X2)."""
        if self.control_path is not None:
            return self.control_path
        try:
            primary_is_v3 = prediction_engines.primary_id(self.host.config) == ENGINE_V3
        except Exception:  # noqa: BLE001
            primary_is_v3 = True
        return self.last_predicted_indoor if primary_is_v3 else None

    def _control_grid(self) -> list[datetime]:
        """The timestamps a decision's curve is read on: the hourly forecast times plus each pair's midpoint (v3's)."""
        hourly: list[datetime] = []
        for entry in _build_future_forecast_outdoor(self.host.weather.hourly, None):
            try:
                hourly.append(datetime.fromisoformat(entry["ts"]))
            except KeyError, ValueError:
                continue
        grid: list[datetime] = []
        for i, t in enumerate(hourly):
            grid.append(t)
            if i + 1 < len(hourly):
                grid.append(t + (hourly[i + 1] - t) / 2)
        return grid

    async def _build_no_model_path(self) -> list[dict]:
        """The plain schedule estimate: ``_build_predicted_indoor_future`` with no model (v3's no-model path)."""
        no_model_path: list[dict] = await self.host.executor_job(
            functools.partial(
                _build_predicted_indoor_future,
                self.host.weather.hourly,
                self.host.config,
                dt_util.now(),
                current_indoor_temp=self.host.indoor_temp(),
                thermal_model={},
                occupancy_mode=self.host.occupancy_mode,
                classification=self.host.classification,
                band_schedule=self.host.target_band,
                tou_precondition_window=self.host.tou.bank_window(),
                zone_service=self.host.zone_service(),
            )
        )
        return no_model_path

    async def refresh_control_prediction(self) -> None:
        """Before the decisions of a cycle: bring the primary engine's path up to date (never raises).

        Order matters (decisions read the result): v3's curve and the target band are already built; this runs the
        primary's own pre-decision prediction, resamples it to the grid the decisions expect and stores it as
        ``control_path``. While the primary has no usable fit the path is the schedule estimate and the rate decisions
        read the blanked model (``control_thermal_model``): today's "learning not finished" behaviour, logged once per
        episode, never the other engine."""
        try:
            engine_id = prediction_engines.primary_id(self.host.config)
            now = dt_util.now()
            if engine_id == ENGINE_V3:
                self.control_path = None
                self._note_control_mode(engine_id, "")
                return
            ready = self.host.control_ready()
            path: list[dict] | None = None
            if ready:
                cycler = self.host.control_cycles.get(engine_id)
                if cycler is not None:
                    await cycler()
                pts = self.host.engine_control_path(now)
                grid = self._control_grid()
                if pts and grid:
                    reading = self.host.indoor_temp()
                    anchor = (now, float(reading)) if reading is not None else None
                    path = prediction_engines.resample_path(pts, grid, anchor)
                elif not grid:
                    path = []  # no forecast: no curve, exactly as the v3 curve is empty without one
            if path is None:
                # Not ready, or ready but nothing computed this cycle (reading missing, predict failed): the schedule
                # estimate. With a usable model the rate decisions still read the engine's scalars.
                path = await self._build_no_model_path()
            self.control_path = path
            self._note_control_mode(engine_id, "" if ready else "no usable fit")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never crash the cycle
            _LOGGER.warning("Primary prediction for decisions failed; using the schedule estimate", exc_info=True)
            # Issue #1230 R6 (X2): the decisions never borrow the other engine. With v4 primary a failure in this
            # step leaves the schedule estimate as the cycle's curve (and no curve at all if even that fails), never
            # v3's modelled curve. ``None`` is v3's own curve and is only ever right while v3 is the primary.
            try:
                primary_is_v3 = prediction_engines.primary_id(self.host.config) == ENGINE_V3
            except Exception:  # noqa: BLE001
                primary_is_v3 = False
            if primary_is_v3:
                self.control_path = None
            else:
                try:
                    self.control_path = await self._build_no_model_path()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("schedule estimate for decisions failed; no curve this cycle", exc_info=True)
                    self.control_path = []

    def _note_control_mode(self, engine_id: str, reason: str) -> None:
        """One INFO line per episode: decisions run on the primary engine, or on the learning-not-finished defaults."""
        mode = engine_id if not reason else "defaults"
        if mode == self.control_mode:
            return
        previous = self.control_mode
        self.control_mode = mode
        if mode == "defaults":
            _LOGGER.info(
                "Prediction engine %s has no usable fit yet (%s): pre-heat, the ceiling guard and the time-of-use "
                "bank use their default behaviour until it has learned",
                engine_id,
                reason,
            )
        elif previous is None and engine_id == ENGINE_V3:
            _LOGGER.debug("Decisions use prediction engine %s", engine_id)
        else:
            _LOGGER.info("Decisions now use prediction engine %s (was: %s)", engine_id, previous or "startup")

    # ---- what was predicted before ----

    async def async_archive(self) -> None:
        """Keep what was predicted, to compare with what the house does."""
        # Populate first-write-wins prediction archive (PRED_ARCHIVE_HORIZON_HOURS lookahead).
        # setdefault ensures the earliest (most advance) prediction is kept per 30-min slot.
        _archive_cutoff = instant_after(PRED_ARCHIVE_HORIZON_HOURS * 3600)
        for _ae in self.last_predicted_indoor:
            try:
                _ae_dt = datetime.fromisoformat(_ae["ts"])
            except ValueError, KeyError:
                continue
            if _ae_dt > _archive_cutoff:
                break
            self.pred_archive.setdefault(self._pred_archive_key(_ae_dt), _ae["temp"])
        await self._record_v3_archive(dt_util.now())

    def expire_old(self) -> None:
        """Forget archived predictions after a week."""
        # Purge archive entries older than 7 days (bounded at ≤336 entries at 30-min resolution).
        _archive_expire_cutoff = int((dt_util.now() - timedelta(days=_PRED_ARCHIVE_DAYS)).timestamp())
        self.pred_archive = {k: v for k, v in self.pred_archive.items() if k >= _archive_expire_cutoff}

    @staticmethod
    def _pred_archive_key(dt: datetime) -> int:
        """Return Unix timestamp floored to nearest 30-min boundary (UTC-safe)."""
        ts = int(dt.timestamp())
        return ts - (ts % 1800)

    def _lookup_pred_archive(self, now_dt: datetime) -> float | None:
        """Return first-written ODE prediction for this 30-min slot (None on cache miss)."""
        return self.pred_archive.get(self._pred_archive_key(now_dt))

    def select_pred_indoor(self, now_dt: datetime) -> tuple[float | None, str]:
        """Select the pred_indoor value for the chart-log 30-min poll plus its source label.

        First-write-wins archive: pred_indoor reflects the ODE made ~4h ago ("archive").
        Falls back to current ODE[0] only during warmup, the first 4h after restart/install
        ("ode-warmup"). Returns (None, "none") when neither is available. Independent of
        the current indoor reading (Issue #1039).
        """
        archived = self._lookup_pred_archive(now_dt)
        if archived is not None:
            return archived, "archive"
        if self.last_predicted_indoor:
            return self.last_predicted_indoor[0].get("temp"), "ode-warmup"
        return None, "none"

    async def _record_v3_archive(self, now: datetime) -> None:
        """Archive v3's curve 1/4/12/24 h ahead (Issue #1492), first write wins; save at most hourly. Never raises.

        Occupant view: the scorecard on the Prediction accuracy page compares v4 against v3 at each look-ahead; before
        this only the 4 h value was kept, so v3's 1, 12 and 24 h cells could never fill in. Record-only: no decision
        reads this archive. Nothing is written while v3's curve is not built (v3 neither primary nor shadow).
        """
        archive = self.v3_archive
        if archive is None or not self.last_predicted_indoor:
            return
        try:
            curve: list[tuple[datetime, float]] = []
            for entry in self.last_predicted_indoor:
                try:
                    curve.append((datetime.fromisoformat(entry["ts"]), float(entry["temp"])))
                except KeyError, TypeError, ValueError:
                    continue
            if curve:
                archive.record(now, {"_ca": curve}, "_ca")
            mono = _monotonic()
            last = self._last_archive_save
            if archive.dirty and (last is None or mono - last >= V3_ARCHIVE_SAVE_MIN_INTERVAL_S):
                self._last_archive_save = mono
                await self.host.executor_job(archive.save)
        except Exception:  # noqa: BLE001 - record-only data must never break a coordinator cycle
            _LOGGER.warning("v3 archive: could not record this cycle's curve", exc_info=True)

    # ---- which engine ----

    def primary_engine_id(self) -> str:
        """The engine whose line is the DISPLAY's main prediction (Settings -> Prediction engine; default v4).

        DISPLAY ONLY (Issue #1230): no decision path calls this; control uses v3 in 0.9.4
        (``tests/test_v4_shadow_structural.py`` guards it). Never raises."""
        try:
            return prediction_engines.primary_id(self.host.config)
        except Exception:  # noqa: BLE001 - display only
            return "v4"

    def shadow_engine_id(self) -> str:
        """The optional comparison engine ("none" when unset or equal to the primary). Display only. Never raises."""
        try:
            return prediction_engines.shadow_id(self.host.config)
        except Exception:  # noqa: BLE001 - display only
            return "none"

    def engine_running(self, engine_id: str) -> bool:
        """True when ``engine_id`` is the primary or the shadow (at most two engines run, Issue #1230 O3).

        An engine that is neither primary nor shadow is not fitted, predicted or archived (v3's learning observations
        are inputs and always collected: ``prediction_engines.observations_running()``). Orchestration only: the
        answer never reaches a decision. A broken config reads as "running" for v3 and the default for v4."""
        try:
            return prediction_engines.is_running(self.host.config, engine_id)
        except Exception:  # noqa: BLE001 - display/orchestration only
            return engine_id in ("v3", "v4")

    def _v3_curve_wanted(self) -> bool:
        """Whether v3's modelled curve and 4 h archive are built this cycle: only while v3 is the primary or the shadow
        (Issue #1230 R6, X5). v3's learning observations are collected regardless. Orchestration only."""
        return self.engine_running("v3")

    def effective_engines(self) -> dict[str, str]:
        """The engines in force, keyed by their setting name, for the read-only Settings view (Issue #1775): the stored
        choice may be unavailable for this heating system or equal to the primary. Display only. Never raises."""
        return {
            "primary_engine": self.primary_engine_id(),
            "shadow_engine": self.shadow_engine_id(),
        }

    def prediction_engines_payload(self) -> dict[str, Any]:
        """The chart payload's engine block: primary/shadow, per-engine status, and the learning/fallback state.

        Logs once per episode when the primary has no usable fit (the display shows the schedule estimate)."""
        try:
            out = self.host.engine_state()
        except Exception:  # noqa: BLE001 - display only
            _LOGGER.debug("prediction engines payload failed", exc_info=True)
            return {"primary": "v4", "shadow": "none", "engines": [], "primary_state": "ready", "fallback": False}
        if out["fallback"]:
            if not self._fallback_logged:
                self._fallback_logged = True
                _LOGGER.info(
                    "Prediction engine %s has no usable fit yet: the display shows the schedule estimate, and "
                    "pre-heat, the ceiling guard and the time-of-use bank use their default "
                    "behaviour until it has learned (Issue #1398)",
                    out["primary"],
                )
        else:
            self._fallback_logged = False
        # Issue #1512: the pooled cycle model's fit beside the engines (source "cycle"); display only.
        try:
            cache = self.host.learning._state.thermal_model_cache
            out["cycle_model"] = {
                "source": "cycle",
                "heat": dict(cache["cycle_fit_heat"])
                if isinstance(cache, dict) and cache.get("cycle_fit_heat")
                else None,
                "cool": dict(cache["cycle_fit_cool"])
                if isinstance(cache, dict) and cache.get("cycle_fit_cool")
                else None,
            }
        except Exception:  # noqa: BLE001 - display only
            out["cycle_model"] = {"source": "cycle", "heat": None, "cool": None}
        return out

    def prediction_refit_note(self) -> str:
        """Issue #1529, for the AI investigator: the primary engine's last refit(s) came back unusable while its learned
        model stays in use ("" otherwise). Read-only diagnostics; the engine block computes it. Never raises."""
        try:
            return str(self.prediction_engines_payload().get("refit_note") or "")
        except Exception:  # noqa: BLE001 - diagnostics only
            return ""
