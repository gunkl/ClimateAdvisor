"""Indoor temperature read/validate logic shared by AutomationEngine and coordinator.

``AutomationEngine._get_indoor_temp_f()`` (automation.py) and
``ClimateAdvisorCoordinator._get_indoor_temp()`` (coordinator.py) independently
re-implemented the same "resolve the configured indoor temperature source, convert
to Fahrenheit" logic (Issue #796, Step 10). They had drifted: the coordinator's
version rejected physically implausible readings (e.g. a thermostat momentarily
echoing its new setpoint into ``current_temperature`` during a setpoint-only
transition) via a plausible-range guard; the automation.py version had no such
guard on either of its two source paths, so all 13 of its call sites could act on
an unvalidated glitch value. The automation.py version's ``climate_fallback`` path
also had no exception handling around the ``float(temp)`` conversion, so a
non-numeric ``current_temperature`` attribute would raise uncaught instead of
being treated as unavailable like every other malformed-reading case in this
module already is.

This module is the single source of truth for that resolution, mirroring the
existing ``fan_status.py`` precedent: a tiny, dependency-free, stateless module
function that each caller (``AutomationEngine._get_indoor_temp_f()``,
``ReadingsLive.indoor_temp()``) delegates to, each still doing
its own fresh ``hass``/config read at call time — there is no shared caching here,
since the two callers read on different cadences (automation.py's timers/listeners
read between coordinator cycles).

Issue #895 added an optional sleep-window sensor override: while the configured sleep
schedule is active, ``resolve_indoor_temp_with_provenance()`` swaps the *comfort-facing*
reading to a second, bedroom-area sensor (falling back to the primary sensor if that
sensor is unavailable). The result carries both the comfort-facing value and an
always-primary ``primary_value`` field, because one consumer — thermal-learning's
whole-house OLS parameter fitting (see ``ObservationsLive._current_sample()``,
``ObservationsLive.start_hvac()``, ``ObservationsLive.sample()``,
``ObservationsLive.end_hvac()``) — must never see the swapped value: the thermal model
characterizes the whole house's envelope, not one room's comfort, so it always reads
``primary_value`` regardless of sleep-window state. Both fields are computed by one
resolver call so a caller never has to re-derive which sensor is "the" primary sensor
on its own.

Issue #1033 made failures *observable*: the resolver now also reports **why** a reading is
unavailable (``IndoorTempReading.reason`` / ``sleep_reason``: ``not_configured``,
``entity_missing``, ``unavailable``, ``no_reading``, ``non_numeric``, ``non_finite``,
``implausible``, ``stale``). It stays a pure read: it holds no state and never announces —
the once-per-episode log line and Activity Log events are owned by exactly one event-loop
caller (``sensor_health.refresh``). Announcing from here would be unsafe:
``get_chart_data`` reaches this module from an executor thread, and ``coordinator._emit_event``
itself calls back into the indoor read. Per-call diagnostics are therefore DEBUG only; the one INFO line per real
change of the room's sensor (Issue #1230 R1c) is written by ``sensor_health_live._note_indoor_source``.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, NamedTuple

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .comfort_band import should_defer_to_occupancy_setback
from .const import (
    COMPANION_ATTR_HISTORY,
    COMPANION_CONSISTENCY_F,
    COMPANION_HOLD_OFF_SECONDS,
    COMPANION_PROOF_FINER_RATIO,
    COMPANION_PROOF_MIN_ATTR_VALUES,
    COMPANION_PROOF_MIN_COMP_VALUES,
    COMPANION_SENSOR_OFF,
    CONF_AWAKE_SCHEDULE_ENTITY,
    CONF_AWAY_STRATEGY_SECOND,
    CONF_BLOWER_BALANCE_LEARNING,
    CONF_BLOWER_BALANCE_RUNS,
    CONF_BLOWER_BALANCE_START_SPREAD_F,
    CONF_BLOWER_TRIALS_WHEN_HOME,
    CONF_FIREPLACE_BLOWER_CIRCULATION,
    CONF_FIREPLACE_ROOM_SENSOR,
    CONF_HEAT_SOURCE,
    CONF_HEATING_SYSTEM,
    CONF_MAIN_SENSOR_LOCATION,
    CONF_ROOM_IDLE_MARGIN_F,
    CONF_SECOND_CLIMATE_ENTITY,
    CONF_SECOND_HEATING_SYSTEM,
    CONF_SECOND_MAIN_SENSOR_LOCATION,
    CONF_THERMOSTAT_COMPANION_SENSOR,
    CONF_THERMOSTAT_RECAL_GUARD,
    DEFAULT_HEATING_SYSTEM,
    DEFAULT_MAIN_SENSOR_LOCATION,
    DEFAULT_THERMOSTAT_COMPANION_SENSOR,
    DEFAULT_THERMOSTAT_RECAL_GUARD,
    HEATING_SYSTEM_FORCED_AIR,
    INDOOR_SENSOR_STALE_HOURS,
    MAIN_SENSOR_LOCATION_KEYS,
    MAIN_SENSOR_REMOTE,
    REMOTE_CONTEXT_MAIN,
    REMOTE_CONTEXT_SLEEP,
    REMOTE_OFFSET_FRESHNESS_MINUTES,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    THERMOSTAT_SOURCE_MAIN,
    is_unavailable_state,
)
from .linked_zones import LINK_KEYS, main_zone_id
from .rooms import stored_rooms
from .schedule_times import SCHEDULE_TIME_KEYS
from .source_router import second_source_of
from .temperature import is_sensor_stale, read_attribute_temp_f, read_sensor_state_f, stale_check_applies
from .thermostat_recal import ThermostatRecal
from .time_utils import seconds_since

_LOGGER = logging.getLogger(__name__)

# Plausible indoor temperature range in Fahrenheit. Values outside this band indicate
# a sensor glitch (e.g. a thermostat echoing its new setpoint into current_temperature
# during a setpoint-only transition) and are treated as unavailable rather than
# propagated into automation decisions or the chart log.
MIN_PLAUSIBLE_INDOOR_F: float = 40.0
MAX_PLAUSIBLE_INDOOR_F: float = 110.0


class IndoorTempReading(NamedTuple):
    """Result of resolving indoor temperature, with provenance.

    ``value``/``source_entity`` are the comfort-facing reading — sleep-window swapped
    when applicable. ``primary_value`` is ALWAYS the primary-source resolution, never
    swapped; thermal-learning sampling must read this field, never ``value``.
    """

    value: float | None
    source_entity: str | None
    primary_value: float | None
    # Issue #1033: why the primary source produced no reading (None = healthy), and - only while
    # the sleep window is active with a sleep sensor configured - why the sleep sensor was not
    # used. Trailing + defaulted so existing 3-argument constructions keep working.
    reason: str | None = None
    sleep_reason: str | None = None
    # Issue #1194: the REMOTE context whose sensor supplied ``value`` (``REMOTE_CONTEXT_SLEEP`` today), or None
    # when ``value`` is the primary reading. This is the provenance the remote-sensor outer loop keys on
    # (remote value vs ``primary_value``), so a future remote-sensor context only has to set it here.
    remote_context: str | None = None
    # Issue #1230 R1b: the thermostat's finer companion sensor that supplied ``primary_value`` (None = the climate
    # attribute did), and - only when a candidate exists but was not used - why: ``not_proven`` / ``unavailable`` /
    # ``stale`` / ``implausible`` / ``inconsistent`` / ``entity_missing`` / ``non_numeric`` / ``non_finite`` /
    # ``ambiguous``. The sleep swap never changes these: they describe the primary reading.
    companion_entity: str | None = None
    companion_reason: str | None = None
    # Issue #1676: the other configured sensor that supplied ``value`` because the thermostat is recalibrating after
    # a heating shutdown (its reading is false for 10-40 minutes), else None. ``primary_value`` stays the thermostat's
    # own (false) reading; thermal learning does not sample while the recalibration lasts.
    recal_entity: str | None = None


class CompanionSensors:
    """The thermostat-companion candidates for one zone plus the 'finer' latch (Issue #1230 R1b, #1775).

    One instance per coordinator, shared with its AutomationEngine, so both resolve the same value. ``entities`` is
    refreshed by the coordinator (event loop, registry reads); the resolver only reads it. ``proven`` holds the
    entities proven finer than the thermostat's attribute (see ``_note_proof``); the coordinator persists it per entry
    and restores it at startup, so a restart does not make the source flap. ``in_use`` / ``last_value`` /
    ``last_value_at`` drive the short hold-off before a proven companion that glitches is dropped (Issue #1775).
    ``discovered`` is True once a device discovery has really run (not while the registry was not ready); only then
    does the coordinator prune the persisted set. Headless runs (no registry) never create one.
    """

    __slots__ = (
        "attr_values",
        "comp_values",
        "discovered",
        "entities",
        "in_use",
        "last_value",
        "last_value_at",
        "proven",
    )

    def __init__(self, entities: Iterable[str] = ()) -> None:
        self.entities: tuple[str, ...] = tuple(entities)
        self.proven: set[str] = set()
        self.discovered: bool = False
        # Recent distinct values (native unit, rounded) of the thermostat's own attribute and of each companion.
        self.attr_values: deque[float] = deque(maxlen=COMPANION_ATTR_HISTORY)
        self.comp_values: dict[str, deque[float]] = {}
        self.in_use: str | None = None
        self.last_value: float | None = None
        self.last_value_at: datetime | None = None

    def clear_in_use(self) -> None:
        """Forget the companion in use and its held value (no usable reading to hold)."""
        self.in_use, self.last_value, self.last_value_at = None, None, None


def _is_whole(value: float) -> bool:
    """True when the finite number ``value`` is a whole number (within 0.005)."""
    return abs(value - round(value)) < 0.005


def _step(values: Iterable[float], minimum: int) -> float | None:
    """Observed resolution: the smallest gap between >= ``minimum`` distinct values, else None."""
    ordered = sorted(set(values))
    if len(ordered) < minimum:
        return None
    gaps = [round(b - a, 3) for a, b in zip(ordered, ordered[1:], strict=False) if b - a > 0.005]
    return min(gaps) if gaps else None


def _note_proof(companion: CompanionSensors, entity_id: str, attr: float, comp: float) -> None:
    """Latch ``entity_id`` as finer than the thermostat's attribute when this consistent reading proves it (#1775).

    Paths: (1) the attribute is whole-degree (no fraction ever seen) and the companion shows a fraction, unless the
    companion's observed step is known and not finer (the original rule, guarded); (2) the companion
    is demonstrably finer: its observed step (>= 4 distinct values) is at most 0.8 of the attribute's observed step
    (>= 5 distinct values), and this reading sits off the attribute's grid. A companion that is as coarse as the
    thermostat, coarser, frozen (too few distinct values) or has no evidence yet is never latched. The caller has
    already required consistency (<= 1 F).
    """
    if entity_id in companion.proven:
        return
    attr_step = _step(companion.attr_values, COMPANION_PROOF_MIN_ATTR_VALUES)
    comp_step = _step(companion.comp_values.get(entity_id, ()), COMPANION_PROOF_MIN_COMP_VALUES)
    # Path 1 only while its premise holds: the attribute has never shown a fraction (it IS whole-degree), and the
    # companion is not known to be as coarse as the thermostat (a 0.5 C or whole-C sensor shown in F).
    never_fractional = all(_is_whole(v) for v in companion.attr_values)
    not_coarser = attr_step is None or comp_step is None or comp_step <= attr_step * COMPANION_PROOF_FINER_RATIO
    if never_fractional and not_coarser and _is_whole(attr) and not _is_whole(comp):
        companion.proven.add(entity_id)
        return
    if attr_step is None or comp_step is None or comp_step > attr_step * COMPANION_PROOF_FINER_RATIO:
        return
    offset = (comp - attr) / attr_step
    if abs(offset - round(offset)) * attr_step > 0.005:
        companion.proven.add(entity_id)


def _resolve_companion_f(
    *,
    hass: Any,
    unit: str,
    climate_state: Any,
    climate_val_f: float,
    companion: CompanionSensors,
    now: datetime,
) -> tuple[float | None, str | None, str | None]:
    """The thermostat's companion sensor reading when provably more accurate: ``(value_f, entity, reason)``.

    Per reading: (a) consistent - within ``COMPANION_CONSISTENCY_F`` of the thermostat's own reading; (b) finer -
    latched in ``companion.proven`` by ``_note_proof`` (never latched without evidence, and not used before it is
    latched, so there is no flapping). It must also pass the sensor rules (parse, 40-110 F, 12 h stale). With several
    candidates it is used only when exactly one passes everything, else ``reason='ambiguous'``. Failure is a fallback,
    never an error: ``(None, None, reason)`` and the caller keeps the thermostat's reading - except that a proven
    companion that was in use and now reads unavailable / stale / implausible is held at its last good value while
    that value is no older than ``COMPANION_HOLD_OFF_SECONDS`` and still consistent with the thermostat's current
    reading, so a transient blip is not two source switches (Issue #1775). An inconsistent reading is never held.
    """
    attr_raw: Any = getattr(climate_state, "attributes", {}).get("current_temperature")
    try:
        attr_f = float(attr_raw)
    except TypeError, ValueError:
        attr_f = None
    if attr_f is not None and not math.isfinite(attr_f):
        attr_f = None
    if attr_f is not None:
        attr_key = round(attr_f, 2)
        if attr_key not in companion.attr_values:
            companion.attr_values.append(attr_key)
    accepted: list[tuple[float, str]] = []
    reasons: list[str] = []
    failures: dict[str, str] = {}
    for entity_id in companion.entities:
        state = hass.states.get(entity_id)
        val_f, reason = read_sensor_state_f(state, unit)
        if reason is not None:
            reasons.append(reason)
            failures[entity_id] = reason
            continue
        assert val_f is not None  # narrowing: read_*_f returns reason=None only with a value
        checked = _check_plausible(val_f, entity_id)
        if checked is None:
            reasons.append("implausible")
            failures[entity_id] = "implausible"
            continue
        if is_sensor_stale(state, INDOOR_SENSOR_STALE_HOURS, now):
            reasons.append("stale")
            failures[entity_id] = "stale"
            continue
        if abs(checked - climate_val_f) > COMPANION_CONSISTENCY_F:
            reasons.append("inconsistent")
            failures[entity_id] = "inconsistent"
            continue
        # The state parsed as a finite number above (read_sensor_state_f), so these conversions cannot fail.
        comp_native = float(state.state)
        seen = companion.comp_values.setdefault(entity_id, deque(maxlen=COMPANION_ATTR_HISTORY))
        if round(comp_native, 2) not in seen:
            seen.append(round(comp_native, 2))
        if attr_f is not None:
            _note_proof(companion, entity_id, attr_f, comp_native)
        if entity_id not in companion.proven:
            reasons.append("not_proven")
            continue
        accepted.append((checked, entity_id))
    if len(accepted) == 1:
        companion.in_use, companion.last_value, companion.last_value_at = accepted[0][1], accepted[0][0], now
        return accepted[0][0], accepted[0][1], None
    if len(accepted) > 1:
        return None, None, "ambiguous"
    held = companion.in_use
    if (
        held is not None
        and failures.get(held) in ("unavailable", "stale", "implausible", "no_reading", "non_numeric", "non_finite")
        and companion.last_value is not None
        and companion.last_value_at is not None
        and 0 <= seconds_since(companion.last_value_at, now=now) <= COMPANION_HOLD_OFF_SECONDS
        and abs(companion.last_value - climate_val_f) <= COMPANION_CONSISTENCY_F
    ):
        _LOGGER.debug("Companion %s %s; holding last value for the hold-off", held, failures[held])
        return companion.last_value, held, None
    companion.clear_in_use()
    return None, None, reasons[0] if reasons else None


def _resolve_primary_indoor_temp_f(
    *,
    hass: Any,
    source: str,
    unit: str,
    indoor_temp_entity: str | None,
    climate_entity: str,
    now: datetime,
) -> tuple[float | None, str | None, str | None]:
    """Resolve the primary-source indoor temperature (sensor/input_number/climate_fallback).

    Factored out of ``resolve_indoor_temp_with_provenance()`` so it's computed exactly
    once and reused for both the comfort-facing result and the always-primary
    ``primary_value`` field, rather than being resolved twice. Returns
    ``(value_f, source_entity, reason)``; ``reason`` is None exactly when ``value_f`` is set.
    """
    if source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
        if not indoor_temp_entity:
            return None, None, "not_configured"
        state = hass.states.get(indoor_temp_entity)
        val_f, reason = read_sensor_state_f(state, unit)
        if reason is not None:
            _LOGGER.debug("Indoor temp entity %s unusable: reason=%s", indoor_temp_entity, reason)
            return None, None, reason
        assert val_f is not None  # narrowing: read_*_f returns reason=None only with a value
        checked = _check_plausible(val_f, indoor_temp_entity)
        if checked is None:
            return None, None, "implausible"
        # input_number helpers legitimately stay unchanged for days (the one rule: temperature.stale_check_applies).
        if stale_check_applies(indoor_temp_entity, source) and is_sensor_stale(state, INDOOR_SENSOR_STALE_HOURS, now):
            return None, None, "stale"
        return checked, indoor_temp_entity, None

    # climate_fallback source (also the default for any unrecognized source value)
    climate_state = hass.states.get(climate_entity)
    val_f, reason = read_attribute_temp_f(climate_state, "current_temperature", unit)
    if reason is not None:
        # Only a FAILED attribute read is relabelled: a thermostat can report state "unknown"
        # (no HVAC mode) yet still publish a valid current_temperature, which must keep working.
        if reason == "no_reading" and is_unavailable_state(getattr(climate_state, "state", None)):
            reason = "unavailable"
        _LOGGER.debug("Indoor temp from climate entity %s unusable: reason=%s", climate_entity, reason)
        return None, None, reason
    assert val_f is not None  # narrowing: read_*_f returns reason=None only with a value
    checked = _check_plausible(val_f, climate_entity)
    if checked is None:
        return None, None, "implausible"
    return checked, climate_entity, None


def _resolve_sleep_indoor_temp_f(
    *, hass: Any, unit: str, sleep_indoor_temp_entity: str, now: datetime
) -> tuple[float | None, str | None]:
    """Resolve the sleep-window bedroom sensor: ``(value_f, None)`` or ``(None, reason)``."""
    state = hass.states.get(sleep_indoor_temp_entity)
    val_f, reason = read_sensor_state_f(state, unit)
    if reason is not None:
        _LOGGER.debug("Sleep indoor sensor %s unusable: reason=%s", sleep_indoor_temp_entity, reason)
        return None, reason
    assert val_f is not None  # narrowing: read_*_f returns reason=None only with a value
    checked = _check_plausible(val_f, sleep_indoor_temp_entity)
    if checked is None:
        return None, "implausible"
    if stale_check_applies(sleep_indoor_temp_entity) and is_sensor_stale(state, INDOOR_SENSOR_STALE_HOURS, now):
        return None, "stale"
    return checked, None


def _resolve_recal_alternate_f(
    *,
    hass: Any,
    unit: str,
    climate_entity: str,
    candidates: Iterable[str | None],
    companion: CompanionSensors | None,
    now: datetime,
) -> tuple[float | None, str | None]:
    """The first configured sensor that is NOT on the thermostat and reads now: ``(value_f, entity)`` (Issue #1676).

    Candidates in order (the sleep sensor, then a dedicated indoor sensor left in the config); the thermostat and the
    sensors on its own device are skipped, because they report the same false reading. Each is read under the
    sleep-sensor rules (parse, 40-110 F, 12 h stale, ``input_number`` exempt). ``(None, None)`` when none reads.
    """
    skip = {climate_entity, *(companion.entities if companion is not None else ())}
    for entity_id in candidates:
        if not entity_id or entity_id in skip:
            continue
        skip.add(entity_id)
        val_f, _reason = _resolve_sleep_indoor_temp_f(hass=hass, unit=unit, sleep_indoor_temp_entity=entity_id, now=now)
        if val_f is not None:
            return val_f, entity_id
    return None, None


def resolve_indoor_temp_with_provenance(
    *,
    hass: Any,
    source: str,
    unit: str,
    indoor_temp_entity: str | None,
    climate_entity: str,
    in_sleep_window: bool = False,
    sleep_indoor_temp_entity: str | None = None,
    now: datetime | None = None,
    companion: CompanionSensors | None = None,
    recal: ThermostatRecal | None = None,
) -> IndoorTempReading:
    """Resolve indoor temperature: comfort-facing value + provenance + always-primary value.

    ``source``/``unit``/``indoor_temp_entity``/``climate_entity`` behave exactly as before
    (see module docstring history). When ``in_sleep_window`` and ``sleep_indoor_temp_entity``
    are both set, the sleep sensor is tried first for the comfort-facing ``value`` only; on
    any failure (missing state, non-numeric, implausible, stale) it falls through to the primary
    resolution rather than returning an unavailable reading - automation must never stall
    overnight because a bedroom sensor's battery died. ``primary_value`` is always the
    unswapped primary-source reading, regardless of the sleep-sensor outcome. ``now`` (UTC) is
    only used for the staleness check and defaults to the current time.

    ``companion`` (Issue #1230 R1b, "Bug D"; default None = exactly the behavior above): on the
    ``climate_fallback`` source only, a finer temperature sensor on the thermostat's own device replaces the
    thermostat's reading as the PRIMARY value when ``_resolve_companion_f`` proves it is the same reading at finer
    resolution. ``sensor``/``input_number`` sources are explicit user choices and are never overridden. The sleep
    sensor still takes priority over both for the comfort-facing value.

    ``recal`` (Issue #1676; default None = all of the above unchanged): while ``recal.active`` (the thermostat is
    recalibrating after a heating shutdown and reads several degrees high) on the ``climate_fallback`` source, the
    comfort-facing ``value`` comes from another configured sensor that is not on the thermostat's device
    (``_resolve_recal_alternate_f``), named in ``recal_entity``, also when the thermostat itself reads nothing at that
    moment. The sleep-window swap above still comes first. With no such sensor reading, ``value`` stays the
    thermostat's. ``primary_value`` is never replaced (thermal learning asks the coordinator, which skips it).
    """
    now = now or dt_util.utcnow()
    primary_val, primary_entity, primary_reason = _resolve_primary_indoor_temp_f(
        hass=hass,
        source=source,
        unit=unit,
        indoor_temp_entity=indoor_temp_entity,
        climate_entity=climate_entity,
        now=now,
    )

    companion_entity: str | None = None
    companion_reason: str | None = None
    if (
        companion is not None
        and companion.entities
        and source not in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
        and primary_val is not None
    ):
        comp_val, companion_entity, companion_reason = _resolve_companion_f(
            hass=hass,
            unit=unit,
            climate_state=hass.states.get(climate_entity),
            climate_val_f=primary_val,
            companion=companion,
            now=now,
        )
        if comp_val is not None:
            primary_val, primary_entity = comp_val, companion_entity
    elif companion is not None:
        companion.clear_in_use()  # nothing to compare against now: a held value must not outlive the gap (#1775)

    sleep_reason: str | None = None
    if in_sleep_window and sleep_indoor_temp_entity:
        val_f, sleep_reason = _resolve_sleep_indoor_temp_f(
            hass=hass, unit=unit, sleep_indoor_temp_entity=sleep_indoor_temp_entity, now=now
        )
        if val_f is not None:
            _log_indoor_source(sleep_indoor_temp_entity, val_f)
            return IndoorTempReading(
                val_f,
                sleep_indoor_temp_entity,
                primary_val,
                primary_reason,
                None,
                REMOTE_CONTEXT_SLEEP,
                companion_entity,
                companion_reason,
            )

    if recal is not None and recal.active and source not in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
        alt_val, alt_entity = _resolve_recal_alternate_f(
            hass=hass,
            unit=unit,
            climate_entity=climate_entity,
            candidates=(sleep_indoor_temp_entity, indoor_temp_entity),
            companion=companion,
            now=now,
        )
        if alt_val is not None:
            _LOGGER.debug("Thermostat recalibrating: room reading from %s value=%.1f°F", alt_entity, alt_val)
            return IndoorTempReading(
                alt_val,
                alt_entity,
                primary_val,
                primary_reason,
                sleep_reason,
                None,
                companion_entity,
                companion_reason,
                alt_entity,
            )

    return IndoorTempReading(
        primary_val, primary_entity, primary_val, primary_reason, sleep_reason, None, companion_entity, companion_reason
    )


def read_indoor_sensors_f(
    *,
    hass: Any,
    unit: str,
    climate_entity: str | None,
    indoor_temp_entity: str | None = None,
    sleep_indoor_temp_entity: str | None = None,
    companion_entities: Iterable[str] = (),
    now: datetime | None = None,
) -> dict[str, float | None]:
    """Read EVERY configured indoor temperature source: ``{entity_id: temp_f_or_None}`` (chart_log ``indoor_sensors``).

    Occupant-first: the v4 thermal model fits one line per indoor sensor, so each chart-log row must carry what every
    configured sensor read, not only the comfort-facing value (which swaps to the bedroom sensor in the sleep window).
    Sources, in order and de-duplicated: the climate entity's ``current_temperature``, ``indoor_temp_entity`` (sensor or
    input_number) and ``sleep_indoor_temp_entity``, then ``companion_entities`` (Issue #1230 R1: the temperature sensors
    on the climate entity's own device, e.g. a thermostat whose climate attribute is whole degrees but whose device also
    exposes a 0.18 F-step sensor; found by ``discover_companion_temp_sensors``, passed in so this stays a pure read).
    Companions are read exactly like any other sensor (same unit conversion, plausibility band and 12 h stale rule).

    Each source is read under the SAME rules as the resolver (``read_sensor_state_f`` / ``read_attribute_temp_f``, the
    ``_check_plausible`` band, and the ``INDOOR_SENSOR_STALE_HOURS`` stale rule, exempting ``input_number.*`` helpers);
    a failed read is ``None``, never a placeholder. Values are internal degrees F rounded to 2 decimals (a 0.18 F-step
    sensor keeps its resolution). Independent of the sleep window and of which source is in use.

    Pure read: no events, nothing above DEBUG (``sensor_health.refresh`` already announces failures), safe on an
    executor thread, never raises (a failing source reads ``None``).
    """
    now = now or dt_util.utcnow()
    sources: list[tuple[str, bool]] = []  # (entity_id, is_climate)
    if climate_entity:
        sources.append((climate_entity, True))
    for extra in (indoor_temp_entity, sleep_indoor_temp_entity, *companion_entities):
        if extra:
            sources.append((extra, False))

    readings: dict[str, float | None] = {}
    for entity_id, is_climate in sources:
        if entity_id in readings:
            continue
        value: float | None = None
        try:
            state = hass.states.get(entity_id)
            if is_climate:
                val_f, reason = read_attribute_temp_f(state, "current_temperature", unit)
            else:
                val_f, reason = read_sensor_state_f(state, unit)
            if reason is None and val_f is not None:
                checked = _check_plausible(val_f, entity_id)
                if checked is not None and (
                    is_climate
                    or entity_id.startswith("input_number.")
                    or not is_sensor_stale(state, INDOOR_SENSOR_STALE_HOURS, now)
                ):
                    value = round(checked, 2)
        except Exception:  # noqa: BLE001 - a chart row must never fail on a sensor read
            _LOGGER.debug("Indoor sensor snapshot read failed for %s", entity_id, exc_info=True)
        readings[entity_id] = value
    return readings


# Issue #1230 R1b: a thermostat device can also carry temperature sensors that do NOT read the room air - e.g. a
# Honeywell TCC thermostat's "Outdoor temperature", or a floor-heating thermostat's "Floor temperature". The 1 F
# consistency rule alone would let such a sensor become CA's indoor reading whenever it happens to sit within 1 F of the
# room. The words are matched on the entity's OWN name (``original_name`` / ``translation_key``, i.e. without the
# device name), so a thermostat named "First Floor" keeps its room sensor. A false exclusion only means the
# pre-0.9.2 behavior (the thermostat's own reading).
_NON_ROOM_SENSOR_WORDS = ("outdoor", "outside", "exterior", "floor")


def _names_non_room_sensor(entry: Any) -> bool:
    """True when the registry entry's own name says it measures something other than the room air."""
    for raw in (getattr(entry, "original_name", None), getattr(entry, "translation_key", None)):
        if isinstance(raw, str):
            words = raw.lower().replace("_", " ").split()
            if any(word in words for word in _NON_ROOM_SENSOR_WORDS):
                return True
    return False


def discover_companion_sensors(
    hass: Any, entity_id: str | None, device_class: str, *, exclude_non_room: bool = True
) -> tuple[str, ...]:
    """``sensor.*`` entities of ``device_class`` on the SAME device as ``entity_id``, sorted (Issue #1230 R1, #1414).

    ``entity_id`` may be any registered entity (a climate entity, a temperature sensor); its own id is never returned.
    Reads only the in-memory entity registry (no I/O) and so must run on the event loop. Disabled entities are skipped
    (``include_disabled_entities=False``); ``device_class`` is the user override else the integration's original class.
    With ``exclude_non_room`` (the default, for indoor roles) a sensor whose own name says outdoor / outside /
    exterior / floor is skipped (``_names_non_room_sensor``); the outdoor humidity role passes False. No entity, an
    unregistered one, or one with no device -> ``()``. Never raises.
    """
    if not entity_id:
        return ()
    try:
        ent_reg = er.async_get(hass)
        entry = ent_reg.async_get(entity_id)
        if entry is None or entry.device_id is None:
            return ()
        found = [
            sibling.entity_id
            for sibling in er.async_entries_for_device(ent_reg, entry.device_id, include_disabled_entities=False)
            if sibling.domain == "sensor"
            and (sibling.device_class or sibling.original_device_class) == device_class
            and sibling.entity_id != entity_id
            and not (exclude_non_room and _names_non_room_sensor(sibling))
        ]
        return tuple(sorted(found))
    except Exception:  # noqa: BLE001 - discovery is best-effort; a chart row must never fail on it
        _LOGGER.debug("Companion %s sensor discovery failed for %s", device_class, entity_id, exc_info=True)
        return ()


def discover_companion_temp_sensors(hass: Any, climate_entity: str | None) -> tuple[str, ...]:
    """``sensor.*`` temperature entities on the SAME device as ``climate_entity`` (Issue #1230 R1), sorted.

    Occupant-first: many thermostats report ``current_temperature`` in whole degrees while the same device also exposes
    a finer ``device_class: temperature`` sensor; logging that sensor lets the thermal model see the real heating curve.
    A sensor whose own name says outdoor / outside / exterior / floor is skipped (``_names_non_room_sensor``).
    Thin wrapper over ``discover_companion_sensors`` (Issue #1414). Consumers: chart_log ``indoor_sensors`` and
    (Issue #1230 R1b) the ``CompanionSensors`` candidates the resolver may use for control.
    """
    return discover_companion_sensors(hass, climate_entity, "temperature")


def _log_indoor_source(source: str | None, value_f: float | None) -> None:
    """DEBUG detail of the sleep-sensor swap, per call.

    Issue #1230 R1c: the one INFO line per real change of the room's sensor (and its Activity entry) is owned by
    ``sensor_health_live._note_indoor_source``, which has the zone, the friendly names and the reason. This resolver
    runs on several paths (every minute in the sleep window, chart rows on an executor thread) and keeps no memory.
    """
    _LOGGER.debug(
        "Using sleep indoor sensor entity=%s value=%.1f°F", source, value_f if value_f is not None else float("nan")
    )


def main_sensor_remote(config: Mapping[str, Any], source: str = THERMOSTAT_SOURCE_MAIN) -> bool:
    """Whether the zone's main indoor sensor is a REMOTE sensor for thermostat ``source`` (Issue #1838, #1353 step 1).

    The per-thermostat setting (``MAIN_SENSOR_LOCATION_KEYS[source]``, default: the thermostat's own sensor) only takes
    effect when the main sensor really is a separate entity: the indoor source is a dedicated sensor or helper with an
    entity picked. With the thermostat's built-in source the main sensor IS the thermostat, whatever the setting says.
    Absent or unknown values (entries saved before the option existed) read as the thermostat's own sensor. The second
    thermostat's setting (Issue #1546) counts only while a second thermostat is saved.
    """
    key = MAIN_SENSOR_LOCATION_KEYS.get(source)
    if key is None or config.get(key, DEFAULT_MAIN_SENSOR_LOCATION) != MAIN_SENSOR_REMOTE:
        return False
    return settings_row_applies(key, config)


def main_sensor_is_separate(config: Mapping[str, Any]) -> bool:
    """Whether the zone's main indoor sensor is an entity of its own: a dedicated sensor or helper is the indoor source
    and an entity is picked (with the thermostat's built-in source the main sensor IS the thermostat)."""
    return config.get("indoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER) and bool(
        config.get("indoor_temp_entity")
    )


# Issue #1587: the zone settings of Configure > Rooms > Room settings, and the blower balancing ones among them.
BLOWER_BALANCE_KEYS: frozenset[str] = frozenset(
    {
        CONF_BLOWER_BALANCE_LEARNING,
        CONF_BLOWER_BALANCE_RUNS,
        CONF_BLOWER_BALANCE_START_SPREAD_F,
        CONF_BLOWER_TRIALS_WHEN_HOME,
    }
)
ROOM_ZONE_SETTING_KEYS: frozenset[str] = frozenset({CONF_ROOM_IDLE_MARGIN_F, *BLOWER_BALANCE_KEYS})


def forced_air_thermostats(config: Mapping[str, Any]) -> list[str]:
    """The zone's forced-air thermostats from its settings: the main one when its heating system is forced air (the
    default), then the saved second one when its heating system is. The facts ``AutomationEngine.forced_air_thermostat``
    reads; empty for a radiators or underfloor zone."""
    main = str(config.get("climate_entity") or "")
    second = second_source_of(config, main, CONF_SECOND_CLIMATE_ENTITY)
    out: list[str] = []
    if main and config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) == HEATING_SYSTEM_FORCED_AIR:
        out.append(main)
    if second is not None and config.get(CONF_SECOND_HEATING_SYSTEM) == HEATING_SYSTEM_FORCED_AIR:
        out.append(second)
    return out


def settings_row_applies(key: str, config: Mapping[str, Any]) -> bool:
    """Whether the setting ``key`` means anything for the zone ``config`` (the Settings tab hides it otherwise; the
    settings payload sends this as ``applies``, so the dashboard keeps no copy of the rule).

    The main sensor location settings apply only with a main sensor of its own (``main_sensor_is_separate``, the
    rule ``main_sensor_remote`` reads them by); the second thermostat's settings (its heating system, its sensor
    location and the heat source) only while a second thermostat is saved (``second_source_of``). The fireplace blower
    option (Issue #1882) only with a fireplace-room sensor and a forced-air thermostat (the main one, or the saved
    second one), the same facts ``AutomationEngine.forced_air_thermostat`` reads. The rooms' zone settings (Issue #1587)
    only for a zone with rooms, the blower balancing ones only with a forced-air thermostat too. The zone's own wake-up
    time and bedtime are turned off while a Home Assistant schedule is chosen (Issue #2055).
    """
    if key in SCHEDULE_TIME_KEYS:
        return not config.get(CONF_AWAKE_SCHEDULE_ENTITY)
    has_second = second_source_of(config, str(config.get("climate_entity") or ""), CONF_SECOND_CLIMATE_ENTITY)
    if key == CONF_FIREPLACE_BLOWER_CIRCULATION:
        if not config.get(CONF_FIREPLACE_ROOM_SENSOR):
            return False
        main_fa = config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) == HEATING_SYSTEM_FORCED_AIR
        second_fa = has_second is not None and config.get(CONF_SECOND_HEATING_SYSTEM) == HEATING_SYSTEM_FORCED_AIR
        return main_fa or second_fa
    if key in ROOM_ZONE_SETTING_KEYS:
        # Issue #1587: the rooms' zone settings mean something only for a zone with rooms; the blower ones only with
        # a forced-air thermostat too (the options form also asks the thermostat for fan modes).
        if not stored_rooms(config):
            return False
        return key not in BLOWER_BALANCE_KEYS or bool(forced_air_thermostats(config))
    if key in LINK_KEYS:
        return main_zone_id(config) is not None  # Issue #1986: an ordinary zone has no link settings
    if key in (CONF_SECOND_HEATING_SYSTEM, CONF_HEAT_SOURCE, CONF_AWAY_STRATEGY_SECOND) and has_second is None:
        return False
    if key == CONF_MAIN_SENSOR_LOCATION:
        return main_sensor_is_separate(config)
    if key == CONF_SECOND_MAIN_SENSOR_LOCATION:
        return has_second is not None and main_sensor_is_separate(config)
    return True


class SteeringSensor(NamedTuple):
    """The sensor the remote-sensor outer loop steers the thermostat on right now (Issue #1838, #1353 step 1).

    Deliberately separate from the reading comfort is judged by (``IndoorTempReading.value``): today the two are the
    same sensor (the bedroom sensor in the sleep window, or a remote main sensor), but the loop reads only this, so a
    later context can steer on a sensor that is not the room's comfort reading without touching any comfort decision.
    """

    context: str  # REMOTE_CONTEXT_*: which steering context supplies it
    entity_id: str
    value_f: float


def steering_sensor(reading: IndoorTempReading, *, main_remote: bool) -> SteeringSensor | None:
    """The steering sensor for ``reading``, or None when the thermostat's own sensor is the room's sensor (pure).

    Order: a remote context the resolver already names (the sleep-window bedroom sensor) steers; otherwise, when the
    main sensor is remote (``main_sensor_remote``), the main sensor steers (``REMOTE_CONTEXT_MAIN``). The sleep sensor
    therefore keeps steering in the sleep window exactly as before, and the main sensor takes over outside it (and
    whenever the sleep sensor cannot be read). With no remote context named, the reading IS the main sensor's: a
    ``sensor``/``input_number`` source never falls back to the thermostat (an unreadable sensor gives no value), and
    the #1676 recalibration stand-in applies only to the ``climate_fallback`` source, which ``main_sensor_remote``
    excludes -- so neither needs a check here.
    """
    if reading.value is None or not reading.source_entity:
        return None
    if reading.remote_context is not None:
        return SteeringSensor(reading.remote_context, reading.source_entity, reading.value)
    if main_remote:
        return SteeringSensor(REMOTE_CONTEXT_MAIN, reading.source_entity, reading.value)
    return None


def remote_reading_fresh(state: Any, entity_id: str | None, now: datetime) -> bool:
    """True when a remote sensor's reading is recent enough for the remote-sensor outer loop (Issue #1194).

    Age is measured on ``last_reported`` (``is_sensor_stale`` falls back to ``last_updated``): these sensors
    report on change in coarse steps and can sit idle for 100+ minutes, so ``last_changed`` would mark a
    healthy sensor stale. Older than ``REMOTE_OFFSET_FRESHNESS_MINUTES`` -> not fresh -> the caller uses the
    plain setpoint. ``input_number`` helpers legitimately stay unchanged for days, so they are always fresh
    (same exemption as the resolver). Fails open when timestamps are unavailable, like ``is_sensor_stale``.
    """
    if state is None:
        return False
    if entity_id and entity_id.startswith("input_number."):
        return True
    return not is_sensor_stale(state, REMOTE_OFFSET_FRESHNESS_MINUTES / 60.0, now)


def resolve_indoor_temp_f(
    *,
    hass: Any,
    source: str,
    unit: str,
    indoor_temp_entity: str | None,
    climate_entity: str,
    in_sleep_window: bool = False,
    sleep_indoor_temp_entity: str | None = None,
    companion: CompanionSensors | None = None,
    recal: ThermostatRecal | None = None,
) -> float | None:
    """Read the current comfort-facing indoor temperature in Fahrenheit, or None.

    Back-compat thin wrapper over ``resolve_indoor_temp_with_provenance()`` - unchanged
    behavior for the ~45 existing call sites that only need the value, not provenance.
    """
    return resolve_indoor_temp_with_provenance(
        hass=hass,
        source=source,
        unit=unit,
        indoor_temp_entity=indoor_temp_entity,
        climate_entity=climate_entity,
        in_sleep_window=in_sleep_window,
        sleep_indoor_temp_entity=sleep_indoor_temp_entity,
        companion=companion,
        recal=recal,
    ).value


def plausible_indoor_f(val_f: float | None) -> bool:
    """Whether an indoor reading (internal F) is within the plausible indoor range (``MIN/MAX_PLAUSIBLE_INDOOR_F``),
    the one range every indoor reader applies (the resolver, room steering, the rooms' offset)."""
    return val_f is not None and MIN_PLAUSIBLE_INDOOR_F <= val_f <= MAX_PLAUSIBLE_INDOOR_F


def _check_plausible(val_f: float, source_entity: str) -> float | None:
    """Return val_f if within the plausible indoor range, else log (DEBUG) and return None."""
    if plausible_indoor_f(val_f):
        return val_f
    _LOGGER.debug(
        "Indoor temp %.1f°F from %s is outside plausible range [%.0f, %.0f]°F; treating as unavailable",
        val_f,
        source_entity,
        MIN_PLAUSIBLE_INDOOR_F,
        MAX_PLAUSIBLE_INDOOR_F,
    )
    return None


def sleep_sensor_counts(in_sleep_window: bool, occupancy_mode: str | None) -> bool:
    """Whether the bedroom (sleep-window) sensor is the room's reading right now (Issue #1826).

    ``in_sleep_window`` is the clock's verdict (``_in_sleep_window(now, config)``, resolved by the caller) AND somebody
    sleeps there: on away/vacation nights the band is the setback (``select_comfort_band`` gives away/vacation
    precedence over sleep) and the thermostat is judged against it, so the bedroom sensor (often ~2 F cooler than the
    thermostat's room) must not stand in for the room. Home and guest keep the bedroom sensor at night. The ONE
    predicate behind the resolver's ``in_sleep_window``, the bedroom-sensor listener and its health episode. The
    thermostat-recalibration fallback (#1676) is separate and unaffected.
    """
    return in_sleep_window and not should_defer_to_occupancy_setback(str(occupancy_mode or ""))


def indoor_resolver_kwargs(
    *,
    hass: Any,
    config: dict,
    climate_entity: str,
    unit: str,
    in_sleep_window: bool,
    occupancy_mode: str | None,
    companion: CompanionSensors | None,
    recal: ThermostatRecal | None,
) -> dict[str, Any]:
    """The ONE set of arguments the indoor-temperature resolver is called with (Issues #1194, #1826).

    Shared by the engine (``AutomationEngine._indoor_resolver_kwargs``) and the coordinator
    (``readings.indoor_reading``) so the two can never read different sensors: whether the bedroom sensor
    counts (``sleep_sensor_counts``: not on away/vacation nights; ``in_sleep_window`` is the caller's clock verdict),
    the companion sensor's Off setting (#1230) and the recalibration guard's off setting (#1676) are decided here and
    nowhere else.
    """
    return {
        "hass": hass,
        "source": config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK),
        "unit": unit,
        "indoor_temp_entity": config.get("indoor_temp_entity"),
        "climate_entity": climate_entity,
        "in_sleep_window": sleep_sensor_counts(in_sleep_window, occupancy_mode),
        "sleep_indoor_temp_entity": config.get("sleep_indoor_temp_entity"),
        # Issue #1230 R1b: the shared candidates + 'finer' latch (None headless / when off).
        "companion": (
            None
            if config.get(CONF_THERMOSTAT_COMPANION_SENSOR, DEFAULT_THERMOSTAT_COMPANION_SENSOR) == COMPANION_SENSOR_OFF
            else companion
        ),
        # Issue #1676: while the thermostat recalibrates after a heating shutdown, the room is read from another
        # configured sensor (None headless / when the occupant turned the guard off).
        "recal": (
            recal if config.get(CONF_THERMOSTAT_RECAL_GUARD, DEFAULT_THERMOSTAT_RECAL_GUARD) is not False else None
        ),
    }
