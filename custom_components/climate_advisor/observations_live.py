"""Learning from what the thermostat and the sensors report now (the v3 observations, Issues #114, #121, #587).

Occupant view: while the heating runs, while the house drifts with everything off, while the windows are open, while
the ventilator runs and while the sun shines, Climate Advisor takes a reading every few minutes. When such a stretch
ends it learns from it, or notes in one word why it taught nothing.

One open stretch per kind, kept in memory only: a stretch that a restart cuts is not learned from (Issue #1437). The
drift, airing and ventilator stretches are fitted from the chart's history (``HistoryFitsLive``); the observation here
only says when one has ended. The rejections live in the learning engine's own file.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.util import dt as dt_util

from . import ventilation as vent_input
from .const import (
    _VENT_SPLIT_TYPES,
    CONF_FAN_MODE,
    DEFAULT_FAN_MODE,
    FAN_MODE_DISABLED,
    OBS_TYPE_HVAC_COOL,
    OBS_TYPE_HVAC_HEAT,
    OBS_TYPE_PASSIVE_DECAY,
    OBS_TYPE_SOLAR_GAIN,
    OBS_TYPE_VENT_BYPASS_DECAY,
    OBS_TYPE_VENT_FAN_DECAY,
    OBS_TYPE_VENT_MECH_DECAY,
    OBS_TYPE_VENT_WINDOW_DECAY,
    REJECT_ABANDONED,
    REJECT_CYCLE_EXCLUDED_WINDOW_FAN,
    REJECT_CYCLE_GAP_RESTART,
    REJECT_CYCLE_NO_OFF_EDGE,
    REJECT_CYCLE_SENSOR_SWAP,
    REJECT_CYCLE_SETPOINT_CHANGE,
    REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION,
    REJECT_CYCLE_THERMOSTAT_UNAVAILABLE,
    REJECT_CYCLE_TOO_SHORT,
    REJECT_FAN_ACTIVATED,
    REJECT_HVAC_MODE_SWITCH,
    REJECT_HVAC_UNREPORTED,
    REJECT_INDOOR_UNAVAILABLE,
    REJECT_NEW_SESSION,
    REJECT_NO_INTERIOR_PEAK,
    REJECT_NO_K_PASSIVE,
    REJECT_OLS_BAD_FIT,
    REJECT_OLS_BOUNDS,
    REJECT_OLS_WRONG_SIGN,
    REJECT_SMALL_DELTA,
    REJECT_STRETCH_ENDED,
    REJECT_TOO_FEW_BLOCKS,
    REJECT_TOO_FEW_SAMPLES,
    REJECT_WINDOW_TOO_SHORT,
    THERMAL_MAX_ACTIVE_SAMPLES,
    THERMAL_MAX_OBS_SAMPLES,
    THERMAL_MIN_DECAY_SAMPLES,
    THERMAL_MIN_R_SQUARED,
    THERMAL_PASSIVE_MIN_DELTA_F,
    THERMAL_PASSIVE_MIN_SAMPLES,
    THERMAL_PASSIVE_SAMPLE_INTERVAL_S,
    THERMAL_ROLLING_MAX_WINDOW_MINUTES,
    THERMAL_ROLLING_MIN_DELTA_T_F,
    THERMAL_ROLLING_MIN_WINDOW_MINUTES,
    THERMAL_SOLAR_DAYTIME_END_H,
    THERMAL_SOLAR_DAYTIME_START_H,
    THERMAL_SOLAR_MIN_RATE_F_PER_HR,
    THERMAL_SOLAR_MIN_SAMPLES,
    THERMAL_SOLAR_SAMPLE_INTERVAL_S,
    THERMAL_VENT_MIN_SAMPLES,
    THERMAL_VENTILATED_MIN_DELTA_F,
)
from .hvac_action import is_hvac_compressor_active
from .time_utils import seconds_since
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

# Maximum rejection events retained per obs_type in the in-memory rejection log.
# Matches the per-obs-type cap enforced by LearningState.rejection_log on load.
REJECTION_LOG_CAP: int = 100

# Issue #1775: observation types whose end is a normal end of a stretch (the chart-log fit runs over it)
_STRETCH_OBS_TYPES: Final = (
    OBS_TYPE_PASSIVE_DECAY,
    OBS_TYPE_VENT_WINDOW_DECAY,
    OBS_TYPE_VENT_FAN_DECAY,
    OBS_TYPE_VENT_MECH_DECAY,  # Issue #1914
    OBS_TYPE_VENT_BYPASS_DECAY,
)


def run_extremum(obs_type: str, current: float | None, reading: float | None) -> float | None:
    """The running extremum of an HVAC run's indoor readings: the max for heat, the min for cool (Issue #1512).

    The old tracker kept the max for both, so a cooling run's "peak" was its starting temperature."""
    if reading is None:
        return current
    if current is None:
        return reading
    return min(current, reading) if obs_type == OBS_TYPE_HVAC_COOL else max(current, reading)


class ObservationsLive(ZonePart):
    """One zone's open observations and the reasons why earlier ones taught nothing. Event loop only."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self._pending: dict = {}  # keyed by obs_type string
        self._rejection_log: dict[str, list[dict]] = {}  # keyed by obs_type; capped at REJECTION_LOG_CAP
        # Issue #130 D16: fallback outdoor temp when weather entity is temporarily unavailable
        self._last_known_outdoor_f: float | None = None
        self._last_known_outdoor_ts: datetime | None = None
        self._mech_vent_last_on: dict[str, datetime] = {}  # Issue #1914: when each ventilator mode last ran

    # ---- life cycle ----

    def load(self, state: Mapping[str, Any]) -> None:
        """The rejections are the learning engine's to store: read before the zone's state, validated and capped."""
        loaded: object = self.host.learning._state.rejection_log  # restored JSON: may not be a dict
        self._rejection_log = (
            {k: v[-REJECTION_LOG_CAP:] if isinstance(v, list) else [] for k, v in loaded.items()}
            if isinstance(loaded, dict)
            else {}
        )

    def drop_all(self) -> None:
        """Learning is excluded from now on: nothing begun before is completed, and nothing is recorded."""
        self._pending.clear()

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def rejections(self, obs_type: str) -> list[dict]:
        """The recorded reasons why observations of ``obs_type`` taught nothing, oldest first."""
        return self._rejection_log.get(obs_type, [])

    # ---- starting and ending ----

    async def start_hvac(self, session_mode: str) -> None:
        """Begin a new HVAC thermal observation (heat or cool)."""
        if self.host.learning_exclusion():  # Issue #1545: paused / learning off / recalibrating
            return
        if not hasattr(self.host, "learning"):
            return
        obs_type = OBS_TYPE_HVAC_HEAT if session_mode == "heat" else OBS_TYPE_HVAC_COOL

        # Abandon any active non-HVAC observations — HVAC start contaminates them.
        # Reads the vent-split pair from _VENT_SPLIT_TYPES rather than hardcoding it a
        # third time (Issue #587).
        for _contaminated in (
            OBS_TYPE_PASSIVE_DECAY,
            *(t for t, _ in _VENT_SPLIT_TYPES),
            OBS_TYPE_SOLAR_GAIN,
        ):
            if _contaminated in self._pending:
                self._commit_if_sufficient(_contaminated, "hvac_started")

        if obs_type in self._pending:
            # Issue #1512: a finished run is committed at its off edge, so what is still pending here is a run
            # that never saw an off edge; it is rejected with its own code.
            self.abandon(obs_type, "new HVAC session started", reason_code=REJECT_NEW_SESSION)

        # Issue #1035: one sample read (Issue #895: .primary_value via _current_sample).
        # A session that starts while the indoor sensor is unavailable has no valid
        # start_indoor_f, so it is not started (and not learned) rather than seeded with 0.0.
        first_sample = self._current_sample(0.0)
        if first_sample is None:
            _LOGGER.info(
                "Thermal HVAC observation not started [zone=%s type=%s reason=%s n=0/? dt=0.00°F/? elapsed=0m]",
                self.host.log_id,
                obs_type,
                REJECT_INDOOR_UNAVAILABLE,
            )
            self.add_rejection(
                obs_type,
                {
                    "obs_type": obs_type,
                    "reason_code": REJECT_INDOOR_UNAVAILABLE,
                    "n_samples": 0,
                    "n_required": None,
                    "r_squared": None,
                    "r_squared_required": THERMAL_MIN_R_SQUARED,
                    "delta_t_f": 0.0,
                    "delta_t_required": None,
                    "elapsed_minutes": 0,
                    "sf_range": 0.0,
                    "indoor_direction": "flat",
                    "signal_f": None,
                    "minutes": 0.0,
                    "k_passive_source": None,
                    "timestamp": dt_util.now().isoformat(),
                },
            )
            await self.host.executor_job(self.host.learning.save_state)
            return
        _LOGGER.info(
            "_start_hvac_observation: zone=%s type=%s starting (prior obs=%s)",
            self.host.log_id,
            obs_type,
            list(self._pending.keys()),
        )

        now = dt_util.now()

        indoor = first_sample["indoor_temp_f"]
        import uuid as _uuid_mod

        obs: dict = {
            "obs_type": obs_type,
            "obs_id": str(_uuid_mod.uuid4()),
            "start_time": now.isoformat(),
            "status": "monitoring",
            # NOTE: HVAC obs intentionally omit 'samples' key.  Non-HVAC (passive, fan,
            # vent, solar) use 'samples'.  HVAC obs use 'active_samples' (the run itself; the run is
            # committed at the off edge, Issue #1512, so there is no post-run phase).  Adding a 'samples': [] here
            # would shadow active_samples in every fallback read that uses
            # obs.get('samples', obs.get('active_samples', [])), causing n=0 in
            # rejection logs and discarding all HVAC obs on restart. (Bug 1 fix)
            "flags_at_start": {},
            "schema_version": 1,
            # HVAC-specific fields (compatible with _commit_event_from_dict HVAC path)
            "event_id": str(_uuid_mod.uuid4()),
            "created_at": now.isoformat(),
            "hvac_mode": session_mode,
            "session_mode": session_mode,
            "active_start": now.isoformat(),
            "active_end": None,
            "active_samples": [],
            "start_indoor_f": indoor,
            "end_indoor_f": None,
            "peak_indoor_f": indoor,
            "start_outdoor_f": None,
            "session_minutes": None,
            "_phase": "active",
        }
        obs["active_samples"].append(first_sample)
        obs["start_outdoor_f"] = first_sample["outdoor_temp_f"]

        # Capture setpoint for diagnostic storage (swing is sampled separately, at the real on-transition)
        _climate_id = self.host.config.get("climate_entity", "")
        _cs_sw = self.host.hass.states.get(_climate_id) if _climate_id else None
        if _cs_sw is not None:
            _sp_f = self.host.thermostat_setpoint(_cs_sw, session_mode)
            if _sp_f is not None:
                obs["setpoint_f"] = round(_sp_f, 1)

        self._pending[obs_type] = obs
        await self.host.executor_job(self.host.learning.save_state)
        _LOGGER.info(
            "Thermal HVAC observation started: zone=%s obs_id=%s mode=%s indoor=%.1f°F",
            self.host.log_id,
            obs["obs_id"],
            session_mode,
            indoor,
        )

    def end_hvac(self, obs_type: str) -> None:
        """Drop the pending HVAC observation at the equipment's off edge (Issue #1512).

        The heating/cooling rate is no longer learned from this observation: the pooled cycle model fits it from the
        recorded cycles (``CycleRecordingLive``). What stays here is the bookkeeping the pipeline relies on: the pending
        active-phase observation is removed so the next run starts clean. A no-op if there is none.
        """
        obs = self._pending.get(obs_type)
        if obs is None or obs.get("_phase") != "active":
            return
        self._pending.pop(obs_type, None)

    def _start_decay(self, obs_type: str) -> None:
        """Create a new monitoring observation for a passive/fan/vent/solar type."""
        import uuid as _uuid_mod

        now = dt_util.now()
        obs: dict = {
            "obs_type": obs_type,
            "obs_id": str(_uuid_mod.uuid4()),
            "start_time": now.isoformat(),
            "status": "monitoring",
            "samples": [],
            "last_sample_time": None,
            "flags_at_start": {
                "sensor_open": self.host.any_sensor_open(),
                "fan_active": self.host.engine.fan_owner.active,
                "nat_vent_active": self.host.engine._natural_vent_active,
            },
            "schema_version": 1,
        }
        self._pending[obs_type] = obs
        _LOGGER.debug("Thermal decay observation started: obs_id=%s type=%s", obs["obs_id"], obs_type)

    # ---- sampling ----

    def sample_in_cycle(self) -> None:
        """Learn from the readings of now, in the 30-minute cycle, and log what is open."""
        self.sample()
        if self.pending_count:
            _LOGGER.info(
                "Thermal pipeline: %d pending observations active",
                self.pending_count,
            )

    def sample(self) -> None:
        """Sample all active observations and check trigger conditions for new ones."""
        if self.host.learning_exclusion():  # Issue #1545: paused / learning off / recalibrating
            return
        if not hasattr(self.host, "learning"):
            return

        # Issue #895: .primary_value, not .value (see _current_sample()); Issue #1676: None while recalibrating.
        indoor = self.host.learning_indoor_f()
        outdoor = self.host.outdoor_temp

        # Issue #130 D16: Use last-known outdoor temp if current reading is unavailable.
        # Outdoor temp changes slowly; a 30-min-stale reading is accurate to ±2°F —
        # sufficient for trigger gating and OLS.  Better than skipping samples entirely.
        if outdoor is None:
            _last_known = self._last_known_outdoor_f
            _last_known_ts = self._last_known_outdoor_ts
            if (
                _last_known is not None
                and _last_known_ts is not None
                and seconds_since(_last_known_ts, now=dt_util.now()) < 1800  # 30 min
            ):
                outdoor = _last_known
        if outdoor is not None and outdoor != self._last_known_outdoor_f:
            self._last_known_outdoor_f = outdoor
            self._last_known_outdoor_ts = dt_util.now()

        ae = self.host.engine

        now = dt_util.now()

        # Live HVAC action of the thermostat, read once for section B's trigger evaluation. (Issue #1512: the
        # post-run fan-pulse grace that also used this read is gone; a run is committed at its off edge, so there
        # is no post-run window for a blower pulse to contaminate.)
        _cs = self.host.hass.states.get(self.host.config["climate_entity"])
        _hvac_action_str = _cs.attributes.get("hvac_action", "").lower() if _cs else ""

        # A. Sample all active observations
        for obs_type, obs in list(self._pending.items()):
            if obs.get("status") != "monitoring":
                continue

            if indoor is None:
                continue

            if obs_type in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                active_start_str = obs.get("active_start")
                try:
                    # our own isoformat string: parse_datetime's None (unparseable) was never handled here
                    active_start = cast(datetime, dt_util.parse_datetime(active_start_str)) if active_start_str else now
                except Exception:
                    active_start = now
                elapsed = (now - active_start).total_seconds() / 60.0

                sample = self._current_sample(elapsed)
                if sample is None:
                    continue
                samples = obs["active_samples"]
                if len(samples) < THERMAL_MAX_ACTIVE_SAMPLES:
                    samples.append(sample)
                # Issue #1512: the run extremum, mode-aware (max for heat, min for cool; was max for both).
                obs["peak_indoor_f"] = run_extremum(obs_type, obs.get("peak_indoor_f"), indoor)
            else:
                # passive/fan/vent/solar: append to samples list
                elapsed = 0.0
                start_str = obs.get("start_time")
                if start_str:
                    try:
                        start_ts = dt_util.parse_datetime(start_str)
                        if start_ts:
                            elapsed = (now - start_ts).total_seconds() / 60.0
                    except Exception:
                        pass
                sample = self._current_sample(elapsed)
                if sample is None:
                    continue
                samples_list = obs.setdefault("samples", [])
                if len(samples_list) >= THERMAL_MAX_OBS_SAMPLES:
                    self._commit_if_sufficient(obs_type, "max_samples_reached")
                else:
                    # H1: per-type decimation gate — slow phenomena at full poll rate yield noise
                    _interval_map = {
                        OBS_TYPE_PASSIVE_DECAY: THERMAL_PASSIVE_SAMPLE_INTERVAL_S,
                        OBS_TYPE_VENT_WINDOW_DECAY: THERMAL_PASSIVE_SAMPLE_INTERVAL_S,
                        OBS_TYPE_VENT_FAN_DECAY: THERMAL_PASSIVE_SAMPLE_INTERVAL_S,
                        OBS_TYPE_VENT_MECH_DECAY: THERMAL_PASSIVE_SAMPLE_INTERVAL_S,  # Issue #1914
                        OBS_TYPE_VENT_BYPASS_DECAY: THERMAL_PASSIVE_SAMPLE_INTERVAL_S,
                        OBS_TYPE_SOLAR_GAIN: THERMAL_SOLAR_SAMPLE_INTERVAL_S,
                    }
                    _interval_s = _interval_map.get(obs_type, 0)
                    _last_s = obs.get("last_sample_time")
                    _elapsed_since_last = (
                        (now - cast(datetime, dt_util.parse_datetime(_last_s))).total_seconds()
                        if _last_s
                        else _interval_s + 1
                    )
                    if _elapsed_since_last >= _interval_s:
                        if obs_type in (OBS_TYPE_VENT_WINDOW_DECAY, OBS_TYPE_VENT_FAN_DECAY):
                            sample["solar_factor"] = self.host.sun_strength(now.hour)
                        samples_list.append(sample)
                        obs["last_sample_time"] = now.isoformat()

        # B. Check trigger conditions for new non-HVAC observations
        _hvac_active = (
            OBS_TYPE_HVAC_HEAT in self._pending and self._pending[OBS_TYPE_HVAC_HEAT].get("_phase") == "active"
        ) or (OBS_TYPE_HVAC_COOL in self._pending and self._pending[OBS_TYPE_HVAC_COOL].get("_phase") == "active")
        # _cs/_hvac_action_str: live HVAC action from thermostat — already read above,
        # before section A, and reused here (Issue #1009 dedup).
        _is_heating_cooling = is_hvac_compressor_active(_hvac_action_str)
        # Issue #1536: a heating/cooling mode with hvac_action missing or "fan" may be an UNREPORTED run (a thermostat
        # that does not report, or the blower's overrun/coast): excluding that stretch from the sun and closed-house
        # rates is not inferring a run (owner decision 2026-11-13), it only keeps unknown heat out of them. Heat and
        # cool alike.
        _hvac_unreported = (
            _cs is not None
            and str(_cs.state) in ("heat", "cool", "heat_cool", "auto")
            and _hvac_action_str in ("", "fan")
        )
        _fan_active = ae.fan_owner.active or ae._natural_vent_active
        # Issue #1505: the vent split keys on the PHYSICAL fan (the same read the chart log's ``fan_running`` uses);
        # a session armed with the fan paused between cycles is neither windows-only nor fan.
        _fan_running = bool(self.host.fan_running())
        _vent_paused = _fan_active and not _fan_running
        _sensor_open = self.host.any_sensor_open()
        # Issue #1914: the mechanical ventilator's modes now, and whether the house is still settling after it ran
        _mech = self._mech_vent_state(now)

        if indoor is not None and outdoor is not None:
            _delta = abs(indoor - outdoor)

            _LOGGER.debug(
                "Thermal trigger eval: zone=%s indoor=%.1f outdoor=%.1f delta=%.1f "
                "fan=%s nat_vent=%s sensor_open=%s hvac_action=%s pending=%s",
                self.host.config.get("climate_entity"),
                indoor,
                outdoor,
                _delta,
                ae.fan_owner.active,
                ae._natural_vent_active,
                _sensor_open,
                _hvac_action_str,
                list(self._pending.keys()),
            )

            if (
                OBS_TYPE_PASSIVE_DECAY not in self._pending
                and not _is_heating_cooling
                and not _hvac_unreported
                and not _hvac_active
                and not _fan_active
                and not _sensor_open
                and not _mech["any"]
                and _delta >= THERMAL_PASSIVE_MIN_DELTA_F
            ):
                self._start_decay(OBS_TYPE_PASSIVE_DECAY)

            # Issue #1914: windows closed, HVAC idle, no fan, the ventilator running in one mode (and settled after
            # the other): its own observation kind, never k_passive. One table for both modes.
            for _mv_type, _mv_kind, _mv_mode, _mv_field in vent_input.MECH_VENT_TYPES:
                if (
                    _mv_type not in self._pending
                    and _mech["on"][_mv_kind]
                    and not _mech["settling_other"][_mv_kind]
                    and not _sensor_open
                    and not _is_heating_cooling
                    and not _hvac_unreported
                    and not _hvac_active
                    and not _fan_active
                    and _delta >= THERMAL_VENTILATED_MIN_DELTA_F
                ):
                    self._start_decay(_mv_type)

            # Issue #587: fan_only_decay (fan on, windows closed) is retired outright —
            # it is NOT folded into vent_fan_decay (which requires windows open AND fan
            # on). ventilated_decay is split into vent_window_decay (fan off) and
            # vent_fan_decay (fan on) via one shared table-driven loop rather than two
            # near-identical `if` blocks — see _VENT_SPLIT_TYPES' module docstring for
            # why (this codebase has a documented history of exactly that drift, in
            # nat-vent's parallel-function precedent).
            for _vt_type, _vt_fan_state in _VENT_SPLIT_TYPES:
                if (
                    _vt_type not in self._pending
                    and _sensor_open
                    and not _vent_paused
                    and _fan_running == _vt_fan_state
                    and not _is_heating_cooling
                    and _delta >= THERMAL_VENTILATED_MIN_DELTA_F
                ):
                    self._start_decay(_vt_type)

            _hour = now.hour
            if (
                OBS_TYPE_SOLAR_GAIN not in self._pending
                and not _is_heating_cooling
                and not _hvac_unreported
                and not _fan_active
                and not _sensor_open
                and not _mech["any"]
                and THERMAL_SOLAR_DAYTIME_START_H <= _hour < THERMAL_SOLAR_DAYTIME_END_H
            ):
                self._start_decay(OBS_TYPE_SOLAR_GAIN)

        # C. Check commit/abandon conditions for each monitoring observation
        for obs_type in list(self._pending.keys()):
            obs = self._pending.get(obs_type)
            if obs is None or obs.get("status") != "monitoring":
                continue

            if obs_type in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                # An HVAC run is committed (or rejected with a code) at its off edge, Issue #1512
                continue

            samples_list = obs.get("samples", [])

            if obs_type == OBS_TYPE_PASSIVE_DECAY:
                # Issue #137: consecutive-pair OLS replaced by chart_log endpoint estimator.
                # passive_decay observation tracks passive conditions (no HVAC/fan/sensors);
                # when it ends, trigger the chart_log fit rather than running OLS.
                if _is_heating_cooling or _hvac_active:
                    self.host.history_fits.fit_passive(backfill=False)
                    self.abandon(obs_type, "hvac_started", reason_code=REJECT_STRETCH_ENDED)
                elif _hvac_unreported:
                    self.abandon(
                        obs_type, "heating/cooling mode with no run reported", reason_code=REJECT_HVAC_UNREPORTED
                    )
                elif _sensor_open:
                    self.host.history_fits.fit_passive(backfill=False)
                    self.abandon(obs_type, "sensor_opened", reason_code=REJECT_STRETCH_ENDED)
                elif _fan_active:
                    self.host.history_fits.fit_passive(backfill=False)
                    self.abandon(obs_type, "fan_activated", reason_code=REJECT_STRETCH_ENDED)
                elif _mech["running"]:  # Issue #1914
                    self.host.history_fits.fit_passive(backfill=False)
                    self.abandon(obs_type, "ventilation_started", reason_code=REJECT_STRETCH_ENDED)
                elif indoor is not None and outdoor is not None and abs(indoor - outdoor) < THERMAL_PASSIVE_MIN_DELTA_F:
                    recent_temps = [s["indoor_temp_f"] for s in samples_list[-5:]] if len(samples_list) >= 5 else []
                    if recent_temps and (max(recent_temps) - min(recent_temps)) < 0.1:
                        self.host.history_fits.fit_passive(backfill=False)
                        self.abandon(obs_type, "equilibrium_reached", reason_code=REJECT_STRETCH_ENDED)
                else:
                    _max_samples = THERMAL_ROLLING_MAX_WINDOW_MINUTES // (THERMAL_PASSIVE_SAMPLE_INTERVAL_S // 60)
                    if len(samples_list) >= _max_samples:
                        # Hard time cap reached — trigger fit and end observation
                        self.host.history_fits.fit_passive(backfill=False)
                        self.abandon(obs_type, "max_window_reached", reason_code=REJECT_STRETCH_ENDED)

            elif obs_type in (OBS_TYPE_VENT_WINDOW_DECAY, OBS_TYPE_VENT_FAN_DECAY):
                self._evaluate_vent_split(
                    obs_type,
                    obs,
                    samples_list,
                    now,
                    indoor,
                    _fan_running,
                    _vent_paused,
                    _sensor_open,
                    _is_heating_cooling,
                    _hvac_active,
                )

            elif obs_type in (OBS_TYPE_VENT_MECH_DECAY, OBS_TYPE_VENT_BYPASS_DECAY):
                self._evaluate_mech_vent(
                    obs_type,
                    obs,
                    now,
                    _mech,
                    _sensor_open,
                    _is_heating_cooling or _hvac_active,
                    _hvac_unreported,
                    _fan_active,
                )

            elif obs_type == OBS_TYPE_SOLAR_GAIN:
                # Two-threshold accumulation (Issue #126): signal = indoor ΔT sufficient
                _sg_temps = [s["indoor_temp_f"] for s in samples_list if "indoor_temp_f" in s]
                _sg_signal = (max(_sg_temps) - min(_sg_temps)) >= THERMAL_ROLLING_MIN_DELTA_T_F if _sg_temps else False
                if self._evaluate_rolling_window(obs_type, obs, _sg_signal, skip_delta_guard=False):
                    continue
                if _is_heating_cooling or _hvac_active:
                    self.abandon(obs_type, "hvac_started")
                elif _hvac_unreported:
                    self.abandon(
                        obs_type, "heating/cooling mode with no run reported", reason_code=REJECT_HVAC_UNREPORTED
                    )
                elif _sensor_open:
                    self.abandon(obs_type, "sensor_opened")
                elif _fan_active:
                    self.abandon(obs_type, "fan_activated", reason_code=REJECT_FAN_ACTIVATED)
                elif _mech["running"]:  # Issue #1914: outdoor air through the ventilator is not the sun
                    self.abandon(obs_type, "ventilation_started")
                elif not (THERMAL_SOLAR_DAYTIME_START_H <= now.hour < THERMAL_SOLAR_DAYTIME_END_H):
                    self.abandon(obs_type, "outside_daytime")
                elif len(samples_list) >= 5:
                    recent_indoor = [s["indoor_temp_f"] for s in samples_list[-5:]]
                    # Only abandon if 3+ consecutive samples are each lower than the previous
                    # (guards against brief cloud-pass dips triggering premature abandonment)
                    _falling_streak = sum(
                        1 for i in range(1, len(recent_indoor)) if recent_indoor[i] < recent_indoor[i - 1]
                    )
                    if _falling_streak >= 3:
                        self._commit_if_sufficient(obs_type, "temperature_falling")
                    elif len(samples_list) >= THERMAL_SOLAR_MIN_SAMPLES and indoor is not None:
                        _first_ts = dt_util.parse_datetime(samples_list[0]["timestamp"])
                        elapsed_h = (now - _first_ts).total_seconds() / 3600.0 if _first_ts else 0.0
                        if elapsed_h > 0:
                            mean_rate = (
                                samples_list[-1]["indoor_temp_f"] - samples_list[0]["indoor_temp_f"]
                            ) / elapsed_h
                            if mean_rate >= THERMAL_SOLAR_MIN_RATE_F_PER_HR:
                                self._commit_if_sufficient(obs_type, "insufficient_rate")

    def sample_running(self, action: str) -> None:
        """The thermostat reported something during a run: one more sample, at most one a minute.

        ``action`` is "heating" or "cooling". Short runs (< 5 min) fall between two ``sample`` ticks.
        """
        _active_obs_type = OBS_TYPE_HVAC_HEAT if action == "heating" else OBS_TYPE_HVAC_COOL
        _active_obs = self._pending.get(_active_obs_type)
        _obs_phase_ok = _active_obs is not None and _active_obs.get("_phase") == "active"
        if _active_obs is not None and _obs_phase_ok and _active_obs.get("status") == "monitoring":
            _active_start_str = _active_obs.get("active_start")
            try:
                _active_start_ts = dt_util.parse_datetime(_active_start_str) if _active_start_str else None
                _elapsed_active = (dt_util.now() - _active_start_ts).total_seconds() / 60.0 if _active_start_ts else 0.0
            except Exception:
                _elapsed_active = 0.0
            # Decimation gate: at least 60 s between event-driven samples
            _last_evt_str = _active_obs.get("last_event_sample_time")
            _elapsed_since_last = 61.0  # default: allow first sample
            if _last_evt_str:
                try:
                    _last_evt_ts = dt_util.parse_datetime(_last_evt_str)
                    if _last_evt_ts:
                        _elapsed_since_last = (dt_util.now() - _last_evt_ts).total_seconds()
                except Exception:
                    pass
            if _elapsed_since_last >= 60.0:
                _evt_sample = self._current_sample(_elapsed_active)
                _active_samples = _active_obs.get("active_samples", [])
                if _evt_sample is None:
                    # Issue #1035: no fake 0.0 sample; leave last_event_sample_time
                    # untouched so the next thermostat event retries.
                    _LOGGER.debug(
                        "Event-driven HVAC sample skipped: type=%s reason=indoor_unavailable",
                        _active_obs_type,
                    )
                elif len(_active_samples) < THERMAL_MAX_ACTIVE_SAMPLES:
                    _active_samples.append(_evt_sample)
                    _active_obs["last_event_sample_time"] = dt_util.now().isoformat()
                    _active_obs["peak_indoor_f"] = run_extremum(
                        _active_obs_type, _active_obs.get("peak_indoor_f"), _evt_sample.get("indoor_temp_f")
                    )
                    _LOGGER.debug(
                        "Event-driven HVAC sample added: type=%s n_active=%d elapsed=%.1fmin",
                        _active_obs_type,
                        len(_active_samples),
                        _elapsed_active,
                    )

    def _current_sample(self, elapsed_minutes: float) -> dict | None:
        """Build a sample dict from current sensor readings.

        Issue #1035: returns ``None`` when the indoor or outdoor reading is unavailable,
        instead of a fake 0.0 that thermal learning would fit as a real temperature.
        Callers must skip (not append) on ``None``.

        Issue #895: deliberately reads ``.primary_value``, never ``.value`` — the
        thermal model fits the whole house's envelope and must never see the
        sleep-window sensor swap, even when it's active for comfort/display purposes
        elsewhere in the same cycle. See indoor_temp.py's module docstring.
        """
        indoor = self.host.learning_indoor_f()
        # Issue #1337: with the weather service down this is the sensor or the kept forecast, never the 65°F
        # placeholder, which learning would otherwise fit as a real outdoor temperature.
        outdoor = self.host.learning_outdoor_f()
        if indoor is None or outdoor is None:
            return None
        return {
            "timestamp": dt_util.now().isoformat(),
            "indoor_temp_f": indoor,
            "outdoor_temp_f": outdoor,
            "elapsed_minutes": elapsed_minutes,
        }

    def _mech_vent_state(self, now: datetime) -> dict[str, Any]:
        """The ventilator now, for the live learning triggers (Issue #1914).

        ``on[kind]``: that mode is running; ``running``: either is; ``any``: running or still settling (within
        ``ventilation.VENT_SETTLE_MINUTES`` after either mode last ran: not a closed-house stretch yet);
        ``settling_other[kind]``: the OTHER mode ran within the settle time. The last-run times are in memory only
        (after a restart the tail is not known; the chart_log fits apply it from the rows).
        """
        recovery, outdoor_air = self.host.ventilation_fractions(now)
        on = {vent_input.KIND_RECOVERY: recovery > 0.0, vent_input.KIND_OUTDOOR_AIR: outdoor_air > 0.0}
        last: dict[str, datetime] = self._mech_vent_last_on
        for kind, running in on.items():
            if running:
                last[kind] = now
        self._mech_vent_last_on = last
        settle_s = vent_input.VENT_SETTLE_MINUTES * 60

        def _settling(kind: str) -> bool:
            t = last.get(kind)
            return not on[kind] and t is not None and 0 <= seconds_since(t, now=now) < settle_s

        other = {
            vent_input.KIND_RECOVERY: vent_input.KIND_OUTDOOR_AIR,
            vent_input.KIND_OUTDOOR_AIR: vent_input.KIND_RECOVERY,
        }
        running = any(on.values())
        return {
            "on": on,
            "running": running,
            "any": running or any(_settling(k) for k in on),
            "settling_other": {k: _settling(other[k]) for k in on},
        }

    # ---- the end of a stretch ----

    def _evaluate_mech_vent(
        self,
        obs_type: str,
        obs: dict,
        now: datetime,
        mech: dict[str, Any],
        sensor_open: bool,
        hvac_running: bool,
        hvac_unreported: bool,
        fan_active: bool,
    ) -> None:
        """End of a mechanical-ventilation stretch (Issue #1914), like the window split's
        (``_evaluate_vent_split``): the live observation only marks the stretch; when it ends the chart_log fit
        learns from it."""
        kind = next(k for t, k, _m, _f in vent_input.MECH_VENT_TYPES if t == obs_type)
        reason: str | None = None
        if hvac_unreported:
            self.abandon(obs_type, "heating/cooling mode with no run reported", reason_code=REJECT_HVAC_UNREPORTED)
            return
        if not mech["on"][kind]:
            reason = "ventilation_stopped"
        elif mech["settling_other"][kind]:
            reason = "ventilation_mode_changed"
        elif sensor_open:
            reason = "sensor_opened"
        elif hvac_running:
            reason = "hvac_started"
        elif fan_active:
            reason = "fan_activated"
        elif self._elapsed_minutes(obs, now) >= THERMAL_ROLLING_MAX_WINDOW_MINUTES:
            # still going: a deliberate re-open (no fit yet, the window is still growing), not an outcome
            self.abandon(obs_type, "max_window_exceeded", record=False)
            return
        if reason is not None:
            self.host.history_fits.fit_ventilator(kind, backfill=False)
            self.abandon(obs_type, reason, reason_code=REJECT_STRETCH_ENDED)

    @staticmethod
    def _elapsed_minutes(obs: dict, now: datetime) -> float:
        """Minutes since an observation started (0 when its start is missing or unreadable)."""
        try:
            start = dt_util.parse_datetime(obs.get("start_time") or "")
        except Exception:  # noqa: BLE001 - a bad stamp reads as "just started"
            return 0.0
        return (now - start).total_seconds() / 60.0 if start else 0.0

    def _evaluate_vent_split(
        self,
        obs_type: str,
        obs: dict,
        samples_list: list[dict],
        now: datetime,
        indoor: float | None,
        _fan_running: bool,
        _vent_paused: bool,
        _sensor_open: bool,
        _is_heating_cooling: bool,
        _hvac_active: bool,
    ) -> None:
        """Shared end-of-stretch evaluation for both vent_window_decay and vent_fan_decay.

        Single source of truth for the split (Issue #587) — do not reimplement this per-type.
        Issue #1505: like passive_decay since Issue #137, the live observation only marks the
        ventilated stretch; when the stretch ends (fan state flipped or paused, windows closed,
        heating/cooling started, the rolling-window cap) the chart_log fit learns from it, with
        the one regime rule (``ventilation_row_states``: physical fan, settle times, solar
        guard). The live samples are no longer fitted on their own: that second learner counted a
        paused session as "fan on", fitted daytime stretches and the hour after the fan stopped,
        and is what put Zone 1's windows-only rate at 0.150/h against a measured ~0.02.
        """
        my_fan_state = dict(_VENT_SPLIT_TYPES)[obs_type]
        run_chart_log_fit = self.host.history_fits.fit_windows if not my_fan_state else self.host.history_fits.fit_fan
        reason: str | None = None
        if _vent_paused:
            reason = "fan_paused"
        elif _fan_running != my_fan_state:
            reason = "fan_activated" if not my_fan_state else "fan_stopped"
        elif not _sensor_open:
            reason = "sensors_closed"
        elif _is_heating_cooling or _hvac_active:
            reason = "hvac_started"
        elif self._elapsed_minutes(obs, now) >= THERMAL_ROLLING_MAX_WINDOW_MINUTES:
            # The stretch is still going: no fit yet (its chart_log window is still growing, and a fit now plus one
            # at the real end would record two overlapping windows). The next trigger re-opens the observation.
            # Issue #1775: a deliberate re-open, not an outcome: nothing goes in the rejection log
            self.abandon(obs_type, "max_window_exceeded", record=False)
            return
        if reason is not None:
            run_chart_log_fit(backfill=False)
            # Issue #1775: the fit above already ran over the stretch, so its end is not a rejection
            self.abandon(obs_type, reason, reason_code=REJECT_STRETCH_ENDED)

    def _evaluate_rolling_window(
        self,
        obs_type: str,
        obs: dict,
        signal_sufficient: bool,
        skip_delta_guard: bool = False,
    ) -> bool:
        """Evaluate whether a condition-bounded observation should commit, keep alive, or abandon.

        Returns True if the observation was committed or abandoned (caller should ``continue``).
        Returns False if the observation should keep collecting samples.

        Two-threshold logic (Issue #126):
        - Before THERMAL_ROLLING_MIN_WINDOW_MINUTES AND no signal: keep collecting.
        - After THERMAL_ROLLING_MIN_WINDOW_MINUTES AND signal sufficient: commit now.
        - After THERMAL_ROLLING_MAX_WINDOW_MINUTES: commit if enough samples, else abandon.
        - Between min and max with insufficient signal: log and keep collecting.
        """
        now = dt_util.now()
        start_str = obs.get("start_time")
        elapsed = 0.0
        if start_str:
            try:
                start_ts = dt_util.parse_datetime(start_str)
                if start_ts:
                    elapsed = (now - start_ts).total_seconds() / 60.0
            except Exception:
                pass

        # Too early and no signal yet — keep accumulating
        if elapsed < THERMAL_ROLLING_MIN_WINDOW_MINUTES and not signal_sufficient:
            return False

        # Ready to commit: min window elapsed AND signal is present
        if elapsed >= THERMAL_ROLLING_MIN_WINDOW_MINUTES and signal_sufficient:
            self._commit_rolling_window(obs_type, obs, skip_delta_guard=skip_delta_guard)
            return True

        # Hard cap reached — commit if enough samples, else abandon
        if elapsed >= THERMAL_ROLLING_MAX_WINDOW_MINUTES:
            samples = obs.get("samples", [])
            if len(samples) >= THERMAL_MIN_DECAY_SAMPLES + 1:
                self._commit_rolling_window(obs_type, obs, skip_delta_guard=True)
            else:
                self.abandon(
                    obs_type,
                    "max_window_exceeded",
                    reason_code="max_window_exceeded",
                    elapsed_minutes=int(elapsed),
                )
            return True

        # Between min and max window, signal not yet sufficient — log and keep alive
        if elapsed >= THERMAL_ROLLING_MIN_WINDOW_MINUTES:
            samples = obs.get("samples", [])
            temps = [s["indoor_temp_f"] for s in samples if "indoor_temp_f" in s]
            delta = round(max(temps) - min(temps), 2) if temps else 0.0
            _LOGGER.info(
                "Thermal rolling window: obs_type=%s keeping alive "
                "(elapsed=%.0fmin delta=%.2f degF < %.2f degF needed, max=%dmin)",
                obs_type,
                elapsed,
                delta,
                THERMAL_ROLLING_MIN_DELTA_T_F,
                THERMAL_ROLLING_MAX_WINDOW_MINUTES,
            )
            # Trim oldest samples to prevent unbounded growth (~96 max at 5-min cadence over 4h)
            if len(samples) > 96:
                obs["samples"] = samples[-96:]
        return False

    def _commit_rolling_window(self, obs_type: str, obs: dict, *, skip_delta_guard: bool = False) -> None:
        """Commit a rolling-window observation, bypassing the full min_samples threshold.

        Rolling windows are short by design (THERMAL_ROLLING_MIN_WINDOW_MINUTES = 30 min,
        THERMAL_PASSIVE_SAMPLE_INTERVAL_S = 300 s → ~6 samples). The normal min_samples
        threshold (e.g. THERMAL_PASSIVE_MIN_SAMPLES = 30) is calibrated for long overnight
        obs. For rolling windows we require ≥ THERMAL_MIN_DECAY_SAMPLES + 1 (= 5) samples
        and a ΔT ≥ THERMAL_ROLLING_MIN_DELTA_T_F to ensure the OLS regression has signal.

        ``skip_delta_guard`` should be set for vent/fan obs types where the signal
        guarantee is the indoor-outdoor differential (already checked by caller) rather
        than the indoor temperature trend.
        """
        samples = obs.get("samples", [])
        _start_ts = dt_util.parse_datetime(obs.get("start_time", "")) if obs.get("start_time") else None
        _elapsed = round((dt_util.now() - _start_ts).total_seconds() / 60.0, 1) if _start_ts else None
        _temps = [s["indoor_temp_f"] for s in samples if "indoor_temp_f" in s]
        _outdoor = samples[-1].get("outdoor_temp_f") if samples else None
        _LOGGER.info(
            "Thermal rolling window: obs_type=%s n=%d elapsed=%.1fmin indoor=[%.1f..%.1f] (ΔT=%.2f°F) outdoor=%s",
            obs_type,
            len(samples),
            _elapsed or 0,
            min(_temps) if _temps else 0,
            max(_temps) if _temps else 0,
            (max(_temps) - min(_temps)) if _temps else 0,
            f"{_outdoor:.1f}" if _outdoor is not None else "?",
        )
        if len(samples) < THERMAL_MIN_DECAY_SAMPLES + 1:
            self.abandon(obs_type, "window_elapsed_too_few_samples")
            return
        if not skip_delta_guard:
            temps = [s["indoor_temp_f"] for s in samples]
            if max(temps) - min(temps) < THERMAL_ROLLING_MIN_DELTA_T_F:
                _LOGGER.info(
                    "Abandoning rolling window %s: insufficient total ΔT (%.3f degF < %.3f degF)",
                    obs_type,
                    max(temps) - min(temps),
                    THERMAL_ROLLING_MIN_DELTA_T_F,
                )
                self._pending.pop(obs_type, None)
                return
        obs["status"] = "committing"
        self.host.spawn(self._commit(obs_type, force_grade="low"))

    def _commit_if_sufficient(self, obs_type: str, abandon_reason: str) -> None:
        """Commit if enough samples exist, else abandon."""
        obs = self._pending.get(obs_type)
        if obs is None:
            return
        samples = obs.get("samples", obs.get("active_samples", []))
        min_samples = {
            OBS_TYPE_PASSIVE_DECAY: THERMAL_PASSIVE_MIN_SAMPLES,
            OBS_TYPE_VENT_WINDOW_DECAY: THERMAL_VENT_MIN_SAMPLES,
            OBS_TYPE_VENT_FAN_DECAY: THERMAL_VENT_MIN_SAMPLES,
            OBS_TYPE_VENT_MECH_DECAY: THERMAL_VENT_MIN_SAMPLES,  # Issue #1914
            OBS_TYPE_VENT_BYPASS_DECAY: THERMAL_VENT_MIN_SAMPLES,
            OBS_TYPE_SOLAR_GAIN: THERMAL_SOLAR_MIN_SAMPLES,
        }.get(obs_type, 10)
        if len(samples) >= min_samples:
            # H2: total-ΔT guard for short windows — prevent noise-fitting on near-flat data
            if len(samples) < 10:
                temps = [s["indoor_temp_f"] for s in samples]
                if temps and (max(temps) - min(temps)) < THERMAL_ROLLING_MIN_DELTA_T_F:
                    _LOGGER.debug(
                        "Abandoning %s: insufficient total delta in short window (%.3f°F < %.3f°F)",
                        obs_type,
                        max(temps) - min(temps),
                        THERMAL_ROLLING_MIN_DELTA_T_F,
                    )
                    self._pending.pop(obs_type, None)
                    return
            obs["status"] = "committing"  # prevent duplicate commit on next poll
            self.host.spawn(self._commit(obs_type, force_grade="low"))
        else:
            self.abandon(obs_type, abandon_reason)

    async def _commit(self, obs_type: str, force_grade: str | None = None) -> None:
        """Commit a pending observation to the learning engine."""
        obs = self._pending.get(obs_type)
        if obs is None:
            return
        if self.host.learning_fits_blocked():
            # Issue #1545: paused or learning off: the observation is dropped, not fitted
            self._pending.pop(obs_type, None)
            await self.host.executor_job(self.host.learning.save_state)
            return

        obs_result, reject_code, r_squared = await self.host.executor_job(
            self.host.learning._commit_event_from_dict,
            obs,
            force_grade,
            obs_type,
        )

        if obs_result is not None:
            if obs_type in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                self.host.count_thermal_session()
            self._pending.pop(obs_type, None)
            await self.host.executor_job(self.host.learning.save_state)
        else:
            # Learning engine rejected (OLS bad fit, wrong sign, bounds, etc.).
            # Route through abandon so the rejection enters _rejection_log
            # and the health surface stays accurate.
            self.abandon(
                obs_type,
                "ols_rejected",
                reason_code=reject_code or REJECT_OLS_BAD_FIT,
                r_squared=r_squared,
                n_required=THERMAL_MIN_DECAY_SAMPLES,
            )
            await self.host.executor_job(self.host.learning.save_state)

    # ---- what taught nothing, and why ----

    def abandon(
        self,
        obs_type: str,
        reason: str,
        *,
        reason_code: str | None = None,
        r_squared: float | None = None,
        n_required: int | None = None,
        delta_t_required: float | None = None,
        elapsed_minutes: int | None = None,
        signal_f: float | None = None,
        minutes: float | None = None,
        k_passive_source: str | None = None,
        record: bool = True,
    ) -> None:
        """Discard a pending observation and emit a structured rejection event.

        ``record=False`` (Issue #1775) only drops the pending observation: a deliberate re-open of a stretch that is
        still going leaves no rejection event, no log line and no save.
        """
        obs = self._pending.pop(obs_type, None)
        if obs is None or not record:
            return
        if elapsed_minutes is None and obs is not None:
            _start_str = obs.get("start_time")
            if _start_str:
                try:
                    _start_ts = dt_util.parse_datetime(_start_str)
                    if _start_ts:
                        elapsed_minutes = int((dt_util.now() - _start_ts).total_seconds() / 60)
                except Exception:
                    pass
        # Bug 1 fix: For HVAC obs, prefer active_samples over the generic 'samples' key.  Pre-fix HVAC obs
        # dicts had 'samples': [] which shadows active_samples in the fallback chain, causing n=0
        # to be logged even when active_samples has real data.
        _obs_type_ab = obs.get("obs_type", obs_type)
        _hvac_types_ab = {OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL}
        if _obs_type_ab in _hvac_types_ab:
            samples = obs.get("active_samples", [])
            # If still empty, fall back to generic 'samples' (legacy migration path)
            if not samples:
                samples = obs.get("samples", [])
        else:
            samples = obs.get("samples", obs.get("active_samples", []))
        delta_f = 0.0
        if len(samples) >= 2:
            first = samples[0].get("indoor_temp_f", samples[0].get("indoor_f", 0))
            last = samples[-1].get("indoor_temp_f", samples[-1].get("indoor_f", 0))
            delta_f = round(abs(last - first), 2)
        _sf_vals_ab = [s.get("solar_factor", 0.0) for s in samples if "solar_factor" in s]
        _sf_range_ab = round(max(_sf_vals_ab) - min(_sf_vals_ab), 2) if len(_sf_vals_ab) >= 2 else 0.0
        _temps_ab = [s.get("indoor_temp_f", 0.0) for s in samples if "indoor_temp_f" in s]
        _dir_ab = (
            "rising"
            if len(_temps_ab) >= 2 and _temps_ab[-1] > _temps_ab[0] + 0.1
            else "falling"
            if len(_temps_ab) >= 2 and _temps_ab[-1] < _temps_ab[0] - 0.1
            else "flat"
        )
        _LOGGER.info(
            "Thermal obs abandoned [type=%s reason=%s n=%d/%s dt=%.2f°F/%s elapsed=%sm]",
            obs_type,
            reason_code or reason,
            len(samples),
            str(n_required) if n_required is not None else "?",
            delta_f,
            f"{delta_t_required:.2f}" if delta_t_required is not None else "?",
            str(elapsed_minutes) if elapsed_minutes is not None else "?",
        )
        event = {
            "obs_type": obs_type,
            "reason_code": reason_code or REJECT_ABANDONED,
            # Issue #1775: the free-text reason, additive (older stored events have none; readers fall back to the code)
            "reason": reason,
            "n_samples": len(samples),
            "n_required": n_required,
            "r_squared": r_squared,
            "r_squared_required": THERMAL_MIN_R_SQUARED,
            "delta_t_f": delta_f,
            "delta_t_required": delta_t_required,
            "elapsed_minutes": elapsed_minutes,
            "sf_range": _sf_range_ab,
            "indoor_direction": _dir_ab,
            "timestamp": dt_util.now().isoformat(),
        }
        # Issue #1512: what the rejection saw. HVAC events always carry the three keys (None when unknown):
        # sensor.py, learning_db.py and thermal_health.py read them.
        if _obs_type_ab in _hvac_types_ab:
            if signal_f is None and obs.get("start_indoor_f") is not None and samples:
                _last_ind = samples[-1].get("indoor_temp_f")
                if _last_ind is not None:
                    signal_f = abs(_last_ind - obs["start_indoor_f"])
            if minutes is None and elapsed_minutes is not None:
                minutes = float(elapsed_minutes)
            event["signal_f"] = round(signal_f, 3) if signal_f is not None else None
            event["minutes"] = round(minutes, 1) if minutes is not None else None
            event["k_passive_source"] = k_passive_source
        self.add_rejection(obs_type, event)
        # Issue #491: async_add_executor_job() already returns a scheduled awaitable —
        # wrapping it in async_create_task() (which requires a coroutine, not a Future)
        # raised "TypeError: a coroutine was expected, got <Future ...>" on every restart
        # that hit this abandonment path, crashing the whole coordinator update.
        self.host.executor_job(self.host.learning.save_state)

    def add_rejection(self, obs_type: str, event: dict) -> None:
        """Record a structured rejection event, cap the bucket and sync it to LearningState (Issue #1035).

        Recording only: the caller persists (``abandon`` is sync and fires the save
        without awaiting; ``start_hvac`` is async and awaits it).
        """
        bucket = self._rejection_log.setdefault(obs_type, [])
        bucket.append(event)
        if len(bucket) > REJECTION_LOG_CAP:
            bucket.pop(0)
        # Sync to LearningState so rejection_log is persisted by save_state()
        self.host.learning._state.rejection_log = self._rejection_log

    def _fan_mode_disabled(self) -> bool:
        """True when the install has no fan configured (the ventilation-fan learning rows are hidden then)."""
        cfg = getattr(self.host, "config", None)
        return isinstance(cfg, dict) and cfg.get(CONF_FAN_MODE, DEFAULT_FAN_MODE) == FAN_MODE_DISABLED

    @staticmethod
    def _is_stretch_end(obs_type: str, event: Any) -> bool:
        """True for a stored event that is a normal end of a passive/ventilation stretch (Issue #1775).

        ``stretch_ended`` is only written after the chart-log fit ran. Versions before 0.9.106 wrote every end of
        these types as ``abandoned`` with no ``reason`` key, so an ``abandoned`` event WITHOUT that key on a stretch
        type reads as an end too (shown as "ended", not claimed as fitted). A new ``abandoned`` event (it has a
        ``reason``) is a stretch cut short before any fit ran, e.g. HVAC started with too few samples: a real skip."""
        if not isinstance(event, dict):
            return False
        code = event.get("reason_code", REJECT_ABANDONED)
        return code == REJECT_STRETCH_ENDED or (
            obs_type in _STRETCH_OBS_TYPES and code == REJECT_ABANDONED and "reason" not in event
        )

    # ---- what others show ----

    def learning_health(self, *, for_display: bool = False) -> dict:
        """Aggregate _rejection_log into a per-obs-type health dict for get_thermal_model().

        Returns a dict keyed by obs_type, each value containing:
          - attempts: committed + total rejections
          - committed: number of successfully committed observations
          - rejections: per-reason-code counts
          - last_rejection: the most recent rejection event dict, or None

        ``for_display=True`` (the dashboard payload and the AI context, Issue #1775) adds ``ended`` per type (normal
        stretch ends, see ``_is_stretch_end``), ``skips`` (per-code counts without the ends), ``skipped`` (their
        sum) and ``last_skip`` (the newest event that is not an end, else None), leaves the ends out of ``attempts`` and
        drops the ventilation-fan row when no fan is configured. The default keeps the shape the
        ``thermal_learning_health`` sensor attribute has always had (automations may read it).
        """
        all_obs_types = [
            OBS_TYPE_PASSIVE_DECAY,
            OBS_TYPE_VENT_WINDOW_DECAY,
            OBS_TYPE_VENT_FAN_DECAY,
            OBS_TYPE_SOLAR_GAIN,
            OBS_TYPE_HVAC_HEAT,
            OBS_TYPE_HVAC_COOL,
        ]
        if vent_input.ventilation_configured(getattr(self.host, "config", None)):
            # Issue #1914: only in a zone with a ventilator, so every other zone's shape is unchanged
            all_obs_types[3:3] = [t for t, _k, _m, _f in vent_input.MECH_VENT_TYPES]
        all_reason_codes = [
            REJECT_TOO_FEW_SAMPLES,
            REJECT_TOO_FEW_BLOCKS,
            REJECT_SMALL_DELTA,
            REJECT_OLS_BAD_FIT,
            REJECT_OLS_WRONG_SIGN,
            REJECT_OLS_BOUNDS,
            REJECT_ABANDONED,
            REJECT_INDOOR_UNAVAILABLE,
            REJECT_WINDOW_TOO_SHORT,
            REJECT_NO_INTERIOR_PEAK,
            REJECT_NO_K_PASSIVE,
            REJECT_CYCLE_TOO_SHORT,
            REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION,
            REJECT_CYCLE_EXCLUDED_WINDOW_FAN,
            REJECT_CYCLE_SETPOINT_CHANGE,
            REJECT_CYCLE_GAP_RESTART,
            REJECT_CYCLE_THERMOSTAT_UNAVAILABLE,
            REJECT_NEW_SESSION,
            REJECT_FAN_ACTIVATED,
            REJECT_HVAC_MODE_SWITCH,
            REJECT_HVAC_UNREPORTED,
            REJECT_CYCLE_NO_OFF_EDGE,
            REJECT_CYCLE_SENSOR_SWAP,
        ]
        if for_display:
            all_reason_codes.append(REJECT_STRETCH_ENDED)  # the sensor attribute keeps its old set of codes
        _hvac_mode_to_obs_type: dict[Any, str] = {  # Any keys: looked up with whatever a stored observation holds
            "passive": OBS_TYPE_PASSIVE_DECAY,
            "vent_window": OBS_TYPE_VENT_WINDOW_DECAY,
            "vent_fan": OBS_TYPE_VENT_FAN_DECAY,
            "vent_mech": OBS_TYPE_VENT_MECH_DECAY,  # Issue #1914
            "vent_bypass": OBS_TYPE_VENT_BYPASS_DECAY,
            "solar": OBS_TYPE_SOLAR_GAIN,
            "heat": OBS_TYPE_HVAC_HEAT,
            "cool": OBS_TYPE_HVAC_COOL,
        }
        health: dict[str, Any] = {}
        thermal_observations = getattr(self.host.learning._state, "thermal_observations", [])
        rejection_log = self._rejection_log
        _fan_off = for_display and self._fan_mode_disabled()
        for obs_type in all_obs_types:
            if obs_type == OBS_TYPE_VENT_FAN_DECAY and _fan_off:
                continue  # Issue #1775: no fan configured, so there is nothing to learn about it
            events = rejection_log.get(obs_type, [])
            rejection_counts: dict[str, int] = {rc: 0 for rc in all_reason_codes}
            for ev in events:
                rc = ev.get("reason_code", REJECT_ABANDONED)
                if rc in rejection_counts:
                    rejection_counts[rc] += 1
            last = events[-1] if events else None
            committed = (
                sum(
                    1
                    for o in thermal_observations
                    if isinstance(o, dict) and _hvac_mode_to_obs_type.get(o.get("hvac_mode")) == obs_type
                )
                if isinstance(thermal_observations, list)
                else 0
            )
            health[obs_type] = {
                "attempts": committed + sum(rejection_counts.values()),
                "committed": committed,
                "rejections": rejection_counts,
                "last_rejection": last,
            }
            if for_display:
                # Issue #1775: the one place that decides which stored events are normal stretch ends. The dashboard and
                # the AI context read ``skipped`` / ``skips`` / ``last_skip`` and never re-apply the rule.
                skips: dict[str, int] = {}
                last_skip = None
                ended = 0
                for ev in events:
                    if self._is_stretch_end(obs_type, ev):
                        ended += 1
                        continue
                    code = ev.get("reason_code", REJECT_ABANDONED)
                    if code in rejection_counts:
                        skips[code] = skips.get(code, 0) + 1
                    last_skip = ev
                health[obs_type]["ended"] = ended
                health[obs_type]["attempts"] -= ended
                health[obs_type]["skips"] = skips
                health[obs_type]["skipped"] = sum(skips.values())
                health[obs_type]["last_skip"] = last_skip

        # Issue #1512: the pooled cycle model's current fit per mode (the codes above count what it excluded)
        _cache = getattr(self.host.learning._state, "thermal_model_cache", None)
        for _m in ("heat", "cool"):
            _fit = _cache.get(f"cycle_fit_{_m}") if isinstance(_cache, dict) else None
            health[f"cycle_fit_{_m}"] = dict(_fit) if isinstance(_fit, dict) else None

        # Per-source observation counts (dual-estimator instrumentation)
        if isinstance(thermal_observations, list):
            health["source_endpoint_count"] = sum(
                1 for o in thermal_observations if isinstance(o, dict) and o.get("source") == "endpoint"
            )
            health["source_block_ols_count"] = sum(
                1 for o in thermal_observations if isinstance(o, dict) and o.get("source") == "block_ols"
            )
        else:
            health["source_endpoint_count"] = 0
            health["source_block_ols_count"] = 0

        return health

    def pipeline_summary(self) -> dict:
        """Build a snapshot of the current thermal observation pipeline state."""
        now = dt_util.now()
        pending = []
        for obs_type, obs in self._pending.items():
            start_str = obs.get("start_time")
            elapsed = None
            if start_str:
                try:
                    start_ts = dt_util.parse_datetime(start_str)
                    if start_ts:
                        elapsed = round((now - start_ts).total_seconds() / 60.0, 1)
                except Exception:
                    pass
            samples = obs.get("samples", obs.get("active_samples", []))
            temps = [s["indoor_temp_f"] for s in samples if "indoor_temp_f" in s]
            last_s = obs.get("last_sample_time")
            last_age = None
            if last_s:
                try:
                    last_ts = dt_util.parse_datetime(last_s)
                    if last_ts:
                        last_age = round((now - last_ts).total_seconds() / 60.0, 1)
                except Exception:
                    pass
            outdoor = samples[-1].get("outdoor_temp_f") if samples else self.host.outdoor_temp
            pending.append(
                {
                    "obs_type": obs_type,
                    "status": obs.get("status", "unknown"),
                    "elapsed_minutes": elapsed,
                    "sample_count": len(samples),
                    "last_sample_age_minutes": last_age,
                    "indoor_range_f": [round(min(temps), 1), round(max(temps), 1)] if temps else None,
                    "indoor_delta_f": round(max(temps) - min(temps), 2) if temps else None,
                    "outdoor_f": round(outdoor, 1) if outdoor is not None else None,
                }
            )
        return {
            "pending": pending,
            "rejection_log_counts": {
                ot: len(evts)
                for ot, evts in self._rejection_log.items()
                if not (ot == OBS_TYPE_VENT_FAN_DECAY and self._fan_mode_disabled())  # Issue #1775
            },
            # Issue #1775: how many of those entries are normal stretch ends (not rejections)
            "rejection_log_ended": {
                ot: sum(1 for e in evts if self._is_stretch_end(ot, e))
                for ot, evts in self._rejection_log.items()
                if ot in _STRETCH_OBS_TYPES and not (ot == OBS_TYPE_VENT_FAN_DECAY and self._fan_mode_disabled())
            },
            # each type's list keeps the newest REJECTION_LOG_CAP rejections: a count at the cap means "at least"
            "rejection_log_cap": REJECTION_LOG_CAP,
        }
