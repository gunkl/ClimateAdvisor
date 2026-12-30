"""The Status chart in the running zone: its history rows, and everything the dashboard draws from them.

Occupant view: the chart shows how warm the rooms were, what the equipment did and what is expected next. Its past is
one row every 30 minutes, plus a row at the moment something changes (heating starts, somebody leaves, the day becomes
another type). Learning and the forecasts read the same rows.

The pure halves: ``chart_log`` (the file), ``chart_data`` (what is worked out from rows and forecast hours),
``chart_setback`` (the Away and Vacation hours of the band). Display and records only: nothing here decides or writes
to the thermostat. The band schedule itself, the forecasts and the plan belong to their owners.

Rows are written on the event loop. ``get_chart_data`` runs in an executor thread: it reads, and never plans.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from homeassistant.util import dt as dt_util

from . import heater_power, heating_output, linked_zones, prediction_engines
from . import ventilation as vent_input  # Issue #1914
from .automation import ComfortBand, _fan_device_label, tou_bank_band
from .chart_data import (
    actual_lines,
    band_with_commanded_window,
    build_outdoor_humidity_feelslike_forecast,
    compute_defense_lines,
    compute_effective_target_forward,
    compute_predicted_activity,
    derive_predicted_setpoint,
    extract_historical_commanded_setpoint,
    extract_historical_effective_target,
    extract_historical_setpoint,
    extract_historical_target_band,
    sensor_lines,
    state_log_row,
    thermal_model_view,
    walk_forward_regime,
)
from .chart_log import ChartStateLog
from .chart_setback import SetbackHours, setback_band
from .classifier import DayClassification
from .const import (
    CHART_LOG_MAX_DAYS,
    CONF_FAN_ENTITY,
    CONF_NAT_VENT_HYSTERESIS_F,
    DEFAULT_COMFORT_COOL,
    NAT_VENT_HYSTERESIS_F,
    OCCUPANCY_AWAY,
    OCCUPANCY_HOME,
    OCCUPANCY_TOGGLE_KEYS,
    OCCUPANCY_VACATION,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    TEMP_SOURCE_WEATHER_SERVICE,
    is_unavailable_state,
)
from .feels_like import feels_like_f, wind_speed_to_mph
from .humidity_sources import (
    ROLE_INDOOR_DAY,
    ROLE_INDOOR_SLEEP,
    ROLE_OUTDOOR,
    indoor_role_for,
    resolve_humidity,
)
from .indoor_temp import IndoorTempReading, read_indoor_sensors_f
from .learning_exclusion import row_field
from .prediction_accuracy import RANGES as CHART_RANGE_DAYS
from .prediction_accuracy import ca_swap_epochs
from .remote_offset import RemoteOffsetState
from .room_tracker import read_room_temps_f
from .rooms import stored_rooms
from .safety_hold import SafetyHold
from .schedule_times import sleep_window_times
from .setpoint_combinations import safety_limits
from .temperature import display_temp
from .time_utils import aware_tz
from .timeline_surfaces import planned_windows_open, strip_spans
from .v4_live import ForecastHost
from .ventilation import VentilationForecast
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .time_of_use_live import TimeOfUseLive
    from .v4_live import V4Live

_LOGGER = logging.getLogger(__name__)

_HEATER_LEVEL_MAX_AGE_S = 60.0  # between two chart rows only the time a level has held can change


def _overcool_target(engine: Any) -> float | None:
    """The comfort target while humid overcool lowers the setpoint (Issue #1694), else None: the same split as the
    remote-sensor offset, so the chart's Target line stays at the room's target and the commanded value is drawn as
    its own series (never a band change). Tolerant of stub engines."""
    getter = getattr(engine, "overcool_view", None)
    if not callable(getter):
        return None
    try:
        view = getter()
    except Exception:  # noqa: BLE001 - a chart row must never fail on the overcool description
        return None
    if not isinstance(view, dict) or not view.get("active"):
        return None
    target = view.get("comfort_target_f")
    return float(target) if isinstance(target, int | float) and not isinstance(target, bool) else None


class ChartHost(ForecastHost):
    """What only the chart asks of its zone. It draws what the others decided, so it reads from many of them."""

    # ---- the zone ----

    def thermostat_temp_sensors(self) -> tuple[str, ...]:
        """The same sensors, looked up again now and then. Event loop only."""
        return self._c._companion_temp_sensors()

    def monitored_sensors(self) -> list[str]:
        """The door and window sensors in the settings."""
        return self._c._resolve_monitored_sensors()

    def main_zone_now(self) -> tuple[float | None, str, float | None] | None:
        """The main zone's reading, what its thermostat does and its heating output; None for an unlinked zone."""
        main = self._c._linked_main()
        if main is None:
            return None
        return (
            main._get_indoor_temp_with_provenance().primary_value,
            main.chart.hvac_action(),
            main.chart.heating_output_column().get("heat_out"),
        )

    def shown_learning_health(self) -> dict[str, Any]:
        """How learning goes, as the dashboard shows it."""
        return self._c.observations.learning_health(for_display=True)

    # ---- the humidity sensors ----

    def humidity_role_inputs(
        self, role: str, source_entity: str | None = None
    ) -> tuple[str | None, tuple[str | None, ...], str | None]:
        """Where a room's or the outdoor humidity comes from: ``(chosen, sources, fallback)``."""
        return self._c._humidity_role_inputs(role, source_entity)

    def device_sensors(self, entity_id: str, device_class: str, exclude_non_room: bool) -> tuple[str, ...]:
        """The sensors on an entity's device. Event loop only (it may read the entity registry)."""
        return self._c._companion_sensors(entity_id, device_class, exclude_non_room)

    def known_device_sensors(self, entity_id: str, device_class: str, exclude_non_room: bool) -> tuple[str, ...]:
        """The same from what was looked up before, on any thread; empty when it was not."""
        return self._c._cached_companions(entity_id, device_class, exclude_non_room)

    def device_sensors_looked_up(self, entity_id: str, device_class: str, exclude_non_room: bool) -> bool:
        cache = getattr(self._c, "_companion_sensors_cache", None)
        return isinstance(cache, dict) and (entity_id, device_class, exclude_non_room) in cache

    def note_humidity_source(self, role: str, source: str | None, value: float | None, chosen: str | None) -> None:
        """Tell once when a humidity line reads another sensor."""
        self._c.sensor_health.note_humidity_source(role, source, value, chosen)

    # ---- the fan ----

    def nat_vent_target_now(self) -> float | None:
        """The temperature the ventilation session cools to, None without one."""
        return self._c._nat_vent_target_now()

    # ---- the band ----

    @property
    def tou(self) -> TimeOfUseLive:
        return self._c.tou

    def resolve_target_band(self) -> None:
        """Work out this cycle's band schedule again."""
        self._c._resolve_target_band_schedule()

    def build_target_band(
        self,
        now: datetime,
        thermal_model: dict[str, Any] | None,
        hourly_forecast_override: list[dict[str, Any]] | None = None,
        *,
        with_tou_window: bool = True,
        with_tou_peaks: bool = True,
        occupancy_mode: str | None = None,
    ) -> list[dict[str, Any]]:
        """The band schedule over a forecast's hours, as every decision reads it."""
        return self._c._build_target_band_for(
            now,
            thermal_model,
            hourly_forecast_override,
            with_tou_window=with_tou_window,
            with_tou_peaks=with_tou_peaks,
            occupancy_mode=occupancy_mode,
        )

    def planned_safety_hold(self, occupancy_mode: str, at: datetime | None = None) -> SafetyHold | None:
        """The hold at the safe temperatures that is planned for an instant."""
        return self._c._engine_planned_safety_hold(occupancy_mode, at)

    def band_advisory(self) -> dict[str, str] | None:
        """The edge of the band that the zone's equipment cannot keep now, and why."""
        return self._c._band_advisory()

    # ---- what is expected ----

    @property
    def v4(self) -> V4Live:
        return self._c.v4

    def control_model(self, model: dict[str, Any] | None) -> dict[str, Any] | None:
        """``model`` with the rates that the decisions use."""
        return self._c.control_thermal_model(model)

    @property
    def control_path(self) -> list[dict[str, Any]] | None:
        """The primary engine's indoor forecast that the decisions read, None while the first model (v3) decides."""
        return getattr(self._c, "_control_path", None)

    def predicted_indoor_for(self, now: datetime) -> tuple[float | None, str]:
        """What was predicted for this half hour, and where the value comes from."""
        return self._c._select_pred_indoor(now)

    def extended_forecast(self, now: datetime, unit: str) -> list[dict[str, Any]]:
        """The hourly forecast, continued with hours made from the daily highs and lows. For display only."""
        from .coordinator import _build_extended_hourly_forecast

        return _build_extended_hourly_forecast(self.weather.hourly, self.weather.daily, now, unit)

    def outdoor_ahead(self, forecast: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The outdoor line ahead; today's high and low stand in for an empty forecast."""
        from .coordinator import _build_future_forecast_outdoor

        return _build_future_forecast_outdoor(forecast, classification=self._c._current_classification)

    def day_modes_in(self, forecast: list[dict[str, Any]], now: datetime) -> dict[date, str]:
        """Heat, cool or off for each day of ``forecast``."""
        from .coordinator import _compute_day_hvac_modes

        return _compute_day_hvac_modes(forecast, now, self._c._current_classification)

    def predict_indoor(self, forecast: list[dict[str, Any]], now: datetime, **inputs: Any) -> list[dict[str, Any]]:
        """The first model's (v3) indoor line over ``forecast``."""
        from .coordinator import _build_predicted_indoor_future

        return _build_predicted_indoor_future(forecast, self._c.config, now, **inputs)

    def ventilation_forecast(self, now: datetime) -> VentilationForecast | None:
        """When the ventilator is expected to run."""
        return self._c._ventilation_forecast(now)


class ChartLive(ZonePart):
    """One zone's chart: the rows of its past and the answer the dashboard draws."""

    host: ChartHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = ChartHost(coordinator)
        self._heater_level: tuple[Any, float, float, float | None] | None = None  # (last row, ref_w, at, watts)
        self.log: ChartStateLog | None = None  # None until ``open_file``: a zone built without its files has no past

    # ---- the file ----

    def open_file(self, config_dir: Path, entry_id: str) -> None:
        """This zone's history file. Nothing is read yet (``async_load``)."""
        self.log = ChartStateLog(config_dir, max_days=CHART_LOG_MAX_DAYS, entry_id=entry_id)

    async def async_load(self) -> None:
        """Read the file, while the zone's state is restored (Issue #543: blocking file I/O, off the event loop)."""
        await self.host.executor_job(self.history.load)

    @property
    def history(self) -> ChartStateLog:
        """The rows, for the callers that only run in a zone with files."""
        assert self.log is not None  # narrowing
        return self.log

    async def persist(self) -> None:
        """Save the chart log: event rows are appended between the 30-minute saves (Issue #1438)."""
        if self.log is None:
            return
        try:
            await self.host.executor_job(self.history.save)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed write must not stop the unload's other saves
            _LOGGER.warning("Could not save the chart log at shutdown; recent event rows may be lost", exc_info=True)

    def add_occupancy_row(self, event: str | None) -> None:
        """Issue #1425: one chart_log row at an occupancy moment -- leaving, coming home (``occupancy_change``) and
        the away setback being applied or skipped when the away timer expires (``occupancy_setback``).

        Occupant view: without it the band and the Away strip changed only at the next 30-minute poll, so a short Away
        was a single row (a band spike, a bar off by up to 15 minutes). The band schedule is re-resolved first so the
        row carries the band of the new occupancy, the same one-choke-point band every other row reads. Never raises:
        a chart row must never break an occupancy change.
        """
        if self.log is None:
            return
        try:
            self.host.resolve_target_band()
            _fan_status = self.host.fan.status() if self.host.engine else "disabled"
            _lower, _upper = self.host.target_band_now()
            _LOGGER.debug("chart_log append: event=%s occupancy=%s", event, self.host.occupancy_mode)
            _indoor_occ = self.host.indoor_temp()
            _outdoor_occ = self.host.learning_outdoor_f()
            self.history.append(
                hvac=self.hvac_action(_fan_status),
                fan=self.host.fan.is_running(_fan_status),
                indoor=_indoor_occ,
                outdoor=_outdoor_occ,
                windows_open=self.host.any_sensor_open(),
                windows_recommended=bool(self.host.classification.windows_recommended)
                if self.host.classification
                else False,
                setpoint=self.setpoint(),
                comfort_target=self.comfort_target(),
                event=event,
                fan_running=self.host.fan.physically_running(_fan_status),
                nat_vent_active=bool(self.host.engine._natural_vent_active if self.host.engine else False),
                lower=_lower,
                upper=_upper,
                nat_vent_target=self.host.nat_vent_target_now(),
                indoor_sensors=self.indoor_sensors(),
                room_temps=self.room_temps(),
                steer_f=self.steer_f(),
                steer_by=self.steer_by(),
                recal_false=self.host.recalibration.false_entities(),
                learn_excl=self.learn_excl(),
                **self.row_context(indoor=_indoor_occ, outdoor=_outdoor_occ),
            )
        except Exception:  # noqa: BLE001 - a chart row must never break an occupancy change
            _LOGGER.debug("chart_log: occupancy row not written (%s)", event, exc_info=True)

    async def add_thermostat_row(self, new_action: Any, *, event: str) -> None:
        """An event-driven chart_log row from a thermostat change (``hvac_action_change``, and since Issue #1694
        ``setpoint_change``). Never raises."""
        with contextlib.suppress(Exception):
            _LOGGER.debug(
                "chart_log append: event=%s hvac=%r fan=%s",
                event,
                new_action,
                self.host.fan.is_running(),
            )
            _band_lower_hac, _band_upper_hac = self.host.target_band_now()
            # Issue #1234: the always-primary reading (never the sleep-window swap) that live swing
            # sampling uses, so thermal_replay's swing backfill reads the same sensor.
            _primary_hac = self.host.indoor_reading().primary_value
            _indoor_hac = self.host.indoor_temp()
            self.history.append(
                hvac=new_action,
                fan=self.host.fan.is_running(),
                indoor=_indoor_hac,
                indoor_primary=_primary_hac if isinstance(_primary_hac, int | float) else None,
                outdoor=None,
                windows_open=self.host.any_sensor_open(),
                windows_recommended=(
                    bool(self.host.classification.windows_recommended) if self.host.classification else False
                ),
                setpoint=self.setpoint(),
                comfort_target=self.comfort_target(),
                event=event,
                fan_running=self.host.fan.physically_running(),
                nat_vent_active=bool(self.host.engine._natural_vent_active if self.host.engine else False),
                lower=_band_lower_hac,
                upper=_band_upper_hac,
                nat_vent_target=self.host.nat_vent_target_now(),
                indoor_sensors=self.indoor_sensors(),
                room_temps=self.room_temps(),
                steer_f=self.steer_f(),
                steer_by=self.steer_by(),
                recal_false=self.host.recalibration.false_entities(),
                learn_excl=self.learn_excl(),
                # outdoor=None on this row, so no outdoor feels-like (same value the row stores)
                **self.row_context(indoor=_indoor_hac, outdoor=None),
            )
            await self.host.executor_job(self.history.save)

    async def add_poll_row(self, indoor_temp: float | None, outdoor_temp: float | None) -> None:
        """The row of every planning cycle (30 minutes), then the file. Never raises."""
        with contextlib.suppress(Exception):
            # Extract current-hour prediction to persist alongside actual reading
            _pred_outdoor_val: float | None = None
            if indoor_temp is None:
                # Issue #1039: pred_indoor is written regardless of indoor (the archived
                # value was recorded ~4h earlier while healthy); only indoor is null.
                _LOGGER.debug(
                    "chart log: indoor_temp unavailable — indoor logged as null; pred_indoor still written"
                    " (thermostat may be unknown/unavailable)"
                )
            _now_dt = dt_util.now()
            _pred_outdoor_val = self.host.weather.forecast_now(_now_dt)
            _pred_indoor_val, _pred_indoor_source = self.host.predicted_indoor_for(_now_dt)
            # Issue #982: compute once, reuse below — same "compute once" pattern as the
            # classification_change site (Issue #510 0.4), avoids 3 separate
            # fan.status() calls (and duplicate WARNING logs) for the same instant.
            _fan_status_poll = self.host.fan.status() if self.host.engine else "disabled"
            _chart_hvac_poll = self.hvac_action(_fan_status_poll)
            _setpoint_f = self.setpoint()
            _LOGGER.debug(
                "chart_log append: event=30min_poll hvac=%r fan=%s",
                _chart_hvac_poll,
                self.host.fan.is_running(_fan_status_poll),
            )
            if self._poll_waits_for_startup(indoor_temp):
                # Issue #1329: right after a restart the thermostat may not have reported yet (no indoor reading, no
                # HVAC state) and a dedicated outdoor sensor may still be falling back to the forecast. An entry made
                # now would chart that half-loaded moment as a real reading; the next poll records the real one.
                _LOGGER.debug("chart_log: thermostat not reporting yet during start-up — poll entry skipped")
            else:
                _band_lower_poll, _band_upper_poll = self.host.target_band_now()
                self.history.append(
                    hvac=_chart_hvac_poll,
                    fan=self.host.fan.is_running(_fan_status_poll),
                    indoor=indoor_temp,
                    outdoor=outdoor_temp,
                    windows_open=self.host.any_sensor_open(),
                    windows_recommended=bool(self.host.classification.windows_recommended)
                    if self.host.classification
                    else False,
                    pred_outdoor=_pred_outdoor_val,
                    pred_indoor=_pred_indoor_val,
                    setpoint=_setpoint_f,
                    comfort_target=self.comfort_target(),
                    fan_running=self.host.fan.physically_running(_fan_status_poll),
                    nat_vent_active=bool(self.host.engine._natural_vent_active if self.host.engine else False),
                    lower=_band_lower_poll,
                    upper=_band_upper_poll,
                    nat_vent_target=self.host.nat_vent_target_now(),
                    indoor_sensors=self.indoor_sensors(),
                    room_temps=self.room_temps(),
                    steer_f=self.steer_f(),
                    steer_by=self.steer_by(),
                    recal_false=self.host.recalibration.false_entities(),
                    learn_excl=self.learn_excl(),
                    **self.row_context(indoor=indoor_temp, outdoor=outdoor_temp),
                )
                await self.host.executor_job(self.history.save)
                _LOGGER.debug(
                    "chart_log pred_indoor=%.1f indoor=%.1f delta=%+.1f (%s)",
                    _pred_indoor_val if _pred_indoor_val is not None else float("nan"),
                    indoor_temp if indoor_temp is not None else float("nan"),
                    (_pred_indoor_val - indoor_temp)
                    if (_pred_indoor_val is not None and indoor_temp is not None)
                    else float("nan"),
                    _pred_indoor_source,
                )

    def add_day_type_row(self, indoor: float | None, outdoor: float | None) -> None:
        """A row when the day becomes another type (``classification_change``). Never raises."""
        with contextlib.suppress(Exception):
            # Issue #510 0.4: compute once, reuse below — avoids duplicate
            # fan.status() calls (and duplicate WARNING logs) for the same instant.
            _fan_status_cc = self.host.fan.status() if self.host.engine else "disabled"
            _chart_hvac_cc = self.hvac_action(_fan_status_cc)
            _LOGGER.debug(
                "chart_log append: event=classification_change hvac=%r fan=%s",
                _chart_hvac_cc,
                self.host.fan.is_running(_fan_status_cc) if self.host.engine else False,
            )
            _band_lower_cc, _band_upper_cc = self.host.target_band_now()
            self.history.append(
                hvac=_chart_hvac_cc,
                fan=self.host.fan.is_running(_fan_status_cc) if self.host.engine else False,
                indoor=indoor,
                outdoor=outdoor,
                windows_open=self.host.any_sensor_open(),
                windows_recommended=bool(cast(DayClassification, self.host.classification).windows_recommended),
                setpoint=self.setpoint(),
                comfort_target=self.comfort_target(),
                event="classification_change",
                fan_running=self.host.fan.physically_running(_fan_status_cc) if self.host.engine else False,
                nat_vent_active=bool(self.host.engine._natural_vent_active if self.host.engine else False),
                lower=_band_lower_cc,
                upper=_band_upper_cc,
                nat_vent_target=self.host.nat_vent_target_now(),
                indoor_sensors=self.indoor_sensors(),
                room_temps=self.room_temps(),
                steer_f=self.steer_f(),
                steer_by=self.steer_by(),
                recal_false=self.host.recalibration.false_entities(),
                learn_excl=self.learn_excl(),
                **self.row_context(indoor=indoor, outdoor=outdoor),
            )

    def add_override_row(self) -> None:
        """A row when somebody changes the thermostat's mode by hand (``override``). Never raises."""
        with contextlib.suppress(Exception):
            _indoor = self.host.indoor_temp()
            _outdoor_val = self.host.learning_outdoor_f()
            _chart_hvac_ov = self.hvac_action()
            _LOGGER.debug(
                "chart_log append: event=override hvac=%r fan=%s",
                _chart_hvac_ov,
                self.host.fan.is_running(),
            )
            _band_lower_ov, _band_upper_ov = self.host.target_band_now()
            self.history.append(
                hvac=_chart_hvac_ov,
                fan=self.host.fan.is_running(),
                indoor=_indoor,
                outdoor=_outdoor_val,
                windows_open=self.host.any_sensor_open(),
                windows_recommended=(
                    bool(self.host.classification.windows_recommended) if self.host.classification else False
                ),
                setpoint=self.setpoint(),
                comfort_target=self.comfort_target(),
                event="override",
                fan_running=self.host.fan.physically_running(),
                nat_vent_active=bool(self.host.engine._natural_vent_active if self.host.engine else False),
                lower=_band_lower_ov,
                upper=_band_upper_ov,
                nat_vent_target=self.host.nat_vent_target_now(),
                indoor_sensors=self.indoor_sensors(),
                room_temps=self.room_temps(),
                steer_f=self.steer_f(),
                steer_by=self.steer_by(),
                recal_false=self.host.recalibration.false_entities(),
                learn_excl=self.learn_excl(),
                **self.row_context(indoor=_indoor, outdoor=_outdoor_val),
            )

    def _poll_waits_for_startup(self, indoor_temp: float | None) -> bool:
        """True while start-up coalescing runs and the thermostat has not reported yet (Issue #1329).

        Only the start-up window: a thermostat that drops out later is still charted with an empty indoor reading
        (Issue #1039), because that is a real outage the occupant should see.
        """
        if not self.host.settling:
            return False
        state = self.host.hass.states.get(self.host.config.get("climate_entity", ""))
        return state is None or is_unavailable_state(state.state) or indoor_temp is None

    def tick_heating_output(self) -> None:
        """5-minute tick (Issue #1987): a chart row when the heating output moved since the last one. Never raises."""
        try:
            column = self.heating_output_column()
            if column and heating_output.needs_row(self.history.last_entry(), column):
                self.host.spawn(self.add_thermostat_row(heating_output.HEATING, event="heating_output_change"))
        except Exception:  # noqa: BLE001 - a chart row must never break thermal sampling
            _LOGGER.debug("heating output tick failed", exc_info=True)

    def tick_neighbour(self) -> None:
        """5-minute tick (Issue #1986): a chart row when the main zone moved since the last one. Never raises."""
        try:
            columns = self.neighbour_columns()
            if columns and linked_zones.needs_row(self.history.last_entry(), columns):
                self.host.spawn(self.add_thermostat_row(self.hvac_action(), event="linked_zone_change"))
        except Exception:  # noqa: BLE001 - a chart row must never break thermal sampling
            _LOGGER.debug("linked zone tick failed", exc_info=True)

    def hvac_action(self, _fan_status: str | None = None) -> str:
        """Return the thermostat's current hvac_action string for chart logging, exactly as reported.

        Owner decision 2026-11-13 ("Never, remove it."): a run exists only when the thermostat reports heating or
        cooling, so a ``fan`` is never relabelled as heating/cooling any more. The #109 fan->heating/cooling remap
        (and its #982 exception for CA's own fan) is gone with the #93 fallback. ``_fan_status`` is accepted for the
        callers and unused. Returns "" if the climate entity is unavailable.
        """
        del _fan_status
        climate_id = self.host.sources.chart_entity()  # Issue #1546 (part 2): the source that runs, else the one in use
        cs = self.host.hass.states.get(climate_id) if climate_id else None
        if cs is None:
            _LOGGER.debug("chart_hvac_action: climate entity unavailable, logging ''")
            return ""
        return str(cs.attributes.get("hvac_action", "")).lower()

    def setpoint(self) -> float | None:
        """Return the live thermostat's ``temperature`` (single-setpoint target) in °F,
        for chart_log's ``setpoint`` field (Phase 3a).

        Mirrors the read the 30-min poll ``chart_log.append()`` site has always done
        (only heat/cool modes carry a real commanded setpoint) — extracted here so the
        3 event-driven ``chart_log.append()`` call sites (``classification_change``/
        ``override``/``hvac_action_change``) can share it instead of writing ``None`` for
        ``setpoint`` (the gap Investigation B found: those 3 sites never populated it,
        leaving the historical "effective target" series with holes at exactly the moments
        an event fired between 30-min polls). The 30-min poll site itself was later found
        to hold its own independent (and independently broken — see below) copy of this
        same read rather than calling this helper; it now calls this helper too.

        Reads HA's standard single-setpoint climate attribute, ``temperature`` (the same
        key read correctly at every other setpoint call site in this integration, e.g.
        ``coordinator.py``'s override-detection code and ``automation.py``). This method
        and the 30-min poll's former inline copy both read the nonexistent
        ``target_temperature`` key instead until fixed — confirmed via a live chart_log
        pull (SSH) showing 0 non-null ``setpoint`` values across the entire production
        history (15k+ entries, both heat and cool) for the real zone.
        """
        # #1546 (part 2): the source the row's ``hvac`` describes
        return self.host.setpoint_of(self.host.sources.chart_entity())

    def comfort_target(self) -> float | None:
        """The room's comfort target (internal F) while the remote-sensor outer loop holds an offset, else None.

        Issue #1194 (d): the chart log's ``setpoint`` is what the thermostat reports, which during an offset night is
        the COMMANDED value (target + offset). The comfort target is recorded beside it, only on such rows, so the
        chart can draw the room's target and the thermostat's command as two series and never show the offset as a
        comfort-band change. Read from the engine's one description of the loop, never re-derived.
        """
        engine = self.host.engine
        getter = getattr(engine, "remote_offset_state", None)
        if not callable(getter):
            return None
        try:
            st = getter()
        except Exception:  # noqa: BLE001 - a chart row must never fail on the loop description
            return None
        if not isinstance(st, RemoteOffsetState) or st.offset_f is None or abs(st.offset_f) < 1e-6:
            return _overcool_target(engine)
        return st.comfort_target_f

    def indoor_sensors(self) -> dict[str, float | None]:
        """Every configured indoor sensor's reading for chart_log's ``indoor_sensors`` (Issue #1230 R0).

        ``{entity_id: internal degrees F (2 dp) or None}`` for the climate entity, ``indoor_temp_entity`` and
        ``sleep_indoor_temp_entity`` (when configured), read on every row regardless of the sleep window or which source
        is in use, under the resolver's own parse/plausibility/stale rules (``indoor_temp.read_indoor_sensors_f``).
        Pure read: no events, nothing above DEBUG; never raises (an unreadable config yields ``{}``).
        """
        try:
            return read_indoor_sensors_f(
                hass=self.host.hass,
                unit=self.host.config.get("temp_unit", "fahrenheit"),
                climate_entity=self.host.config.get("climate_entity"),
                indoor_temp_entity=self.host.config.get("indoor_temp_entity"),
                sleep_indoor_temp_entity=self.host.config.get("sleep_indoor_temp_entity"),
                companion_entities=self.host.thermostat_temp_sensors(),
            )
        except Exception:  # noqa: BLE001 - a chart row must never fail on the sensor snapshot
            _LOGGER.debug("chart_log: indoor sensor snapshot failed", exc_info=True)
            return {}

    def room_temps(self) -> dict[str, float | None] | None:
        """Every room's reading for chart_log's ``room_temps`` (Issue #1353): ``{room_id: internal F (2 dp) | None}``.

        None (no key on the row) for a zone with no rooms, so those zones' logs do not change. Read on every row, under
        the room outputs' own rules (``room_tracker.read_room_temps_f``: a reading the output would call unavailable is
        None). Pure read: no events, nothing above DEBUG; never raises into a chart row.
        """
        try:
            zone_rooms = stored_rooms(self.host.config)
            if not zone_rooms:
                return None
            return read_room_temps_f(
                self.host.hass, zone_rooms, self.host.config.get("temp_unit", "fahrenheit"), dt_util.utcnow()
            )
        except Exception:  # noqa: BLE001 - a chart row must never fail on the room snapshot
            _LOGGER.debug("chart_log: room temperature snapshot failed", exc_info=True)
            return None

    def steer_f(self) -> float | None:
        """The rooms' steering offset in force for chart_log's ``steer_f`` (Issue #1903 follow-up), internal F.

        ``AutomationEngine.room_steering_offset_in_force_f``: 0.0 while the rooms hold no offset, None (no key on the
        row) for a zone with no steering room or when the engine cannot say. Never raises into a chart row.
        """
        getter = getattr(getattr(self.host, "engine", None), "room_steering_offset_in_force_f", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:  # noqa: BLE001 - a chart row must never fail on the steering read
            _LOGGER.debug("chart_log: room steering offset read failed", exc_info=True)
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return None
        return float(value)

    def steer_by(self) -> dict[str, Any] | None:
        """Who steered at this row for chart_log's ``steer_by`` (Issue #1930): ``{"ids": [...], "push_f": F}``.

        ``AutomationEngine.steer_by_now``: the rooms steering then, or the bedroom sensor's room at night, and the push
        (internal F, signed). None (no key on the row) when nobody steered or the engine cannot say. Only well-formed
        values are written. Never raises into a chart row.
        """
        getter = getattr(getattr(self.host, "engine", None), "steer_by_now", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:  # noqa: BLE001 - a chart row must never fail on the steering read
            _LOGGER.debug("chart_log: steering read failed", exc_info=True)
            return None
        if not isinstance(value, Mapping):
            return None
        ids = value.get("ids")
        push = value.get("push_f")
        if not isinstance(ids, (list, tuple)) or not ids or not all(isinstance(i, str) and i for i in ids):
            return None
        if isinstance(push, bool) or not isinstance(push, (int, float)) or not math.isfinite(push):
            return None
        return {"ids": list(ids), "push_f": round(float(push), 2)}

    def learn_excl(self) -> list[str] | None:
        """The chart row's ``learn_excl`` mask (the reasons learning is excluded as the row is written), else None."""
        return row_field(self.host.learning_exclusion())

    def row_context(self, *, indoor: float | None = None, outdoor: float | None = None) -> dict[str, Any]:
        """Per-row context for chart_log (Issue #1230 R2): occupancy mode, override/grace flag, the comfort sensor, and
        (Issue #1406) the drawn hold ``hold_lower``/``hold_upper`` when it differs from the band schedule.

        ``occupancy`` draws the Away / Vacation strip, ``override`` the Override / grace strip, ``band_sensor`` names
        the sensor the Target Band applied to on that row. Issue #1414: ``indoor``/``outdoor`` are the SAME values the
        row stores under those keys; they feed the humidity / feels-like fields (``humidity``, chart
        display only). Read only; never raises into a chart row.
        """
        out: dict[str, Any] = {}
        # Issue #1406: the band the chart drew on this row, when it differs from the band schedule (lower/upper).
        out.update(self._row_hold())
        reading: IndoorTempReading | None = None
        try:
            mode = getattr(self.host, "occupancy_mode", None)
            if isinstance(mode, str) and mode:
                out["occupancy"] = mode
            engine = self.host.engine
            if engine is not None and (bool(engine._manual_override_active) or bool(engine._grace_active)):
                out["override"] = True
            out.update(self._windows_planned())
            out.update(self._ventilation())  # Issue #1914
            out.update(self.heating_output_column())  # Issue #1987
            out.update(self.neighbour_columns())  # Issue #1986
            out.update(self.host.sun.chart_column(dt_util.now()))  # Issue #2134
            reading = self.host.indoor_reading()
            source = reading.source_entity
            if isinstance(source, str) and source:
                out["band_sensor"] = source
        except Exception:  # noqa: BLE001 - a chart row must never fail on context
            _LOGGER.debug("chart_log: could not read row context", exc_info=True)
        out.update(self.humidity(indoor_f=indoor, outdoor_f=outdoor, reading=reading))
        return out

    def _row_hold(self) -> dict[str, Any]:
        """``band_off`` while every thermostat is completely off (Issue #1985: no band is drawn; the pair then holds the
        safe temperatures that start one again, if any does), else
        chart_log's ``hold_lower``/``hold_upper`` for this row (Issue #1406), or {} when the chart draws the band
        schedule itself (``lower``/``upper``), so ordinary rows stay as small as before. See
        ``_hold_now()``. Equal within 0.05 F (the display band rounds a bank hour to 1 dp) counts as
        the same band; the pair is stored to 2 dp (at most ~42 bytes a row, the chart-log size budget)."""
        if self.band_off():
            low, high = self.restart_limits()
            pair = {"hold_lower": low, "hold_upper": high}
            return {"band_off": True, **{k: round(v, 2) for k, v in pair.items() if v is not None}}
        lower, upper = self.host.target_band_now()
        hold_lower, hold_upper = self._hold_now()
        if lower is None or upper is None or hold_lower is None or hold_upper is None:
            return {}
        try:
            if abs(float(hold_lower) - float(lower)) < 0.05 and abs(float(hold_upper) - float(upper)) < 0.05:
                return {}
            return {"hold_lower": round(float(hold_lower), 2), "hold_upper": round(float(hold_upper), 2)}
        except TypeError, ValueError:
            return {}

    def _windows_planned(self) -> dict[str, Any]:
        """``{"windows_planned": bool}`` for a chart row: whether the operation timeline expects the windows open now.

        Issue #1436: the PAST "Win plan" strip read ``windows_recommended`` (the classifier's live flag, true at 4 AM on
        a warm day), so it disagreed with the plan as soon as the plan's close time went by. The row now records what
        the plan said, the same meaning as the strip's faded part. Empty (key absent) with no timeline; never raises.
        """
        try:
            tl = self.host.timeline.shown()  # a chart row is written mid-cycle: never build the plan here
            if tl is None:
                return {}
            return {"windows_planned": bool(planned_windows_open(tl, dt_util.now()))}
        except Exception:  # noqa: BLE001 - a chart row must never fail on the plan
            _LOGGER.debug("chart_log: could not read the planned window state", exc_info=True)
            return {}

    def _ventilation(self) -> dict[str, float]:
        """``vent_on`` / ``vent_bypass`` for a chart row (Issue #1914), only when a ventilation entity is set."""
        if not vent_input.ventilation_configured(getattr(self.host, "config", None)):
            return {}
        recovery, outdoor_air = self.host.ventilation_fractions()
        return {"vent_on": round(recovery, 3), "vent_bypass": round(outdoor_air, 3)}

    def heating_output_column(self) -> dict[str, float | None]:
        """``heat_out`` (or ``heat_w``) for a chart row (Issues #1987, #2149): only with Heating Output set and the main
        thermostat heating."""
        if heating_output.output_entity(getattr(self.host, "config", None)) is None:
            return {}
        return heating_output.row_column(
            self.host.hass.states.get,
            self.host.config,
            action=self.hvac_action(),
            source=self.host.sources.chart_entity(),
        )

    def heater_watts(self, ref_w: float) -> float | None:
        """The power the electric heater runs at now, or ran at last (Issue #2149), from the chart rows, so it is known
        again after a restart. ``ref_w``: the watts the asking model was learned at. None without Heating Output."""
        if heating_output.output_entity(getattr(self.host, "config", None)) is None or self.log is None:
            return None
        now = dt_util.now().timestamp()
        last = self.log.last_entry()
        known = self._heater_level
        if (
            known is not None
            and known[0] is last
            and known[1] == ref_w
            and 0 <= now - known[2] < _HEATER_LEVEL_MAX_AGE_S
        ):
            return known[3]
        watts = None
        for days in (2, 30, 400):  # the last run is nearly always recent; after a summer it is months back
            rows = self.log.rows_between(now - days * 86400.0, now + 1.0)
            watts = heater_power.current_level(
                heater_power.timed_rows(self.log.raw_entries() if rows is None else rows), now, ref_w
            )
            if watts is not None or rows is None:
                break
        self._heater_level = (last, ref_w, now, watts)
        return watts

    def neighbour_columns(self) -> dict[str, float | None]:
        """``near_f`` / ``near_u`` for a linked room zone's chart row (Issue #1986); nothing for any other zone."""
        main = self.host.main_zone_now()
        return {} if main is None else linked_zones.row_columns(*main)

    def humidity(
        self, *, indoor_f: float | None, outdoor_f: float | None, reading: IndoorTempReading | None = None
    ) -> dict[str, float]:
        """The Issue #1414 chart-row fields ``humidity``, ``feelslike``, ``outdoor_humidity``, ``outdoor_feelslike``.

        CHART DISPLAY ONLY: nothing in automation or control reads these fields (decisions read the filtered dew point
        from the same resolver, ``_read_dew_point``, Issue #1690). Indoor humidity belongs to the room whose
        temperature the row records: the role is chosen from ``reading.source_entity`` (sleep-window swapped), so in
        the sleep window it is the bedroom's humidity sensor or nothing, never the day room's. ``feelslike`` is the NWS
        heat index of the row's ``indoor`` (no wind indoors); ``outdoor_feelslike`` is the NWS heat index or wind chill
        of the row's ``outdoor`` with the weather entity's ``wind_speed`` converted to mph. Internal F, never rounded;
        a key is present only with a value. Never raises.
        """
        out: dict[str, float] = {}
        try:
            cfg = self.host.config
            sleep_entity = cfg.get("sleep_indoor_temp_entity")
            if reading is None:
                reading = self.host.indoor_reading()
            source = getattr(reading, "source_entity", None)
            role = indoor_role_for(source, sleep_entity)
            chosen, sources, fallback = self.host.humidity_role_inputs(role, source)

            def _discover(eid: str, exclude: bool) -> tuple[str, ...]:
                return self.host.device_sensors(eid, "humidity", exclude)

            rh_in, src_in = resolve_humidity(
                self.host.hass,
                role,
                chosen=chosen,
                source_entities=sources,
                fallback_entity=fallback,
                discover=_discover,
            )
            self.host.note_humidity_source(role, src_in, rh_in, chosen)
            # Issue #1459: keep the OTHER indoor room's device lookup warm too (event loop, in-memory registry), so
            # get_chart_data()'s capabilities block (executor thread, cache-only) can tell a bedroom humidity sensor
            # exists in the daytime and the day room's in the sleep window.
            other = ROLE_INDOOR_DAY if role == ROLE_INDOOR_SLEEP else ROLE_INDOOR_SLEEP
            for eid in self.host.humidity_role_inputs(other)[1]:
                if isinstance(eid, str) and eid:
                    _discover(eid, True)
            if rh_in is not None:
                out["humidity"] = rh_in
                fl_in = feels_like_f(indoor_f, rh_in)
                if fl_in is not None:
                    out["feelslike"] = fl_in

            weather = cfg.get("weather_entity")
            chosen_out, sources_out, fallback_out = self.host.humidity_role_inputs(ROLE_OUTDOOR)
            rh_out, src_out = resolve_humidity(
                self.host.hass,
                ROLE_OUTDOOR,
                chosen=chosen_out,
                source_entities=sources_out,
                fallback_entity=fallback_out,
                discover=_discover,
            )
            self.host.note_humidity_source(ROLE_OUTDOOR, src_out, rh_out, chosen_out)
            if rh_out is not None:
                out["outdoor_humidity"] = rh_out
            wind_mph = None
            ws = self.host.hass.states.get(weather) if weather else None
            if ws is not None:
                wind_mph = wind_speed_to_mph(ws.attributes.get("wind_speed"), ws.attributes.get("wind_speed_unit"))
            fl_out = feels_like_f(outdoor_f, rh_out, wind_mph)
            if fl_out is not None:
                out["outdoor_feelslike"] = fl_out
        except Exception:  # noqa: BLE001 - a chart row must never fail on humidity
            _LOGGER.debug("chart_log: could not read humidity / feels-like", exc_info=True)
        return out

    def display_band(
        self,
        now: datetime,
        thermal_model: dict | None,
        hourly_forecast_override: list[dict] | None = None,
        *,
        raw_band: list[dict] | None = None,
    ) -> list[dict]:
        """The target band the CHART DRAWS (internal °F), Issue #1404: the band schedule with each time-of-use bank
        hour drawn as the hold the thermostat is told (``automation.tou_bank_band``: pre-cool ceiling = target,
        pre-heat floor = target), the same band Status, the briefing and the thresholds quote.

        DISPLAY ONLY. ``_build_target_band_for()`` (``raw_band``) is unchanged and still feeds the prediction curve,
        chart_log, the comfort score and the v4 plan: its bank hours keep the #786 shape (the bank target on the
        opposite edge), so no decision input moves. The hour bucket holding ``now`` follows ``current_hold()``: a bank
        something defers right now is drawn as the schedule band, the band the thermostat is actually on. On any
        parse problem the raw band is returned.
        """
        if raw_band is None:
            raw_band = self.host.build_target_band(now, thermal_model, hourly_forecast_override)
        return self._kept_band(
            self.host.fireplace.chart_band(
                self._widened_band(
                    self._bank_band(
                        now,
                        thermal_model,
                        hourly_forecast_override,
                        self._away_pending_band(now, thermal_model, hourly_forecast_override, raw_band),
                    ),
                    now,
                    thermal_model,
                    hourly_forecast_override,
                ),
                now,
            ),
            now,
        )

    def _kept_band(self, band: list[dict], now: datetime) -> list[dict]:
        """The band without the hours in which every thermostat is completely off (Issue #1985), DISPLAY ONLY: nothing
        keeps a band then. Hours from an arrival window on keep theirs."""
        off = getattr(getattr(self.host, "engine", None), "nothing_runs_away", None)
        occ = getattr(self.host, "occupancy_mode", OCCUPANCY_HOME)
        if not band or not callable(off) or occ not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            return band
        now_ts = self.host.chart_entry_at(band, now).get("ts")

        def _kept(e: dict) -> bool:
            if e.get("ts") == now_ts:
                return off(occ) is not True
            at = dt_util.parse_datetime(str(e.get("ts")))
            return at is None or off(occ, dt_util.as_local(at)) is not True

        return [e for e in band if _kept(e)]

    def _away_pending_band(
        self,
        now: datetime,
        thermal_model: dict | None,
        hourly_forecast_override: list[dict] | None,
        raw_band: list[dict],
    ) -> list[dict]:
        """``display_band``'s away-timer layer (Issue #1425), DISPLAY ONLY.

        Occupant view: after everyone leaves, Climate Advisor waits ``away_delay_minutes`` before it sends the
        setback, so the thermostat is still on the home band; the band schedule (the zone's occupancy is already away)
        drew the setback from the moment you left. While that timer is pending the hour in force now is drawn as the
        home band. The band schedule itself (prediction, comfort score, chart_log ``lower``/``upper``) is unchanged.
        """
        if (
            not raw_band
            or self.host.occupancy_mode != OCCUPANCY_AWAY
            or not getattr(self.host, "away_delay_running", False)
        ):
            return raw_band
        try:
            home = self.host.build_target_band(
                now, thermal_model, hourly_forecast_override, occupancy_mode=OCCUPANCY_HOME
            )
            home_by_ts = {e.get("ts"): e for e in home}
            now_ts = self.host.chart_entry_at(raw_band, now).get("ts")
            return [home_by_ts.get(now_ts, e) if e.get("ts") == now_ts else e for e in raw_band]
        except Exception:  # noqa: BLE001 - a display layer must never break the chart
            _LOGGER.debug("chart away-pending band unavailable", exc_info=True)
            return raw_band

    def _widened_band(
        self,
        band: list[dict],
        now: datetime,
        thermal_model: dict | None = None,
        hourly_forecast_override: list[dict] | None = None,
    ) -> list[dict]:
        """Away/Vacation: the hours drawn as the thermostat holds them (``chart_setback.setback_band``), DISPLAY ONLY.

        Occupant view: a high-cost period widens the setback (cool 83 F for an Away band 60-80 F with a 3 F
        expansion; Issue #1404), and "When away: Off" (#1985) or a period set to Off (#1984) holds the safe
        temperature. The band schedule (prediction, comfort score, chart_log ``lower``/``upper``) is unchanged.
        """
        c = getattr(self.host, "classification", None)
        occ = self.host.occupancy_mode
        if c is None or occ not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            return band
        try:
            res = self.host.tou.phase
            bank = self.host.tou.bank_window()
            hold = self.host.current_hold(now)
            return setback_band(
                band,
                SetbackHours(
                    now=now,
                    occupancy_mode=occ,
                    config=self.host.config,
                    day_mode=c.hvac_mode,
                    expansion_f=float(getattr(res, "expansion_f", None) or 0.0),
                    widen_start=getattr(res, "schedule_start", None),
                    widen_end=getattr(res, "window_end", None),
                    bank_start=bank[0] if bank else None,
                    bank_end=bank[1] if bank else None,
                    away_pending=occ == OCCUPANCY_AWAY and getattr(self.host, "away_delay_running", False),
                    bank_owns_now=hold is not None and hold.bank is not None,
                    hold_now=hold.safety_hold if hold is not None else None,
                    hold_at=lambda at: self.host.planned_safety_hold(occ, at),
                    periods=self.host.tou.peak_windows(now, timedelta(hours=48)),
                ),
                lambda: self.host.build_target_band(
                    now, thermal_model, hourly_forecast_override, with_tou_window=False, with_tou_peaks=False
                ),
            )
        except Exception:  # noqa: BLE001 - a display layer must never break the chart
            _LOGGER.debug("chart widened band unavailable", exc_info=True)
            return band

    def _bank_band(
        self,
        now: datetime,
        thermal_model: dict | None,
        hourly_forecast_override: list[dict] | None,
        raw_band: list[dict],
    ) -> list[dict]:
        """``display_band``'s bank layer: bank hours drawn as the hold (see there)."""
        window = self.host.tou.bank_window()
        if window is None:
            return raw_band
        start, end, target, mode = window
        if start is None or end is None or target is None or mode not in ("cool", "heat"):
            return raw_band
        try:
            base = {
                e["ts"]: e
                for e in self.host.build_target_band(
                    now, thermal_model, hourly_forecast_override, with_tou_window=False
                )
            }
            hold = self.host.current_hold(now)
            owns_now = hold is not None and hold.bank is not None
            out: list[dict] = []
            for e in raw_band:
                b = base.get(e.get("ts"))
                ts = datetime.fromisoformat(str(e.get("ts")))
                if b is None or b.get("lower") is None or b.get("upper") is None:
                    out.append(e)
                    continue
                if ts <= now < ts + timedelta(hours=1):
                    # The hour in force now follows the live hold: the bank while it owns the thermostat (also in the
                    # bucket the bank opened or ends in), the schedule band when deferred or over.
                    if not owns_now:
                        out.append(b)
                        continue
                elif not start <= ts < end:
                    out.append(e)
                    continue
                band = tou_bank_band(
                    ComfortBand(floor=float(b["lower"]), ceiling=float(b["upper"]), active="", reason="chart"),
                    float(target),
                    mode,
                )
                out.append({**e, "lower": round(band.floor, 1), "upper": round(band.ceiling, 1)})
            return out
        except TypeError, ValueError:
            _LOGGER.debug("chart bank band unavailable, drawing the band schedule", exc_info=True)
            return raw_band

    def _hold_now(self) -> tuple[float | None, float | None]:
        """The band the chart DRAWS for the current instant (Issue #1406), internal F, or ``(None, None)``.

        Occupant view: during an Away cool bank to 77 F in a 60-80 F band the live chart draws 60-77 (what the
        thermostat holds), while ``_target_band_lower_upper_now()`` (the band SCHEDULE that chart_log's
        ``lower``/``upper`` persist for the replay tools, the prediction and the comfort score) keeps 77-80. This is the
        live chart's own function, ``display_band()``, run on this cycle's cached schedule
        (``_target_band_schedule``) with the same thermal model the cycle built it with, and read at the same bucket
        (``_band_entry_at``) as ``_target_band_lower_upper_now()``, so a row's hold is what the live chart drew for
        it: the bank as the hold while it owns the thermostat, the schedule band while it is deferred, the
        Away/Vacation period widened. DISPLAY ONLY: no decision reads it. Never raises (a chart row must never fail).
        """
        schedule = self.host.band_schedule
        if not schedule:
            return None, None
        try:
            now = dt_util.now()
            engine = getattr(self.host, "engine", None)
            thermal_model = self.host.learned_model() if engine else self.host.control_model(None)
            display = self.display_band(now, thermal_model, raw_band=list(schedule))
            if not display or self.band_off():
                return None, None
            chosen = self.host.chart_entry_at(display, now)
            return chosen.get("lower"), chosen.get("upper")
        except Exception:  # noqa: BLE001 - a display read must never break a chart row
            _LOGGER.debug("chart_log: hold band unavailable", exc_info=True)
            return None, None

    def band_off(self) -> bool:
        """Every thermostat is completely off now (Issue #1985): the chart draws no band."""
        off = getattr(getattr(self.host, "engine", None), "nothing_runs_away", None)
        return callable(off) and off(getattr(self.host, "occupancy_mode", OCCUPANCY_HOME)) is True

    def restart_limits(self) -> tuple[float | None, float | None]:
        """The safe temperatures (internal F) past which a thermostat that is off now starts again (Issue #1985), each
        None when nothing starts there: the chart draws them while there is no band. DISPLAY ONLY. Never raises."""
        try:
            view = self.host.decide_sync(self.host.engine.away_off_view) if self.band_off() else None
            if not view or not (view.get("restart") or {}).get("sources"):
                return None, None
            limits = safety_limits(self.host.config)
            side = self.host.away_off.restart_side(view)
            return (limits.low_f if side != "cool" else None, limits.high_f if side != "heat" else None)
        except Exception:  # noqa: BLE001 - a display read must never break the chart
            _LOGGER.debug("chart: restart temperatures unavailable", exc_info=True)
            return None, None

    def _overcool_commanded_window(self) -> tuple[datetime, float] | None:
        """``AutomationEngine.overcool_commanded_window()`` (Issue #1694), tolerant of stub engines."""
        getter = getattr(getattr(self.host, "engine", None), "overcool_commanded_window", None)
        if not callable(getter):
            return None
        try:
            window = getter()
        except Exception:  # noqa: BLE001 - the chart never fails on the overcool description
            return None
        return window if isinstance(window, tuple) and len(window) == 2 else None

    _CA_SWAPS_AHEAD_S = 8 * 86400.0  # the chart's longest look-ahead (7 d, Issue #1483) plus a day

    def ca_swaps(
        self,
        raw_log: Sequence[dict[str, Any]],
        start: float,
        end: float,
        *,
        now: datetime,
        historical: bool,
        ahead_s: float = _CA_SWAPS_AHEAD_S,
    ) -> list[float]:
        """Epochs at which the reading CA uses swaps sensor (bedtime / wake-up), for breaking the chart's CA lines.

        Occupant view: the hallway and the bedroom read differently, so a line that follows "the reading Climate
        Advisor uses" (the actual CA reading, today's prediction, v4's line) must not be drawn straight through the
        swap. Engine-independent (Issue #1400 follow-up): the top-level ``ca_swaps`` key works with any engine
        selection. ``prediction_accuracy.ca_swap_epochs`` holds the rule. Display only; never raises.
        """
        try:
            return ca_swap_epochs(
                raw_log,
                start,
                end if historical else max(end, now.timestamp()) + ahead_s,
                tz=now.tzinfo or aware_tz(datetime.now().astimezone()),
                sleep_sensor=self.host.config.get("sleep_indoor_temp_entity"),
                sleep_time=sleep_window_times(self.host.config)[0],
                wake_time=sleep_window_times(self.host.config)[1],
            )
        except Exception:  # noqa: BLE001 - display only: an unbroken line beats no line
            _LOGGER.debug("chart: sensor swap times failed", exc_info=True)
            return []

    def capabilities(self) -> dict[str, bool]:
        """What this zone has set up, for the Status chart key (Issue #1459): seven booleans, display only.

        Occupant view: a chart control locks only when the home cannot have it as set up (no outdoor sensor, no fan,
        no door/window sensors, no occupancy switches, no humidity source, v4 switched off); "nothing in view yet"
        never locks. Each flag reads the same config keys / helpers production already uses. Runs on the executor
        thread inside ``get_chart_data()``: config and ``hass.states`` reads only, and the humidity device lookup is
        cache-only (``_companion_sensors_cache``, kept warm on the event loop by ``humidity``); a lookup
        not cached yet reads as available, so a humidity flag is False only after a warmed lookup found nothing. No I/O.
        Never raises: a key whose check fails is True (nothing locks) and the failure is logged at debug.
        """
        cfg = self.host.config

        def _fan() -> bool:
            label = _fan_device_label(cfg)
            if label == "hvac_fan":
                return True
            return label in ("whf", "both") and bool(cfg.get(CONF_FAN_ENTITY))

        def _humidity(*roles: str) -> bool:
            def _cached(eid: str, exclude: bool) -> tuple[str, ...]:
                return self.host.known_device_sensors(eid, "humidity", exclude)

            for role in roles:
                chosen, sources, fallback = self.host.humidity_role_inputs(role)
                value, _src = resolve_humidity(
                    self.host.hass,
                    role,
                    chosen=chosen,
                    source_entities=sources,
                    fallback_entity=fallback,
                    discover=_cached,
                )
                if value is not None:
                    return True
                # A device lookup not made yet on the event loop (cold cache, e.g. right after a restart, before the
                # first chart row) is unknown, and unknown means available: time must never lock a control.
                exclude = role != ROLE_OUTDOOR
                if any(
                    isinstance(eid, str) and eid and not self.host.device_sensors_looked_up(eid, "humidity", exclude)
                    for eid in sources
                ):
                    return True
            return False

        checks: dict[str, Callable[[], bool]] = {
            "v4_running": lambda: self.host.engine_running(prediction_engines.ENGINE_V4),
            "outdoor_sensor": lambda: (
                cfg.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)
                in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
                and bool(cfg.get("outdoor_temp_entity"))
            ),
            "fan": _fan,
            "door_sensors": lambda: bool(self.host.monitored_sensors()),
            "occupancy": lambda: any(cfg.get(k) for k in OCCUPANCY_TOGGLE_KEYS),
            "humidity_indoor": lambda: _humidity(ROLE_INDOOR_DAY, ROLE_INDOOR_SLEEP),
            "humidity_outdoor": lambda: _humidity(ROLE_OUTDOOR),
        }
        out: dict[str, bool] = {}
        for key, check in checks.items():
            try:
                out[key] = bool(check())
            except Exception:  # noqa: BLE001 - display only: an unknown capability never locks a control
                _LOGGER.debug("chart capability %s check failed; treating it as set up", key, exc_info=True)
                out[key] = True
        return out

    def get_chart_data(self, range_str: str = "24h", before_ts: float | None = None) -> dict[str, Any]:
        """Build chart data for the dashboard panel.

        Returns a dict with four series: predicted outdoor, predicted indoor,
        actual outdoor, and actual indoor temperatures over a 24-hour period,
        plus a rolling state log filtered/downsampled to the requested range.

        range_str: one of "6h", "12h", "24h", "3d", "7d", "30d", "1y"
        before_ts: optional Unix epoch *seconds* upper-bound anchor.  When
            provided the chart log is queried for [anchor - range, anchor)
            instead of [now - range, now).  Forecast and prediction series are
            suppressed for historical views (more than 1 h before now).
        """
        now = dt_util.now()
        current_hour = now.hour + now.minute / 60.0

        # Resolve the optional historical anchor.
        # Use UTC for the anchor datetime — chart log entries are stored in UTC
        # (or UTC-offset ISO strings), so UTC comparison is always correct.
        anchor_dt: datetime | None = None
        is_historical = False
        if before_ts is not None:
            anchor_dt = datetime.fromtimestamp(before_ts, tz=UTC)
            # View is "historical" when the anchor is more than 1 hour before now
            is_historical = (now - anchor_dt).total_seconds() > 3600

        thermal_model = (
            self.host.learning.get_thermal_model(learning_health=self.host.shown_learning_health())
            if self.host.learning
            else {}
        )
        unit = self.host.config.get("temp_unit", "fahrenheit")
        _LOGGER.debug(
            "Chart data: thermal_model conf_passive=%s conf_hvac=%s passive=%d fan=%d vent=%d solar=%d heat=%d cool=%d",
            thermal_model.get("confidence_k_passive", "none"),
            thermal_model.get("confidence", "none"),
            thermal_model.get("observation_count_passive", 0),
            thermal_model.get("observation_count_fan_only", 0),
            thermal_model.get("observation_count_vent", 0),
            thermal_model.get("observation_count_solar", 0),
            thermal_model.get("observation_count_heat", 0),
            thermal_model.get("observation_count_cool", 0),
        )
        log_entries = self.history.get_entries(range_str, before=anchor_dt)
        actual_outdoor, actual_indoor = actual_lines(log_entries, unit)

        def _conv(v: float | None) -> float | None:
            return display_temp(v, unit)

        # Issue #470/#514: the band (timestamps, pre-cool trigger/target, and the
        # _compute_target_band_schedule() call itself) is computed once, HERE, via the
        # shared _build_target_band_for() helper — the canonical "call site A" — and
        # threaded into _build_predicted_indoor_future() below via its band_schedule=
        # parameter, so the displayed band and the ODE prediction curve always agree.
        _hvac_mode = getattr(self.host.classification, "hvac_mode", None) if self.host.classification else None
        if is_historical:
            # Issue #514: a historical viewport must show what the target band
            # actually was at that past time, not today's live band recomputed
            # against today's config/occupancy/classification. Read the immutable
            # per-cycle lower/upper snapshot persisted into chart_log at that time
            # (Phase 2 steps 6-7) instead of calling _build_target_band_for() with
            # today's `now`. Pre-fix entries (written before this field existed)
            # come back as {"lower": None, "upper": None} via plain dict.get() —
            # same null-safe shape as extract_historical_setpoint() already uses.
            # Issue #1015: this reads `log_entries` BEFORE state_log_row() is applied
            # (below), so the raw internal-Fahrenheit lower/upper are converted exactly
            # once here via _conv() -- no double conversion even though lower/upper are
            # also in CHART_LOG_CONVERTED_TEMP_KEYS for the state_log output.
            _raw_band = None
            _conv_band = [
                {"ts": e["ts"], "lower": _conv(e["lower"]), "upper": _conv(e["upper"])}
                for e in extract_historical_target_band(log_entries)
            ]
        else:
            # Issue #906: extend the real hourly forecast with synthetic days derived
            # from the daily forecast so the chart's Target Band/Predicted Indoor/
            # Forecast Outdoor/activity bars aren't stuck at the weather integration's
            # short hourly horizon (met.no: 48h) — see _build_extended_hourly_forecast()
            # for the synthesis details and its own INFO-level summary logging.
            _extended_forecast = self.host.extended_forecast(now, unit)
            _raw_band = self.host.build_target_band(
                now, self.host.control_model(thermal_model), hourly_forecast_override=_extended_forecast
            )
            # Issue #1404: the band DRAWN (and its setpoint and defense lines) is the display band, where a
            # time-of-use bank hour shows what the thermostat is told; _raw_band still feeds the prediction below.
            _display_band = self.display_band(
                now,
                self.host.control_model(thermal_model),
                hourly_forecast_override=_extended_forecast,
                raw_band=_raw_band,
            )
            _conv_band = [
                {"ts": e["ts"], "lower": _conv(e["lower"]), "upper": _conv(e["upper"])} for e in _display_band
            ]

        # Historical views suppress forward-looking series (prediction + forecast).
        # They are meaningless for a window anchored in the past and would confuse
        # the chart by overlaying future data on a historical viewport.
        if is_historical:
            predicted_indoor = []
            forecast_outdoor = []
            _fallback_inputs = None
            _raw_predicted_indoor: list[dict] = []
            _raw_forecast_outdoor: list[dict] = []
        else:
            # Issue #802: kept in raw (internal Fahrenheit) units alongside the display-unit
            # `predicted_indoor`/`forecast_outdoor` below — the regime walk's pure decision
            # functions (decide_nat_vent_gate/decide_nat_vent_exit/decide_ode_ceiling_guard)
            # must be fed the same unit system the zone's raw comfort_heat/comfort_cool/
            # sleep_heat/etc. are stored in (matching the existing convention already used by
            # status.next_automation_action()'s own decide_nat_vent_gate() call, which reads
            # the v3 path / _build_future_forecast_outdoor() directly, never a
            # display-unit-converted copy) — converting first and comparing against raw config
            # thresholds would silently corrupt every decision for a non-Fahrenheit-display
            # user. Converting only once, at the end, also fixes a pre-existing bug in this
            # exact code path: compute_effective_target_forward() previously received the
            # already-converted _conv_band as its `target_band` input, then its output was
            # converted a second time via _conv(e["target"]) below — a real double-conversion
            # for Celsius-display users, invisible on an all-Fahrenheit install.
            # Issue #1694 (Chart Coverage): while humid overcool lowers the commanded cool setpoint, the ODE (and its
            # fallback) gets the commanded value for the hours it can still be in force; the Target Band stays the band.
            _ode_band = band_with_commanded_window(_raw_band, self._overcool_commanded_window(), now)
            _raw_predicted_indoor = self.host.predict_indoor(
                _extended_forecast,
                now,
                current_indoor_temp=self.host.indoor_temp(),
                thermal_model=thermal_model,
                occupancy_mode=self.host.occupancy_mode,
                classification=self.host.classification,
                band_schedule=_ode_band,
                tomorrow_window=self.host.tomorrow_window_plan(),
                zone_service=self.host.zone_service(),
                observed=self.host.observe_only_thermostat(),
                ventilation=self.host.ventilation_forecast(now),  # Issue #1914
            )
            predicted_indoor = [{"ts": p["ts"], "temp": _conv(p["temp"])} for p in _raw_predicted_indoor]
            _fallback_inputs = (_extended_forecast, now, _ode_band)  # the fallback sees the same command (#1694)
            _raw_forecast_outdoor = self.host.outdoor_ahead(_extended_forecast)
            forecast_outdoor = [{"ts": p["ts"], "temp": _conv(p["temp"])} for p in _raw_forecast_outdoor]

        # Issue #1230 R2: one actual line per indoor sensor (chart_log ``indoor_sensors``, internal F, read from the raw
        # rows BEFORE state_log_row strips the field), converted once here like actual_indoor/actual_outdoor above.
        # Occupant view: the hallway and the bedroom each get their own line, so the chart never draws one line across
        # the moment Climate Advisor swaps which sensor it reads.
        _shown_sensor_ids, _actual_by_sensor = sensor_lines(log_entries, unit)
        _window_end = (anchor_dt or now).timestamp()
        _v4_block = self.host.v4.chart_series(
            now=now,
            start=_window_end - CHART_RANGE_DAYS.get(range_str, 1.0) * 86400.0,
            end=_window_end,
            range_str=range_str,
            unit=unit,
            historical=is_historical,
            sensor_ids=_shown_sensor_ids,
            raw_log=log_entries,
        )
        _emitter_block = self.host.emitter.chart_series(
            now=now,
            start=_window_end - CHART_RANGE_DAYS.get(range_str, 1.0) * 86400.0,
            end=_window_end,
            range_str=range_str,
            unit=unit,
            historical=is_historical,
            raw_log=log_entries,
        )
        # Issue #1400 follow-up: CA's sensor swaps for EVERY line that follows the reading CA uses, any engine
        # (the v4 block's breaks only exist while v4 does). None at daily resolution: a daily mean is no one sensor's.
        _ca_swaps: list[str] = []
        if CHART_RANGE_DAYS.get(range_str, 1.0) <= 30.0:
            _swap_tz = now.tzinfo or datetime.now().astimezone().tzinfo
            _ca_swaps = [
                datetime.fromtimestamp(t, _swap_tz).isoformat(timespec="seconds")
                for t in self.ca_swaps(
                    log_entries,
                    _window_end - CHART_RANGE_DAYS.get(range_str, 1.0) * 86400.0,
                    _window_end,
                    now=now,
                    historical=is_historical,
                )
            ]
        _indoor_sensors_out = self.host.v4.sensors_meta(_shown_sensor_ids)
        _engines_block = self.host.prediction_engines_payload()
        # While the primary engine has no usable fit, the main line is the plain schedule estimate (the engine-agnostic
        # no-model path of _build_predicted_indoor_future), never the other engine. DISPLAY ONLY.
        _schedule_estimate: list[dict] = []
        if _engines_block.get("fallback") and _fallback_inputs is not None:
            _schedule_estimate = self._schedule_estimate(_fallback_inputs, unit)
        log_entries = [state_log_row(e, unit) for e in log_entries]

        # Phase 3 (Investigation B, #786 follow-up): unified "effective target" chart line —
        # the real system target at any point in time regardless of source (comfort band,
        # TOU banking, or nat-vent thermostatic cycling). Historical portion reads chart_log's
        # setpoint/nat_vent_target fields directly; forward portion derives from the same
        # target_band/predicted_activity/TOU-window data already computed above — no new
        # resolution logic. predicted_activity is computed here (rather than inline in the
        # return dict below, as it was before this field existed) so both it and the new
        # forward effective-target series can share the one computation.
        #
        # Issue #802: the forward regime (which hours are nat-vent-eligible vs. HVAC, and
        # whether an off-classified day escalates to active cooling mid-day) is now resolved
        # ONCE here via walk_forward_regime() — a genuine forward walk of the same
        # decide_nat_vent_gate()/decide_nat_vent_exit()/decide_ode_ceiling_guard() pure
        # functions production uses live — and shared by both compute_predicted_activity()
        # (fan_active/windows_recommended/hvac_mode per hour) and
        # compute_effective_target_forward()'s tier 3 (hvac_mode_by_ts). This replaces the
        # old standalone temperature-inequality heuristic, which had no session memory and
        # was self-defeating against nat-vent's own predicted cooling effect.
        if is_historical:
            _regime_by_ts: dict[str, dict] = {}
        else:
            _regime_by_ts = self._regime_ahead(
                now, thermal_model, _extended_forecast, _raw_predicted_indoor, _raw_forecast_outdoor, _raw_band or []
            )

        # Issue #1436: the window and nat-vent flags per hour are the PLAN's (the operation timeline's window periods
        # and nat-vent sessions, the same spans the chart's faded strips draw), never the regime walk's: the walk knows
        # nothing of the plan's close time, so the forward Target line drew a nat-vent target all night under a plan
        # that closes the windows at 7 PM. A coordinator with no timeline (degraded) keeps the walk, as every surface's
        # degraded path does.
        _plan_spans: list[dict] | None = None
        if not is_historical:
            _plan_spans = self._plan_spans(now)
        _predicted_activity = (
            []
            if is_historical
            else compute_predicted_activity(_conv_band, _regime_by_ts, self.host.config, plan_spans=_plan_spans)
        )
        _hvac_mode_by_ts = {ts: regime.get("hvac_mode", "off") for ts, regime in _regime_by_ts.items()}
        _effective_target_history = [
            {"ts": e["ts"], "target": _conv(e["target"])} for e in extract_historical_effective_target(log_entries)
        ]
        _commanded_setpoint_history = [
            {"ts": e["ts"], "target": _conv(e["target"])} for e in extract_historical_commanded_setpoint(log_entries)
        ]
        if is_historical:
            _effective_target_forecast: list[dict] = []
        else:
            _nv_hysteresis = float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
            _effective_target_forecast = [
                {"ts": e["ts"], "target": _conv(e["target"])}
                for e in compute_effective_target_forward(
                    _raw_band or [],
                    _predicted_activity,
                    _hvac_mode_by_ts,
                    _nv_hysteresis,
                    self.host.config,
                    tou_precondition_window=self.host.tou.bank_window(),
                )
            ]

        # Issue #1414 (chart display only): outdoor humidity / feels-like ahead, from the REAL hourly forecast (never
        # the synthetic extension, which has no humidity), present only when the provider's entries carry humidity.
        _humidity_forecast = {} if is_historical else self._humidity_ahead(now, unit)

        return {
            **_humidity_forecast,
            "predicted_indoor": predicted_indoor,
            "forecast_outdoor": forecast_outdoor,
            "actual_outdoor": actual_outdoor,
            "actual_indoor": actual_indoor,
            "current_hour": round(current_hour, 1),
            "thermal_model": thermal_model_view(thermal_model, unit),
            "state_log": log_entries,
            "target_band": _conv_band,
            # Issue #1985: hours with every thermostat completely off have no band; the chart breaks its line there
            "band_off": False if is_historical else self.band_off(),
            # Issue #1985: the safe temperatures that start a thermostat again while there is no band
            "restart_limits": (
                None if is_historical else dict(zip(("lower", "upper"), map(_conv, self.restart_limits()), strict=True))
            ),
            "predicted_setpoint": derive_predicted_setpoint(_conv_band, _hvac_mode),
            "historical_setpoint": [
                {"ts": e["ts"], "setpoint": _conv(e["setpoint"])} for e in extract_historical_setpoint(log_entries)
            ],
            "defense_lines": [] if is_historical else compute_defense_lines(_conv_band, self.host.zone_service()),
            # Issue #1544: the band edge the zone does not serve is advisory (drawn so, with its reason), never a
            # promise: {"family": "cool", "reason": "equipment"}; None when both edges are served.
            "band_advisory": None if is_historical else self.host.band_advisory(),
            "predicted_activity": _predicted_activity,
            "effective_target_history": _effective_target_history,
            "effective_target_forecast": _effective_target_forecast,
            "commanded_setpoint_history": _commanded_setpoint_history,
            # Issue #1230 R2 (additive): per-sensor actual lines, the v4 block and the prediction engine block.
            "indoor_sensors": _indoor_sensors_out,
            "actual_indoor_sensors": _actual_by_sensor,
            "v4": _v4_block,
            "emitter": _emitter_block,  # Issue #1775 (phase 3): the same shape for the radiator / underfloor model
            # Issue #1400: [iso, ...] sensor swaps; v4.breaks._ca stays as the same times within v4's 24 h horizon.
            "ca_swaps": _ca_swaps,
            "prediction_engines": _engines_block,
            "schedule_estimate": _schedule_estimate,
            # Issue #1459 (additive): what this zone has set up; the chart key locks a control only when it is False.
            "capabilities": self.capabilities(),
            "unit": unit,
        }

    def _schedule_estimate(
        self, inputs: tuple[list[dict[str, Any]], datetime, list[dict[str, Any]] | None], unit: str
    ) -> list[dict[str, Any]]:
        """The indoor line of the plain schedule, while no engine has learned enough. ``inputs``: the forecast hours,
        now and the band the main line was made from."""
        try:
            return [
                {"ts": p["ts"], "temp": display_temp(p["temp"], unit)}
                for p in self.host.predict_indoor(
                    inputs[0],
                    inputs[1],
                    current_indoor_temp=self.host.indoor_temp(),
                    thermal_model={},
                    occupancy_mode=self.host.occupancy_mode,
                    classification=self.host.classification,
                    band_schedule=inputs[2],
                    tomorrow_window=self.host.tomorrow_window_plan(),
                    zone_service=self.host.zone_service(),
                    observed=self.host.observe_only_thermostat(),
                )
            ]
        except Exception:  # noqa: BLE001 - optional line
            _LOGGER.debug("schedule estimate failed", exc_info=True)
            return []

    def _regime_ahead(
        self,
        now: datetime,
        thermal_model: dict[str, Any],
        forecast: list[dict[str, Any]],
        predicted_indoor: list[dict[str, Any]],
        forecast_outdoor: list[dict[str, Any]],
        band: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """What the zone is expected to do in each hour ahead (``chart_data.walk_forward_regime``). Internal F."""
        _ae = getattr(self.host, "engine", None)
        _day_modes = self.host.day_modes_in(forecast, now)
        _comfort_cool_raw = float(self.host.config.get("comfort_cool", DEFAULT_COMFORT_COOL))
        # Issue #1093: the SAME sealed decision the live ODE ceiling guard makes. Sensor state is only
        # known now, so the walk holds the current sealed state for every forecast hour; hours where the
        # walk plans a nat-vent/WHF session skip the guard inside walk_forward_regime() (the FSM's
        # WHF-archetype defer). One predicate, one ceiling -- the chart never disagrees with the guard.
        _house_sealed = bool(_ae and _ae._whf_house_sealed_with_known_sensors())
        _ceiling_threshold = _ae._ceiling_threshold(_comfort_cool_raw, house_sealed=_house_sealed) if _ae else None
        # Issue #1230 R6b: with a non-v3 primary the walk mirrors what the decisions read (the primary's path and
        # rates), so the chart's "effective target" never promises a guard escalation the house will not make.
        _control_path = self.host.control_path
        _walk_curve = predicted_indoor if _control_path is None else _control_path
        _regime_by_ts = walk_forward_regime(
            _day_modes,
            _walk_curve,
            forecast_outdoor,
            band,
            self.host.config,
            self.host.occupancy_mode,
            self.host.control_model(thermal_model) if _control_path is not None else thermal_model,
            _ae._manual_override_active if _ae else False,
            _ae._manual_override_mode if _ae else None,
            _ceiling_threshold,
            _ae._natural_vent_active if _ae else False,
            house_stepper=self.host.house_stepper() if _control_path is not None else None,
        )
        # Issue #1544: the chart never shows the zone running a family it does not serve (an AC hour on a
        # heat-only zone, the ceiling guard's cool escalation through a cool lockout): that hour is drawn off.
        # The current hour shows what runs now: a side the safety release is running is drawn running.
        _chart_svc = self.host.zone_service()
        if not (_chart_svc.full and _chart_svc.defends_both):
            from .coordinator import _aware_le

            _now_hour_end = now + timedelta(hours=1)

            def _shown_regime(ts: str, r: dict) -> dict:
                at = dt_util.parse_datetime(ts) if isinstance(ts, str) else None
                current = at is not None and _aware_le(at, _now_hour_end)
                mode = r.get("hvac_mode")
                ok = _chart_svc.defends(mode) if current else _chart_svc.serves(mode)
                return r if ok else {**r, "hvac_mode": "off"}

            _regime_by_ts = {ts: _shown_regime(ts, r) for ts, r in _regime_by_ts.items()}
        return _regime_by_ts

    def _plan_spans(self, now: datetime) -> list[dict[str, Any]] | None:
        """The window and ventilation spans of the day's plan, None without a plan."""
        try:
            _plan_tl = self.host.timeline.shown()  # never build the plan from a chart read
            return strip_spans(_plan_tl, now) if _plan_tl is not None else None
        except Exception:  # noqa: BLE001 - the chart never fails on the plan; it falls back to the walk
            _LOGGER.debug("chart: plan strips unavailable", exc_info=True)
            return None

    def _humidity_ahead(self, now: datetime, unit: str) -> dict[str, list[dict[str, Any]]]:
        """The outdoor humidity and feels-like lines ahead; empty when the weather service forecasts no humidity."""
        try:
            _ws = self.host.hass.states.get(self.host.config.get("weather_entity") or "")
            _wind_unit = _ws.attributes.get("wind_speed_unit") if _ws is not None else None
            _hf = build_outdoor_humidity_feelslike_forecast(self.host.weather.hourly, now, _wind_unit)
            if _hf is not None:
                return {
                    "outdoor_humidity_forecast": _hf[0],
                    "outdoor_feelslike_forecast": [
                        {"ts": p["ts"], "value": display_temp(p["value"], unit)} for p in _hf[1]
                    ],
                }
        except Exception:  # noqa: BLE001 - optional chart lines
            _LOGGER.debug("humidity forecast failed", exc_info=True)
        return {}
