"""What the zone's sensors and its thermostat read now: the room, the outdoors, the air's moisture, the setpoint.

Occupant view: the temperature Climate Advisor goes by. In the room it is the sensor you chose, the thermostat's own
finer sensor or the thermostat, and the bedroom sensor at night; outdoors your sensor, else the weather service, else
the last good forecast. Every decision, the chart and Status read the same number from here.

The pure halves: ``indoor_temp`` (which room sensor counts and why), ``temperature`` (parsing, units, freshness),
``forecast_source`` (the outdoor temperature between two forecast hours), ``humidity_sources`` and ``humidity_facts``
(the dew point). ``sensor_health`` tells the user when a reading comes from somewhere else or stops. The last outdoor
reading and its history stay with the coordinator, which hands a new one to everybody.

The chart reads the room and the moisture from an executor thread, so those reads never emit an event and never look
in the entity registry; what does says "event loop only".
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from time import monotonic as _monotonic
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.util import dt as dt_util

from .const import (
    COMPANION_SENSOR_OFF,
    COMPANION_SENSOR_REFRESH_SECONDS,
    CONF_INDOOR_HUMIDITY_ENTITY,
    CONF_OUTDOOR_HUMIDITY_ENTITY,
    CONF_SLEEP_INDOOR_HUMIDITY_ENTITY,
    CONF_THERMOSTAT_COMPANION_SENSOR,
    DEFAULT_THERMOSTAT_COMPANION_SENSOR,
    HUMIDITY_INDOOR_FRESHNESS_MINUTES,
    HUMIDITY_MEDIAN_WINDOW_MINUTES,
    MAX_PLAUSIBLE_OUTDOOR_F,
    MIN_PLAUSIBLE_OUTDOOR_F,
    OUTDOOR_SENSOR_STALE_HOURS,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    TEMP_SOURCE_WEATHER_SERVICE,
    is_unavailable_state,
)
from .forecast_source import interpolate_outdoor
from .humidity_facts import (
    SIGNAL_OUTDOOR,
    DewPoint,
    DewPointHistory,
    ReconnectWatch,
    decision_dew_point,
    paired_glitch,
    read_dew_point,
)
from .humidity_sources import ROLE_INDOOR_DAY, ROLE_INDOOR_SLEEP, ROLE_OUTDOOR, indoor_role_for, read_humidity_state
from .indoor_temp import (
    CompanionSensors,
    IndoorTempReading,
    discover_companion_sensors,
    discover_companion_temp_sensors,
    indoor_resolver_kwargs,
    resolve_indoor_temp_with_provenance,
)
from .schedule_times import _in_sleep_window
from .swing import pick_setpoint
from .temperature import (
    ha_system_unit,
    is_sensor_stale,
    read_sensor_state_f,
    read_state_temp_f,
    stale_check_applies,
    to_fahrenheit,
    unit_key_from_attr,
    unit_mismatch,
)
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .sensor_health_live import SensorHealthLive
    from .weather_live import ForecastSnapshot

_LOGGER = logging.getLogger(__name__)

# Issue #1020: (role label, entity config key, source config key or None). A role with a
# source key is only checked when that source reads the entity's state (sensor/input_number).
_SENSOR_UNIT_ROLES: Final = (
    ("outdoor_temp", "outdoor_temp_entity", "outdoor_temp_source"),
    ("indoor_temp", "indoor_temp_entity", "indoor_temp_source"),
    ("sleep_indoor_temp", "sleep_indoor_temp_entity", None),
)


class ReadingsHost(ZoneHost):
    """What only this part asks of its zone."""

    @property
    def sensor_health(self) -> SensorHealthLive:
        """It is told which source a reading came from."""
        return self._c.sensor_health

    def apply_outdoor_temp(self, value: float) -> None:
        """A new outdoor reading between two planning cycles: everybody who goes by it gets it."""
        self._c._apply_outdoor_temp(value, record_history=False)


class ReadingsLive(ZonePart):
    """One zone's readings. It keeps only what tells a good reading from a bad one; nothing is decided here."""

    state_key = "companion_proven"  # Issue #1775: the finer sensors that proved themselves

    host: ReadingsHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = ReadingsHost(coordinator)
        # Issue #1230 R1: temperature sensors on the climate entity's own device (chart_log ``indoor_sensors``), cached
        # with the monotonic time they were resolved; see ``companion_temp_sensors``.
        self._companion_temp_sensors_cache: tuple[tuple[str, ...], float] | None = None
        # Issue #1414: the same cache pattern for any (entity, device class, exclude non-room) lookup (chart humidity).
        self._companion_sensors_cache: dict[tuple[str, str, bool], tuple[tuple[str, ...], float]] = {}
        # Issue #1230 R1b: the same candidates + 'finer' latch feed the resolver for control; shared with the engine.
        self.companion = CompanionSensors()
        # Issue #1690 / #1689: the decision dew point's state (all event-loop writes; the readers are pure): the
        # reconnect memory shared with the outdoor temperature path, and the 15-minute samples.
        self.reconnect = ReconnectWatch()
        self.dew_point_history = DewPointHistory(timedelta(minutes=HUMIDITY_MEDIAN_WINDOW_MINUTES))
        # Issue #874: retry-style escalation for hourly-forecast-interpolation failures.
        # Streak resets on success; not persisted, so it naturally resets on coordinator restart.
        self._hourly_interp_unavailable_streak: int = 0
        self._climate_unit_checked: bool = False
        self._ha_unit_checked: bool = False  # Issue #1021
        self._sensor_unit_checked: set[str] = set()  # Issue #1020
        self.unit_check_info: dict[str, Any] = {}  # Issues #1020/#1021

    def restore(self, raw: Any) -> None:
        """Restore the proven set from the state file before the first resolution (#1775); a missing key is empty."""
        companion = self.companion
        climate = (getattr(self.host, "config", None) or {}).get("climate_entity")
        if not isinstance(raw, dict):
            return
        # No candidate filter here: discovery may not be ready yet; a removed companion is pruned on the next save.
        restored = {e for e, against in raw.items() if isinstance(e, str) and against == climate}
        if restored:
            companion.proven |= restored
            _LOGGER.info("Restored %d proven finer companion sensor(s) from the state file", len(restored))

    def to_state(self) -> dict[str, str]:
        """The proven finer companions as ``{companion entity: thermostat entity it was proven against}`` (#1775).

        A companion the device discovery no longer lists (removed or disabled) is dropped, also when the discovery
        found nothing at all, but only once a discovery has really run (``companion.discovered``: not an empty answer
        while HA is still starting), so a start-up race cannot erase the latch.
        """
        companion = self.companion
        climate = (getattr(self.host, "config", None) or {}).get("climate_entity")  # bare-object test coordinators
        if not isinstance(climate, str):
            return {}
        known = set(companion.entities)
        proven = list(companion.proven)  # a copy: this runs in the executor thread's save path too
        return {e: climate for e in sorted(proven) if not companion.discovered or e in known}

    def save(self) -> dict[str, Any]:
        return {"companion_proven": self.to_state()}  # also when empty, as the state file always had it

    # ---- once per planning cycle ----

    def read_temperatures(self, forecast: ForecastSnapshot | None) -> tuple[float | None, bool, float | None]:
        """Indoor, whether that is the sleep sensor's reading, and outdoor (sensor entities and AI context)."""
        # --- Temperatures for coordinator.data (sensor entities + AI context) ---
        # Issue #895: single resolver call yields both the comfort-facing value and
        # whether the sleep sensor is currently in use — never re-derive the latter
        # separately (see indoor_temp.py's IndoorTempReading docstring).
        _indoor_reading = self.indoor_reading()
        self.host.sensor_health.refresh()  # Issue #1033
        indoor_temp = _indoor_reading.value
        sleep_sensor_active = (
            _indoor_reading.source_entity is not None
            and _indoor_reading.source_entity == self.host.config.get("sleep_indoor_temp_entity")
            and _indoor_reading.recal_entity is None  # Issue #1676: the recalibration fallback is not the sleep window
        )
        # Issue #1329: with the weather service down there is no forecast, but a dedicated outdoor sensor still has
        # a live reading. Show it rather than "unknown". Issue #1337: a weather-service install shows the kept
        # forecast's value for now, the same interpolation it uses when the service is up; unknown once that runs out.
        outdoor_temp = forecast.current_outdoor_temp if forecast else self.outage_outdoor_temp()
        return indoor_temp, sleep_sensor_active, outdoor_temp

    # ---- the room ----

    def indoor_temp(self) -> float | None:
        """Read indoor temperature based on configured source type.

        Thin wrapper over ``indoor_reading()`` — unaffected callers
        keep working unchanged.
        """
        return self.indoor_reading().value

    def indoor_reading(self) -> IndoorTempReading:
        """Comfort-facing indoor temp + provenance + always-primary value (Issue #895).

        Delegates to the shared ``indoor_temp.resolve_indoor_temp_with_provenance()``
        helper (Issue #796, Step 10; extended Issue #895) so the zone and
        ``AutomationEngine`` cannot drift out of sync on source resolution or the
        plausibility guard again. Reads the settings and Home Assistant fresh on every
        call — no caching. This is the single call every provenance-needing consumer
        uses (status field, thermal-learning's always-primary sampling) — never
        re-derive "was the sleep sensor used" separately from this result.
        """
        # Issue #1826: ONE builder of the resolver's arguments, shared with the engine, so the two cannot disagree on
        # whether the bedroom sensor counts (it does not on away/vacation nights).
        return resolve_indoor_temp_with_provenance(
            **indoor_resolver_kwargs(
                hass=self.host.hass,
                config=self.host.config,
                climate_entity=self.host.config["climate_entity"],
                unit=self.host.config.get("temp_unit", "fahrenheit"),
                in_sleep_window=_in_sleep_window(dt_util.now(), self.host.config),
                occupancy_mode=self.host.known_occupancy(),
                companion=self.companion,
                recal=self.host.recalibration.for_resolver(),
            )
        )

    def primary_indoor_entity(self) -> str | None:
        """Entity id behind the always-primary indoor reading (sensor/input_number, else the climate entity)."""
        source = self.host.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK)
        if source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            return self.host.config.get("indoor_temp_entity")
        # Issue #1230 R1b: the thermostat's finer companion sensor when it is the primary reading right now.
        return self.indoor_reading().companion_entity or self.host.config.get("climate_entity")

    # ---- the outdoors ----

    def refresh_outdoor_temp(self, min_delta_f: float = 0.0) -> None:
        """Refresh the shared outdoor value between 30-min cycles (Issues #511, #1032).

        Called by the 5-min tick (all sources) and by the dedicated-sensor state listener
        (``min_delta_f=0.1`` so a chatty sensor does not fan out entity updates for sub-0.1°F
        changes). Weather-service installs refresh the interpolated estimate (#511). Sensor /
        input_number installs re-read the sensor — this is also the only periodic check that can
        notice a stale/frozen sensor, since a frozen sensor emits no state changes (#1032). Before
        #1032 sensor installs were skipped here on the false premise that their listener already
        kept them live; that listener only acted while the fan / nat-vent was active.
        """
        source = self.host.config.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)
        weather_entity = self.host.config.get("weather_entity")
        weather_state = self.host.hass.states.get(weather_entity) if weather_entity else None
        # Issue #1337: with the weather service down, a weather fallback would be the 65°F placeholder (an unavailable
        # entity has no temperature). The sensor or the kept forecast is used instead, else the last value stays.
        weather_down = weather_state is None or is_unavailable_state(weather_state.state)
        if source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            weather_attrs = weather_state.attributes if weather_state else {}
        elif weather_state:
            weather_attrs = weather_state.attributes
        else:
            weather_attrs = {}
        value = self.outdoor_temp(weather_attrs, weather_down=weather_down)
        if value is None:
            return
        previous = self.host.outdoor_temp
        if min_delta_f > 0 and previous is not None and abs(value - previous) < min_delta_f:
            return
        self.host.apply_outdoor_temp(value)

    def weather_attrs_and_down(self) -> tuple[dict, bool]:
        """The weather entity's attributes, and whether it is missing or unavailable (Issue #1337)."""
        weather_entity = self.host.config.get("weather_entity")
        state = self.host.hass.states.get(weather_entity) if weather_entity else None
        if state is None:
            return {}, True
        return state.attributes, is_unavailable_state(state.state)

    def outdoor_temp(self, weather_attrs: dict, *, weather_down: bool = False) -> float | None:
        """Read outdoor temperature based on configured source type.

        Issue #1337: ``weather_down`` (the weather entity missing or unavailable) never falls back to the weather
        service, whose only answer would be the 65°F placeholder: a failed or absent sensor uses the kept forecast
        (``outage_outdoor_temp()``), and the result is None once that is gone too. Always a float otherwise.
        """
        source = self.host.config.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)

        if source not in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            if weather_down:
                return self.outage_outdoor_temp()
            return self._get_weather_outdoor_temp(weather_attrs)[0]

        sensor_value, reason = self.read_outdoor_sensor()
        entity_id = self.host.config.get("outdoor_temp_entity")
        if reason is None:
            self.host.sensor_health.note_outdoor_sensor(None, entity_id, None, sensor_value)
            return sensor_value
        if weather_down:
            kept_value = self.outage_outdoor_temp()
            self.host.sensor_health.note_outdoor_sensor(
                reason, entity_id, "kept_forecast" if kept_value is not None else None, kept_value
            )
            return kept_value
        value_f, weather_source = self._get_weather_outdoor_temp(weather_attrs)
        self.host.sensor_health.note_outdoor_sensor(reason, entity_id, weather_source, value_f)
        return value_f

    def _get_weather_outdoor_temp(self, weather_attrs: dict) -> tuple[float, str]:
        """Weather-service outdoor temperature and which weather path produced it.

        Returns ``(value_f, source_label)`` with ``source_label`` one of
        ``weather_interpolation`` / ``weather_attribute`` (Issue #1032: the label is recorded in
        the sensor-fallback event so the Activity Log says what was actually used).
        """
        unit = self.host.config.get("temp_unit", "fahrenheit")

        # weather_service source or fallback: interpolate between the two nearest
        # hourly-forecast points instead of trusting the weather integration's live
        # "temperature" attribute directly — that attribute is itself often just a
        # coarse point-sample of the same hourly model (e.g. Met.no refreshes ~hourly),
        # so it can lag or lead true current conditions by up to ~an hour during a
        # temperature ramp (Issue #511).
        interpolated, method = interpolate_outdoor(self.host.weather.hourly, dt_util.now())
        if interpolated is not None:
            # Hourly forecast entries are already normalised to internal °F at the
            # source by WeatherLive._fetch_hourly() (Issue #1015) — no conversion here
            # (converting again would double-convert on Celsius installs).
            interpolated_f = interpolated
            if method == "edge-nearest":
                _LOGGER.debug(
                    "Outdoor temp: edge-clamped interpolation (%.1f°F) — now is outside the hourly forecast range",
                    interpolated_f,
                )
            self._hourly_interp_unavailable_streak = 0
            return interpolated_f, "weather_interpolation"

        # Issue #874: retry-style escalation, two independent pieces working together:
        # 1. This branch (interpolation unusable this cycle — could be transient, e.g. a
        #    brief hourly-forecast gap) escalates INFO -> WARNING only once the failure
        #    persists past a short streak, instead of warning on every single occurrence.
        # 2. The DEBUG call site in WeatherLive._fetch_hourly() (a stronger, more
        #    definitive signal — the underlying service call itself failed/unsupported)
        #    fires a one-time ERROR the first time it's confirmed, then stays DEBUG-only.
        self._hourly_interp_unavailable_streak += 1
        _hourly_interp_log = _LOGGER.info if self._hourly_interp_unavailable_streak <= 3 else _LOGGER.warning
        _hourly_interp_log(
            "Hourly forecast interpolation unavailable for outdoor temp — "
            "falling back to weather nowcast attribute (integration may not support hourly forecasts)"
        )
        return to_fahrenheit(float(weather_attrs.get("temperature", 65)), unit), "weather_attribute"

    def outage_outdoor_temp(self) -> float | None:
        """Outdoor °F while the weather service is down, or None (Issues #1329, #1337)."""
        return self.outage_outdoor_reading()[0]

    def outage_outdoor_reading(self) -> tuple[float | None, str | None]:
        """Outdoor °F while the weather service is down and where it came from (Issues #1329, #1337).

        A dedicated sensor / input_number's live reading first (``"sensor"``). Otherwise, as when the service is up,
        the value interpolated from the hourly forecast, here the kept one (``"kept_forecast"``). ``(None, None)``
        once neither exists. Never ``_get_weather_outdoor_temp()``'s 65°F placeholder.
        """
        if self.host.config.get("outdoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            sensor_value = self.live_dedicated_outdoor_temp()
            if sensor_value is not None:
                return sensor_value, "sensor"
        value, _method = interpolate_outdoor(self.host.weather.hourly, dt_util.now())
        return (value, "kept_forecast") if value is not None else (None, None)

    def live_dedicated_outdoor_temp(self) -> float | None:
        """The configured dedicated outdoor sensor's live reading in °F, or None (Issue #1329).

        Only for the sensor / input_number sources, and only a successful read: this never falls back to the
        weather service (it is the weather-outage path) and never to ``_get_weather_outdoor_temp()``'s placeholder.
        """
        if self.host.config.get("outdoor_temp_source") not in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            return None
        value, reason = self.read_outdoor_sensor()
        return value if reason is None else None

    def read_outdoor_sensor(self) -> tuple[float | None, str | None]:
        """Read the configured dedicated outdoor sensor as °F (Issue #1032).

        Returns ``(value_f, None)`` or ``(None, reason)`` with ``reason`` one of
        ``not_configured``, ``entity_missing``, ``unavailable``, ``non_numeric``,
        ``non_finite``, ``implausible``, ``stale``. Pure read — the caller owns the fallback.
        """
        source = self.host.config.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)
        entity_id = self.host.config.get("outdoor_temp_entity")
        if not entity_id:
            return None, "not_configured"
        unit = self.host.config.get("temp_unit", "fahrenheit")
        state = self.host.hass.states.get(entity_id)
        value_f, reason = read_sensor_state_f(state, unit)
        if reason is not None:
            return None, reason
        # read_sensor_state_f returns a value exactly when it returns no reason.
        value_f = cast(float, value_f)
        if not MIN_PLAUSIBLE_OUTDOOR_F <= value_f <= MAX_PLAUSIBLE_OUTDOOR_F:
            return None, "implausible"
        if self._outdoor_reading_glitched(entity_id, state, value_f):
            return None, "implausible"  # Issue #1689: the sensor's reconnect value (0 % / 32 F, or first after down)
        # Stale check: `sensor` only (an input_number helper legitimately stays unchanged for days).
        # last_reported updates on every report even when the value is unchanged; older HA lacks it.
        # Fails open (treated as fresh) when no real datetime is available (stubs, old HA).
        if stale_check_applies(entity_id, source) and is_sensor_stale(
            state, OUTDOOR_SENSOR_STALE_HOURS, dt_util.utcnow()
        ):
            return None, "stale"
        return value_f, None

    def _outdoor_reading_glitched(self, entity_id: str, state: Any, value_f: float) -> bool:
        """True for the outdoor sensor's reconnect glitch (Issue #1689; the shared ``paired_glitch`` rule).

        Occupant view: after an outage the outdoor sensor can report 0 % / 32.0 F for a few seconds; Climate Advisor
        keeps using the weather service for that moment instead of deciding on a false freezing night. The humidity
        paired with the reading is the humidity sensor on the SAME device (cache-only lookup, so this stays a pure
        read); without one only the "first reading after unavailable" rule applies. Never raises.
        """
        try:
            rh = None
            for cand in self.cached_companions(entity_id, "humidity", False):
                rh = read_humidity_state(self.host.hass, cand)
                if rh is not None:
                    break
            first_after = self.reconnect.first_after_unavailable(entity_id, state, dt_util.utcnow())
            return paired_glitch(value_f, rh, first_after_unavailable=first_after)
        except Exception:  # noqa: BLE001 - a glitch check never blocks a real reading
            return False

    # ---- sensors on the same device (Issues #1230, #1414, #1775) ----

    def companion_in_use(self) -> CompanionSensors | None:
        """The companion holder for the indoor resolver, or None when the occupant set it Off (Issue #1230 R1b)."""
        if (
            self.host.config.get(CONF_THERMOSTAT_COMPANION_SENSOR, DEFAULT_THERMOSTAT_COMPANION_SENSOR)
            == COMPANION_SENSOR_OFF
        ):
            return None
        return self.companion

    def companion_temp_sensors(self) -> tuple[str, ...]:
        """Temperature sensors on this zone's climate-entity device, cached (Issue #1230 R1 chart_log, R1b control).

        The entity registry is in memory, so a lookup is cheap, but rows are written from event handlers and a
        thermostat can fire many state changes a minute, so the answer is cached for
        ``COMPANION_SENSOR_REFRESH_SECONDS`` (monotonic). Setup and reload build a fresh coordinator, so they always
        resolve anew; the refresh picks up an entity the occupant enables, disables or renames without a reload and
        without owning a registry-event listener that would need teardown. Event loop only (registry access).
        """
        now = _monotonic()
        cached = self._companion_temp_sensors_cache
        if cached is not None and now - cached[1] < COMPANION_SENSOR_REFRESH_SECONDS:
            cached_found: tuple[str, ...] = cached[0]
            return cached_found
        found = discover_companion_temp_sensors(self.host.hass, self.host.config.get("climate_entity"))
        self._companion_temp_sensors_cache = (found, now)
        self.companion.entities = found
        # An empty answer while HA is still starting may only mean the registry is not ready (Issue #1775).
        self.companion.discovered = bool(found) or bool(getattr(self.host.hass, "is_running", True))
        return found

    def companion_sensors(self, entity_id: str, device_class: str, exclude_non_room: bool = True) -> tuple[str, ...]:
        """Sensors of ``device_class`` on ``entity_id``'s device, cached per key (Issue #1414; the R1 cache pattern).

        Same refresh rule as ``companion_temp_sensors``: re-read the in-memory entity registry at most every
        ``COMPANION_SENSOR_REFRESH_SECONDS`` (monotonic) per (entity, device class, exclusion). Event loop only.
        """
        key = (entity_id, device_class, bool(exclude_non_room))
        cache = self._companion_sensors_cache
        now = _monotonic()
        cached = cache.get(key)
        if cached is not None and now - cached[1] < COMPANION_SENSOR_REFRESH_SECONDS:
            cached_found: tuple[str, ...] = cached[0]
            return cached_found
        found = discover_companion_sensors(self.host.hass, entity_id, device_class, exclude_non_room=exclude_non_room)
        cache[key] = (found, now)
        return found

    def cached_companions(self, entity_id: str, device_class: str, exclude_non_room: bool = True) -> tuple[str, ...]:
        """Cache-only device lookup (Issue #1690): never reads the entity registry, so it is safe on any thread.

        Warmed on the event loop by ``companion_sensors`` (chart rows, the 5-minute dew-point sample); a lookup not
        warmed yet finds nothing, which makes the dew point unknown (today's behaviour) until the next sample.
        """
        hit = self._companion_sensors_cache.get((entity_id, device_class, bool(exclude_non_room)))
        return tuple(hit[0]) if hit else ()

    def companions_looked_up(self, entity_id: str, device_class: str, exclude_non_room: bool) -> bool:
        """Whether ``companion_sensors`` was asked for this before, whatever it found."""
        return (entity_id, device_class, exclude_non_room) in self._companion_sensors_cache

    # ---- the air's moisture ----
    # Issue #1690 (#1507 H0): the decision dew point. Same resolver and inputs as the chart rows
    # (``humidity_role_inputs``), so the chart line and the decisions always read the same sensor; the chart keeps
    # the raw value, decisions get ``humidity_facts``' filtered dew point through the coordinator's ``engine_facts``.

    def humidity_role_inputs(
        self, role: str, source_entity: str | None = None
    ) -> tuple[str | None, tuple[str | None, ...], str | None]:
        """``(chosen, source_entities, fallback_entity)`` the Issue #1414 resolver uses for ``role`` in this zone.

        One definition for the chart rows (``ChartLive.humidity``) and the chart's capabilities block (Issue #1459).
        ``source_entity`` is the row's comfort reading (``IndoorTempReading.source_entity``), searched for the day room
        between the climate entity and the dedicated indoor sensor; None leaves it out. Pure config read.
        """
        cfg = self.host.config
        if role == ROLE_INDOOR_SLEEP:
            return cfg.get(CONF_SLEEP_INDOOR_HUMIDITY_ENTITY), (cfg.get("sleep_indoor_temp_entity"),), None
        if role == ROLE_OUTDOOR:
            outdoor_sensor = (
                cfg.get("outdoor_temp_entity")
                if cfg.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE) != TEMP_SOURCE_WEATHER_SERVICE
                else None
            )
            return cfg.get(CONF_OUTDOOR_HUMIDITY_ENTITY), (outdoor_sensor,), cfg.get("weather_entity")
        climate = cfg.get("climate_entity")
        dedicated = (
            cfg.get("indoor_temp_entity")
            if cfg.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK)
            in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
            else None
        )
        return cfg.get(CONF_INDOOR_HUMIDITY_ENTITY), (climate, source_entity, dedicated), climate

    def dew_point_now(self, signal: str, now: datetime) -> DewPoint:
        """This zone's current dew point for ``signal`` (indoor / outdoor) from one reading. Pure read; never raises.

        Occupant view: the moisture of the room Climate Advisor is reading (the bedroom in the sleep window, falling
        back to the day room: dew point is house-wide), and of the air outside (outdoor sensor, else the weather
        service). While the thermostat recalibrates after a heating shutdown (Issue #1676) its own temperature is
        false, so a dew point paired with it is unknown. Indoor readings go stale after
        ``HUMIDITY_INDOOR_FRESHNESS_MINUTES``, outdoor ones after ``OUTDOOR_SENSOR_STALE_HOURS``.
        """
        try:
            cfg = self.host.config
            unit = cfg.get("temp_unit", "fahrenheit")
            watch = self.reconnect
            false_entities = tuple(self.host.recalibration.false_entities() or ())
            # The occupant's configured source per entity, for the one stale exemption (input_number helpers).
            configured_sources = {
                str(cfg.get(entity_key)): str(cfg.get(source_key))
                for entity_key, source_key in (
                    ("indoor_temp_entity", "indoor_temp_source"),
                    ("outdoor_temp_entity", "outdoor_temp_source"),
                )
                if cfg.get(entity_key) and cfg.get(source_key)
            }

            def _read(role: str, source_entity: str | None, stale_hours: float) -> DewPoint:
                chosen, sources, fallback = self.humidity_role_inputs(role, source_entity)
                exclude = role != ROLE_OUTDOOR
                return read_dew_point(
                    self.host.hass,
                    role,
                    chosen=chosen,
                    source_entities=sources,
                    fallback_entity=fallback,
                    discover=lambda eid, excl: self.cached_companions(eid, "humidity", excl),
                    discover_temp=lambda eid: self.cached_companions(eid, "temperature", exclude),
                    unit=unit,
                    stale_hours=stale_hours,
                    now=now,
                    false_entities=false_entities,
                    reconnect=watch,
                    configured_sources=configured_sources,
                )

            if signal == SIGNAL_OUTDOOR:
                return _read(ROLE_OUTDOOR, None, OUTDOOR_SENSOR_STALE_HOURS)
            indoor_hours = HUMIDITY_INDOOR_FRESHNESS_MINUTES / 60.0
            source = getattr(self.indoor_reading(), "source_entity", None)
            role = indoor_role_for(source, cfg.get("sleep_indoor_temp_entity"))
            reading = _read(role, source, indoor_hours)
            if role == ROLE_INDOOR_SLEEP and not reading.known:
                reading = _read(ROLE_INDOOR_DAY, None, indoor_hours)
            return reading
        except Exception:  # noqa: BLE001 - a decision input never raises; unknown = today's behaviour
            _LOGGER.debug("dew point: could not read %s", signal, exc_info=True)
            return DewPoint(None, reason="not_configured")

    def dew_point_fact(self, signal: str, now: datetime) -> DewPoint:
        """The decision dew point for ``signal``: the 15-minute median of the same source with the current reading,
        and the humidity source it came from (Issue #1690). Pure read."""
        return decision_dew_point(self.dew_point_now(signal, now), self.dew_point_history, signal, now)

    # ---- what the thermostat is set to ----

    def thermostat_step(self) -> Any:
        """The thermostat's advertised ``target_temp_step`` (raw; None when it advertises none or is unreadable)."""
        try:
            cs = self.host.hass.states.get(self.host.controlled_thermostat())
        except Exception:  # noqa: BLE001 - an unreadable state means "unknown step" (whole degree)
            return None
        attrs = getattr(cs, "attributes", None)
        return attrs.get("target_temp_step") if isinstance(attrs, dict) else None

    def setpoint_in_state(self, state: Any, mode: str) -> float | None:
        """The thermostat's setpoint for ``mode`` ("heat"/"cool") in internal °F, or None.

        Single-setpoint ``temperature`` first, else the heat_cool low/high pair (Issue #1048:
        climate entities expose ``temperature``, not ``target_temperature``).
        """
        unit = self.host.config.get("temp_unit", "fahrenheit")
        setpoint: float | None = pick_setpoint(lambda attr: read_state_temp_f(state, attr, unit), mode)
        return setpoint

    def live_setpoint(self) -> float | None:
        """The thermostat's single live setpoint (internal degF), or None when unreadable."""
        ae = getattr(self.host, "engine", None)  # partially built coordinators in tests
        if ae is None:
            return None
        state = self.host.hass.states.get(ae.climate_entity)
        if state is None:
            return None
        value = read_state_temp_f(state, "temperature", self.host.config.get("temp_unit", "fahrenheit"))
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def setpoint_of(self, climate_id: str | None) -> float | None:
        """``climate_id``'s live single setpoint in F while it is in heat or cool, else None."""
        unit = self.host.config.get("temp_unit", "fahrenheit")
        cs = self.host.hass.states.get(climate_id) if climate_id else None
        if cs is None or cs.state not in ("heat", "cool"):
            return None
        raw_sp = cs.attributes.get("temperature")
        if raw_sp is None:
            return None
        return to_fahrenheit(float(raw_sp), unit)

    # ---- the units the sensors report ----

    def check_climate_unit(self) -> None:
        """Error once if the thermostat's reported unit differs from the configured unit.

        Compares an exposed ``temperature_unit`` attribute with the configured unit
        (Issues #968/#1018). CA writes setpoints via from_fahrenheit(config temp_unit)
        and HA converts climate temperatures to its own system unit, so a mismatch is a
        prompt to investigate, not proof the readings are wrong (the attribute may be
        the device's native unit). Error-only, no auto-conversion. HA core climate entities normally do not
        expose ``temperature_unit`` — an absent attribute is the normal case and is
        silent. Latched only once the entity exists and is available, so a
        not-yet-ready entity at startup is re-checked on later cycles.
        """
        if self._climate_unit_checked:
            return
        climate_id = self.host.config.get("climate_entity", "")
        state = self.host.hass.states.get(climate_id) if climate_id else None
        if state is None or is_unavailable_state(state.state):
            return
        self._climate_unit_checked = True
        raw = state.attributes.get("temperature_unit")
        if raw is None:
            return
        configured = self.host.config.get("temp_unit", "fahrenheit")
        if unit_key_from_attr(raw) != configured:
            _LOGGER.error(
                "Climate entity %s reports temperature_unit=%s but Climate Advisor is "
                "configured for %s — setpoints written by CA will be wrong until "
                "this is resolved",
                climate_id,
                raw,
                configured,
            )

    def check_unit_sources(self) -> None:
        """Warn once per source when a unit disagrees with the configured ``temp_unit``.

        Issue #1021: Home Assistant's system unit (``hass.config.units.temperature_unit``)
        vs the configured unit. Issue #1020: the ``unit_of_measurement`` of the configured
        outdoor/indoor/sleep-indoor sensor entities. Log-only (plus debug-state fields),
        no auto-conversion, no I/O. A source is latched only once it can actually be
        checked, so a not-yet-ready entity is re-checked on later cycles. Entity ids are
        never logged — only the role label.
        """
        info = self.unit_check_info
        configured = self.host.config.get("temp_unit", "fahrenheit")

        if not self._ha_unit_checked:
            ha_unit = ha_system_unit(self.host.hass)
            if ha_unit is not None:
                self._ha_unit_checked = True
                info["ha_system_unit"] = ha_unit
                info["ha_unit_mismatch"] = ha_unit != configured
                if ha_unit != configured:
                    _LOGGER.warning(
                        "Temperature unit mismatch with Home Assistant: ha_unit=%s configured_unit=%s — "
                        "thermostat readings and setpoints will be misread until corrected",
                        ha_unit,
                        configured,
                    )

        checked = self._sensor_unit_checked
        for role, entity_key, source_key in _SENSOR_UNIT_ROLES:
            if role in checked:
                continue
            if source_key is not None:
                default_source = TEMP_SOURCE_WEATHER_SERVICE if role == "outdoor_temp" else TEMP_SOURCE_CLIMATE_FALLBACK
                if self.host.config.get(source_key, default_source) not in (
                    TEMP_SOURCE_SENSOR,
                    TEMP_SOURCE_INPUT_NUMBER,
                ):
                    continue
            entity_id = self.host.config.get(entity_key)
            if not entity_id:
                continue
            state = self.host.hass.states.get(entity_id)
            if state is None or is_unavailable_state(state.state):
                continue
            checked.add(role)
            sensor_unit = unit_mismatch(state.attributes.get("unit_of_measurement"), configured)
            if sensor_unit is not None:
                info.setdefault("sensor_unit_mismatches", {})[role] = sensor_unit
                _LOGGER.warning(
                    "Temperature sensor unit mismatch: role=%s sensor_unit=%s configured_unit=%s — "
                    "readings from this sensor will be misread until corrected",
                    role,
                    sensor_unit,
                    configured,
                )
