"""The Debug tab and the diagnostics download: how the zone stands, value by value.

For whoever is looking into a problem, not for daily use; Status says the same things in words. Read only, and nothing
reads it for a decision or for another surface.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from homeassistant.util import dt as dt_util

from . import heater_power_live, prediction_engines
from .const import (
    ATTR_NEXT_AUTOMATION_ACTION,
    ATTR_NEXT_AUTOMATION_TIME,
    CONF_FAN_MODE,
    CONF_MANUAL_GRACE_PERIOD,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    DAY_TYPE_WARM,
    DEFAULT_MANUAL_GRACE_SECONDS,
    ECONOMIZER_TEMP_DELTA,
    ENGINE_V3,
    FAN_MODE_DISABLED,
    TREND_THRESHOLD_MODERATE,
    TREND_THRESHOLD_SIGNIFICANT,
    WINDOW_OPPORTUNITY_MAX_LOW_F,
    WINDOWS_RECOMMENDED_HYSTERESIS_F,
)
from .status_live import armed_family_label
from .status_text import wire_of
from .temperature import display_delta, display_temp
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .readings_live import ReadingsLive
    from .status_live import StatusLive
    from .target_band_live import TargetBandLive
    from .timeline_live import TimelineLive
    from .v4_live import V4Live
    from .watch_live import WatchLive

_LOGGER = logging.getLogger(__name__)


class DebugHost(ZoneHost):
    """What only this part asks of its zone. All of it is read."""

    # ---- the parts it quotes ----

    @property
    def readings(self) -> ReadingsLive:
        return self._c.readings

    @property
    def status(self) -> StatusLive:
        return self._c.status

    @property
    def target_band(self) -> TargetBandLive:
        return self._c.target_band

    @property
    def timeline(self) -> TimelineLive:
        return self._c.timeline

    @property
    def v4(self) -> V4Live:
        return self._c.v4

    @property
    def watch(self) -> WatchLive:
        return self._c.watch

    def learning_status(self) -> dict[str, Any]:
        """The Thermal learning switch and why learning is excluded now."""
        return self._c.learning_pause.status()

    # ---- the zone ----

    @property
    def automation_enabled(self) -> bool:
        """Automation is switched on (off: Climate Advisor only watches)."""
        return self._c._automation_enabled

    @property
    def settling_now(self) -> bool:
        """The zone settles after a restart."""
        return self._c._startup_coalesce_active

    @property
    def settling_until(self) -> str | None:
        """When the zone has settled after a restart (ISO), at the latest."""
        return self._c._startup_coalesce_expiry

    @property
    def door_window_sensors(self) -> list[str]:
        """The monitored door and window sensors, groups resolved."""
        return self._c.openings.sensors

    @property
    def door_window_delays(self) -> Mapping[str, Any]:
        """The sensors that opened and wait for their delay."""
        return self._c.openings.open_timers

    def sensor_open(self, entity: str) -> bool:
        return self._c.openings.is_open(entity)

    @property
    def entity_values(self) -> dict[str, Any]:
        """The values the zone's entities show; empty before the first planning cycle."""
        return self._c.data

    # ---- what the decisions read ----

    @property
    def control_mode(self) -> str | None:
        """What runs the decisions: an engine's id, or "defaults" while the primary has no usable fit."""
        return self._c.predictions.control_mode

    @property
    def own_control_path(self) -> bool:
        """The decisions read a curve of the primary engine's own."""
        return self._c.predictions.control_path is not None

    def rates_in_use(self) -> dict[str, Any] | None:
        """The learned rates as the decisions read them."""
        return self._c.predictions.control_thermal_model(dict(self._c.predictions.thermal_model or {}))

    def primary_ready(self) -> bool:
        """The primary engine has a usable fit."""
        return prediction_engines.control_ready(self._c, self._c.config)

    def primary_scalars(self) -> dict[str, Any] | None:
        """The rates that the primary engine lays over the learned observations."""
        scalars: dict[str, Any] | None = prediction_engines.control_model(self._c, self._c.config, {})
        return scalars

    def heater_learning(self) -> dict[str, Any] | None:
        """What was learned from the heater's power sensor (Issue #2149); None without one."""
        return heater_power_live.view(self._c)

    # ---- what it costs ----

    @property
    def self_measurement(self) -> Any:
        """The install-wide measurement of Climate Advisor's own work; None without one."""
        return getattr(self._c, "_perf", None)


class DebugLive(ZonePart):
    """The debug view of one zone."""

    host: DebugHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = DebugHost(coordinator)

    def _heater_learning(self) -> dict[str, Any] | None:
        try:
            return self.host.heater_learning()
        except Exception:  # noqa: BLE001 - the Debug page opens whatever one group does
            _LOGGER.warning("Debug: what was learned from the heater's power is unavailable", exc_info=True)
            return None

    def state(self) -> dict[str, Any]:
        """Return serializable debug state for the dashboard."""
        ae = self.host.engine
        c = self.host.classification
        unit = self.host.config.get("temp_unit", "fahrenheit")

        # Door/window sensor states
        sensor_states = {}
        for sensor_id in self.host.door_window_sensors:
            _st = self.host.hass.states.get(sensor_id)
            _fname = _st.attributes.get("friendly_name") if _st is not None else None
            sensor_states[sensor_id] = {
                "open": self.host.sensor_open(sensor_id),
                # the name the user gave it in HA; the entity id worded only when HA has none
                "friendly_name": _fname or sensor_id.split(".")[-1].replace("_", " ").title(),
            }

        _nat_vent_band = self.host.target_band.nat_vent_cycling_band()
        _fan_remote_fields = self.host.fan_remote.status_fields()

        return {
            "automation_enabled": self.host.automation_enabled,
            "thermal_learning": self.host.learning_status(),  # Issue #1545 (diagnostics download, Debug tab)
            "heat_source_learning": self.host.source_learning.status(),  # Issue #1546 (part 2); None: one thermostat
            "source_outage": self.host.sources.outage_debug(),  # Issue #1983; None: one thermostat
            "heater_learning": self._heater_learning(),  # Issue #2149; None: no power sensor as Heating Output
            "promise_summary": self.host.watch.summary(),
            "occupancy_mode": self.host.occupancy_mode,
            "paused_by_door": ae.is_paused_by_door,
            "pause_suppressed_classification": (
                bool(ae.is_paused_by_door) and ae._last_classification_applied is not None
            ),
            "pre_pause_mode": ae._pre_pause_mode,
            "grace_active": ae._grace_active,
            "last_resume_source": ae._last_resume_source,
            "grace_end_time": getattr(ae, "_grace_end_time", None),
            "door_window_sensors": sensor_states,
            "pending_debounce_timers": list(self.host.door_window_delays.keys()),
            "classification": {
                "day_type": c.day_type if c else None,
                "trend_direction": c.trend_direction if c else None,
                "trend_magnitude": display_delta(c.trend_magnitude, unit) if c else None,
                "hvac_mode": c.hvac_mode if c else None,
                "windows_recommended": c.windows_recommended if c else None,
                "window_open_time": (c.window_open_time.isoformat() if c and c.window_open_time else None),
                "window_close_time": (c.window_close_time.isoformat() if c and c.window_close_time else None),
                "window_opportunity_morning": c.window_opportunity_morning if c else None,
                "window_opportunity_evening": c.window_opportunity_evening if c else None,
                "window_opportunity_morning_start": (
                    c.window_opportunity_morning_start.isoformat() if c and c.window_opportunity_morning_start else None
                ),
                "window_opportunity_morning_end": (
                    c.window_opportunity_morning_end.isoformat() if c and c.window_opportunity_morning_end else None
                ),
                "window_opportunity_evening_start": (
                    c.window_opportunity_evening_start.isoformat() if c and c.window_opportunity_evening_start else None
                ),
                "window_opportunity_evening_end": (
                    c.window_opportunity_evening_end.isoformat() if c and c.window_opportunity_evening_end else None
                ),
                "pre_condition": c.pre_condition if c else None,
                "pre_condition_target": display_delta(c.pre_condition_target, unit)
                if c
                else None,  # a delta, not a temperature
                "setback_modifier": display_delta(c.setback_modifier or 0, unit) if c else None,
                "today_low": (display_temp(c.today_low, unit) if c else None),
                "tomorrow_low": (display_temp(c.tomorrow_low, unit) if c else None),
                # Debug tab: the inputs and thresholds the window rows are judged on, in the user's unit
                "today_high": (display_temp(c.today_high, unit) if c else None),
                "low_is_estimated": c.low_is_estimated if c else None,
                "forecast_windows_recommended": c.forecast_windows_recommended if c else None,
                "window_rule": self._window_rule(c, unit) if c else None,
                "trend_thresholds": {
                    "moderate": display_delta(TREND_THRESHOLD_MODERATE, unit),
                    "significant": display_delta(TREND_THRESHOLD_SIGNIFICANT, unit),
                },
            },
            "last_action_time": ae._last_action_time,
            "last_action_reason": self.host.status.last_action_reason_text(ae),
            "last_action_reason_msg": self.host.status.last_action_reason_wire(ae),
            "manual_override_active": ae._manual_override_active,
            "manual_override_mode": ae._manual_override_mode,
            "manual_override_time": ae._manual_override_time,
            "manual_grace_duration": ae.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS),
            "next_automation_action": self.host.entity_values.get(ATTR_NEXT_AUTOMATION_ACTION, "")
            if self.host.entity_values
            else "",
            "next_automation_action_msg": wire_of(self.host.entity_values.get(ATTR_NEXT_AUTOMATION_ACTION))
            if self.host.entity_values
            else None,
            "next_automation_time": self.host.entity_values.get(ATTR_NEXT_AUTOMATION_TIME, "")
            if self.host.entity_values
            else "",
            "next_automation_time_msg": wire_of(self.host.entity_values.get(ATTR_NEXT_AUTOMATION_TIME))
            if self.host.entity_values
            else None,
            # Fan state (Issue #37)
            "fan_active": ae.fan_owner.active,
            "fan_on_since": ae.fan_owner.on_since,
            "fan_runtime_minutes": ae.fan_owner.get_fan_runtime_minutes(),
            # Issue #912: thermostat fan_only runtime — physically distinct from the
            # WHF automation runtime above and from true heat/cool hvac_runtime_minutes.
            "thermostat_fan_only_runtime_minutes": self.host.day_record.thermostat_fan_only_runtime_today(),
            "fan_override_active": ae.fan_owner.override_active,
            "fan_override_time": ae.fan_owner.override_time,
            "fan_remote_timer_hours": _fan_remote_fields["fan_remote_timer_hours"],
            "fan_remote_timer_ends": _fan_remote_fields["fan_remote_timer_ends"],
            "fan_remote_speed": _fan_remote_fields["fan_remote_speed"],
            "fan_mode_config": ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            # Issue #1066: which comfort edge the thermostat is armed to guard ("heating"/"cooling"),
            # and the last genuine selector switch {ts, from, to, reason} (None until one happens).
            # Derived from the thermostat's real mode: ``comfort_mode_family`` is overwritten by
            # nat-vent/WHF/economizer callers and can say "cooling" while the thermostat heats.
            "comfort_family_armed": armed_family_label(ae),
            "comfort_family_hold": self.host.status.comfort_hold_text(ae, dt_util.now(), unit),
            "comfort_family_hold_msg": self.host.status.comfort_hold_wire(ae, dt_util.now(), unit),
            "comfort_family_last_switch": (
                dict(last_comfort_switch) if (last_comfort_switch := ae.heat_or_cool.last_comfort_switch) else None
            ),
            "economizer_active": ae.window_cooling.session_active,
            "economizer_phase": ae.window_cooling.phase,
            "resumed_from_pause": ae._resumed_from_pause,
            "occupancy_away_timer_pending": self.host.away_delay_running,
            "unit": unit,
            # Issue #1015: weather-provider unit check (None until the provider reports a unit)
            "unit_mismatch": (self.host.weather.unit_info or {}).get("unit_mismatch"),
            "provider_unit": (self.host.weather.unit_info or {}).get("provider_unit"),
            "configured_unit": (self.host.weather.unit_info or {}).get("configured_unit"),
            # Issues #1020/#1021: HA system unit and temperature-sensor unit checks
            "ha_system_unit": self.host.readings.unit_check_info.get("ha_system_unit"),
            "ha_unit_mismatch": self.host.readings.unit_check_info.get("ha_unit_mismatch"),
            "sensor_unit_mismatches": dict(self.host.readings.unit_check_info.get("sensor_unit_mismatches", {})),
            "thermal_pipeline": self.host.observations.pipeline_summary(),
            # Issue #1230 R1: prediction engine v4 (shadow) - model confidence, fit time, span, training MAE.
            "v4_model": self.host.v4.model_summary(),
            # Issue #1230 R6b: what runs the decisions this cycle (output only). "mode" is the engine id, or "defaults"
            # while the primary has no usable fit; "path_points" is the length of the curve the decisions read.
            "control_feed": {
                "mode": self.host.control_mode,
                "path_points": len(self.host.predicted_indoor() or []),
                "own_path": self.host.own_control_path,
            },
            # Issue #1230 R3a: the operation timeline (shadow, debug only: nothing reads it for a decision or display).
            "operation_timeline": self.host.timeline.debug(),
            # Issue #1730 phase 4: what Climate Advisor costs Home Assistant (debug only; measurement, no behaviour).
            "performance": self.performance(),
            "startup_coalesce_active": self.host.settling_now,
            "startup_coalesce_seconds_remaining": (
                max(
                    0.0,
                    (cast(datetime, dt_util.parse_datetime(self.host.settling_until)) - dt_util.now()).total_seconds(),
                )
                if self.host.settling_until and self.host.settling_now
                else None
            ),
            # Issue #396: surface decision-lock holder so a stuck coalesce/decision pass is
            # diagnosable from the dashboard, not just backend logs — "waiting on X since Y"
            # instead of a generic "waiting for coalescing" with no further detail.
            "decision_lock_holder": ae._decision_lock_holder,
            "decision_lock_held_seconds": (
                (dt_util.now() - ae._decision_lock_held_since).total_seconds()
                if ae._decision_lock_held_since is not None
                else None
            ),
            # Bug 2 (Issue #321): stuck-grace detection for debug pane
            "grace_stuck": (
                ae._manual_override_active
                and not ae._grace_active
                and ae._grace_end_time is not None
                and dt_util.parse_datetime(ae._grace_end_time) is not None
                and dt_util.now() > cast(datetime, dt_util.parse_datetime(ae._grace_end_time))
            ),
            # Bug 3 (Issue #321): nat-vent cycling visibility in debug pane
            "nat_vent_active": ae.natural_vent.active,
            # Issue #540: soft-start qualifier — only meaningful when nat_vent_active is True.
            "nat_vent_soft_start": ae.natural_vent.soft_start,
            # Issue #338 / #1142 D7: AC assist is gone -- blower ventilation holds the thermostat Off (no heat/AC with
            # a window open). The key stays (the debug tab reads it) and is always False.
            "nat_vent_ac_assist": False,
            "nat_vent_target": _nat_vent_band["nat_vent_target"],
            "nat_vent_on_threshold": _nat_vent_band["nat_vent_on_threshold"],
            "nat_vent_off_threshold": _nat_vent_band["nat_vent_off_threshold"],
            "nat_vent_cycling_paused": ae.natural_vent.active and not ae.fan_owner.active,
        }

    @staticmethod
    def _window_rule(c: Any, unit: str) -> dict[str, Any]:
        """The thresholds today's window rows were judged on (Debug tab), in the user's unit.

        Warm and mild days: windows help when the high reaches comfort heat and the low reaches comfort cool minus
        ``ECONOMIZER_TEMP_DELTA`` (``outdoor_air_helps``; ``WINDOWS_RECOMMENDED_HYSTERESIS_F`` of slack while already
        recommended). Hot days: the morning/evening opportunity needs a low at or below
        ``WINDOW_OPPORTUNITY_MAX_LOW_F``. Cool and cold days judge no window rule."""
        slack = WINDOWS_RECOMMENDED_HYSTERESIS_F if getattr(c, "windows_hysteresis_seed", False) else 0.0
        day = getattr(c, "day_type", None)
        kind = "range" if day in (DAY_TYPE_WARM, DAY_TYPE_MILD) else ("opportunity" if day == DAY_TYPE_HOT else None)
        return {
            "kind": kind,
            "high_at_least": display_temp(c.comfort_heat - slack, unit),
            "low_at_most": display_temp(c.comfort_cool - ECONOMIZER_TEMP_DELTA + slack, unit),
            "opportunity_low_at_most": display_temp(WINDOW_OPPORTUNITY_MAX_LOW_F, unit),
            "hysteresis": bool(slack),
        }

    def decision_rates(self) -> list[dict[str, Any]]:
        """Debug tab: each rate the decisions read now, in the user's unit, and where it comes from.

        ``source`` is the primary engine's id for the scalars it lays over the v3 model (``control_model`` with an
        empty base returns exactly those), ``"v3"`` for a value the learning observations hold, ``"default"`` for a
        rate blanked while the primary is still learning, ``"none"`` when nothing is learned yet. Never raises."""
        try:
            unit = self.host.config.get("temp_unit", "fahrenheit")
            model = dict(self.host.rates_in_use() or {})
            engine = prediction_engines.primary_id(self.host.config)
            ready = self.host.primary_ready()
            v3 = engine == ENGINE_V3
            own = set() if v3 or not ready else set(self.host.primary_scalars() or {})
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
            _LOGGER.debug("decision_rates failed", exc_info=True)
            return []

    def performance(self) -> dict[str, Any]:
        """Issue #1730: the self-measurement for the Debug card. English labels; ``{}`` when unavailable."""
        try:
            perf = self.host.self_measurement
            out: dict[str, Any] = dict(perf.snapshot()) if perf is not None else {}
            out["timeline_build"] = self.host.timeline.cpu.as_dict()
            return out
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("performance failed", exc_info=True)
            return {}
