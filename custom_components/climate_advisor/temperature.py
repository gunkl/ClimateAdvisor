"""Temperature unit utilities for Climate Advisor.

All internal temperatures are stored and calculated in Fahrenheit.
This module provides the only conversion boundary used throughout the integration.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, NamedTuple

from .const import (
    ECONOMIZER_TEMP_DELTA,
    TEMP_SOURCE_INPUT_NUMBER,
    UNAVAILABLE_STATES,
    WINDOWS_RECOMMENDED_HYSTERESIS_F,
)
from .swing import swing_tolerance, thermostat_holds_direction
from .time_utils import seconds_since

FAHRENHEIT = "fahrenheit"
CELSIUS = "celsius"

UNIT_SYMBOL: dict[str, str] = {
    FAHRENHEIT: "°F",
    CELSIUS: "°C",
}


# Derived from UNIT_SYMBOL: each unit's symbol ("°F"), bare letter ("F") and key name
# ("FAHRENHEIT"), upper-cased for case-insensitive lookup.
_UNIT_ATTR_ALIASES: dict[str, str] = {
    alias.upper(): key for key, symbol in UNIT_SYMBOL.items() for alias in (symbol, symbol.lstrip("°"), key)
}


def unit_key_from_attr(attr: object) -> str | None:
    """Map an entity's ``temperature_unit`` attribute to FAHRENHEIT/CELSIUS.

    Accepts the symbol ("°F"/"°C"), the bare letter ("F"/"C") and the word
    ("fahrenheit"/"celsius"), case-insensitive and whitespace-tolerant. Returns None for
    None or anything unrecognised — callers decide what an unrecognised value means.
    """
    if attr is None:
        return None
    return _UNIT_ATTR_ALIASES.get(str(attr).strip().upper())


def unit_mismatch(attr: object, configured: str) -> str | None:
    """Return the reported unit key when it is recognised and differs from ``configured``.

    ``attr`` is a raw unit attribute (``unit_of_measurement``/``temperature_unit``). Returns
    FAHRENHEIT/CELSIUS for a recognised unit that differs from ``configured``; None when
    ``attr`` is None, unrecognised (cannot know) or equal to ``configured``.
    """
    reported = unit_key_from_attr(attr)
    if reported is None or reported == configured:
        return None
    return reported


def ha_system_unit(hass: object) -> str | None:
    """Return Home Assistant's system temperature unit as FAHRENHEIT/CELSIUS (Issue #1023).

    None when ``hass.config.units.temperature_unit`` is unreadable or unrecognised.
    """
    return unit_key_from_attr(getattr(getattr(getattr(hass, "config", None), "units", None), "temperature_unit", None))


def to_fahrenheit(value: float, unit: str) -> float:
    """Convert a temperature value to the internal Fahrenheit canonical unit.

    Passthrough for fahrenheit, C→F for celsius.
    Unknown units are treated as fahrenheit (passthrough).

    Raises ValueError if ``value`` is None — every legitimate caller must resolve a
    concrete fallback before calling (Issue #903: a caller that let None reach here
    hit an unguarded ``None * 9.0`` in celsius mode, crashing the entire coordinator
    update cycle with a cryptic ``unsupported operand type(s)`` error instead of a
    clear one).
    """
    if value is None:
        raise ValueError("to_fahrenheit() received None — caller must resolve a fallback before calling")
    if unit == CELSIUS:
        return value * 9.0 / 5.0 + 32.0
    return float(value)


def from_fahrenheit(value: float, unit: str) -> float:
    """Convert a temperature from internal Fahrenheit to the display unit.

    Passthrough for fahrenheit, F→C for celsius.
    Unknown units are treated as fahrenheit (passthrough).

    Raises ValueError if ``value`` is None — see ``to_fahrenheit()``'s docstring.
    """
    if value is None:
        raise ValueError("from_fahrenheit() received None — caller must resolve a fallback before calling")
    if unit == CELSIUS:
        return (value - 32.0) * 5.0 / 9.0
    return float(value)


def read_state_temp_f(state: Any, attr: str, unit: str) -> float | None:
    """Read a numeric temperature attribute off an HA state object, converting it to
    internal Fahrenheit.

    This is the single sanctioned way to read a temperature attribute directly off an
    HA entity state (a climate entity's "temperature"/"current_temperature" attribute,
    etc.) — it pairs the read with the mandatory to_fahrenheit() conversion in one
    place so a future call site cannot silently skip it (Issue #903 found six
    independent call sites across the codebase that had done exactly that, each
    "accidentally correct" in fahrenheit-configured installs and silently or loudly
    wrong only in celsius-configured ones).

    Returns None if the state is missing, the attribute is absent/None, the value
    isn't numeric, or it isn't finite — callers decide the fallback. Thin delegate over
    ``read_attribute_temp_f`` (Issue #1033) so there is one implementation; use that
    function directly when the failure *reason* is needed.
    """
    return read_attribute_temp_f(state, attr, unit)[0]


def read_attribute_temp_f(state: Any, attr: str, unit: str) -> tuple[float | None, str | None]:
    """Read a temperature attribute off an HA state as °F, with the failure reason (Issue #1033).

    Returns ``(value_f, None)`` on success, else ``(None, reason)`` with ``reason`` one of
    ``"entity_missing"`` (state is None), ``"no_reading"`` (attribute absent or None),
    ``"non_numeric"``, ``"non_finite"`` (``nan``/``inf``). Attribute-reading sibling of
    ``read_sensor_state_f``.
    """
    if state is None:
        return None, "entity_missing"
    raw = state.attributes.get(attr)
    if raw is None:
        return None, "no_reading"
    try:
        parsed = float(raw)
    except ValueError, TypeError:
        return None, "non_numeric"
    if not math.isfinite(parsed):
        return None, "non_finite"
    value_f = to_fahrenheit(parsed, unit)
    if not math.isfinite(value_f):
        return None, "non_finite"
    return value_f, None


def first_thermostat_room_f(hass: Any, entities: Iterable[str], unit: str) -> float | None:
    """The first ``current_temperature`` (°F) the thermostats ``entities`` report, in their order; None when none that
    answers has one (Issue #1983: the zone's own reading was the silent thermostat's)."""
    for entity in entities:
        state = hass.states.get(entity)
        if state is None or state.state in ("unavailable", "unknown"):
            continue
        value_f, _reason = read_attribute_temp_f(state, "current_temperature", unit)
        if value_f is not None:
            return value_f
    return None


def stale_check_applies(entity_id: str | None, configured_source: str | None = None) -> bool:
    """Whether the stale rule applies to a temperature/humidity reading (Issues #1032, #1033, #1690).

    The one exemption rule: an ``input_number`` helper legitimately stays unchanged for days, whether it is known by
    its domain or by the source the occupant configured for it (``TEMP_SOURCE_INPUT_NUMBER``). Every other sensor
    goes stale.
    """
    if configured_source == TEMP_SOURCE_INPUT_NUMBER:
        return False
    return not (isinstance(entity_id, str) and entity_id.startswith("input_number."))


def state_last_seen(state: Any) -> datetime | None:
    """When a sensor state was last seen: ``last_reported`` (moves on every report, even an unchanged value; absent on
    older HA), else ``last_updated``. None when neither is a real ``datetime`` (stub environments, no state).

    The one place this rule lives: ``is_sensor_stale``, the per-room demand rule (``room_tracker``) and
    ``setpoint_steering._remote_context`` all use it.
    """
    seen = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    return seen if isinstance(seen, datetime) else None


def is_sensor_stale(state: Any, stale_hours: float, now: datetime) -> bool:
    """True when a sensor state has not been reported for more than ``stale_hours`` (Issues #1032/#1033).

    Age comes from ``last_reported`` (updates on every report even when the value is unchanged;
    absent on older HA) falling back to ``last_updated``. Fails open (returns False, i.e.
    treated as fresh) when neither is a real ``datetime`` or ``now`` is not comparable with it
    (stub environments), so a missing timestamp can never mark a healthy sensor failed.
    """
    return is_timestamp_stale(state_last_seen(state), stale_hours, now)


def is_timestamp_stale(last_seen: Any, stale_hours: float, now: datetime) -> bool:
    """True when ``last_seen`` is more than ``stale_hours`` before ``now`` (exactly ``stale_hours`` is fresh).

    The pure comparison behind ``is_sensor_stale`` and the per-room demand rule (``room_demand.py``). Fails open
    (False, fresh) when ``last_seen`` is not a ``datetime`` or cannot be compared with ``now`` (naive against
    aware); a timestamp in the future is fresh.
    """
    if not isinstance(last_seen, datetime):
        return False
    try:
        return seconds_since(last_seen, now=now) > stale_hours * 3600.0
    except TypeError:
        return False


class EpisodeStep(NamedTuple):
    """Result of ``next_fallback_episode``: what to announce and the state to store."""

    kind: str  # "none" | "fallback" | "changed" | "recovered"
    announced: str | None
    since: datetime | None
    minutes_down: int | None


def next_fallback_episode(
    reason: str | None, announced: str | None, since: datetime | None, now: datetime
) -> EpisodeStep:
    """Pure once-per-episode transition for a sensor failure/recovery announcement (Issue #1033).

    ``reason`` is the current failure reason (None = healthy), ``announced`` the reason last
    announced (None = nothing outstanding), ``since`` when the outstanding episode began.
    ``kind``: ``"none"`` (no change — nothing to announce), ``"fallback"`` (None→reason),
    ``"changed"`` (reason A→B), ``"recovered"`` (reason→None, ``minutes_down`` filled when
    ``since`` is known). The caller owns logging, event emission and storing the returned state.
    Shared by the outdoor (#1032) and indoor (#1033) sensor trackers.
    """
    if reason == announced:
        return EpisodeStep("none", announced, since, None)
    if reason is not None:
        if announced is None:
            return EpisodeStep("fallback", reason, now, None)
        return EpisodeStep("changed", reason, since, None)
    minutes = round(seconds_since(since, now=now) / 60) if since else None
    return EpisodeStep("recovered", None, None, minutes)


def reminder_due(last: datetime | None, now: datetime, interval_s: float) -> bool:
    """Pure reminder/debounce rule: True when nothing was sent yet or ``interval_s`` has elapsed.

    The shared "is it time to (re)send" predicate for the coordinator's owner-alert paths:
    the entity-health daily reminder and the comfort stall alert's 12 h reminder. (The
    blind-fan push debounce still uses its own inline check -- tracked in issue #1058.) The
    caller owns storing ``now`` as the new last-sent time when it acts.
    """
    return last is None or seconds_since(last, now=now) >= interval_s  # Issue #1244: real time across DST


def read_sensor_state_f(state: Any, unit: str) -> tuple[float | None, str | None]:
    """Read a temperature sensor/input_number entity's *state* as internal Fahrenheit (Issue #1032).

    Sibling of ``read_state_temp_f`` (which reads an *attribute*). Single place that parses a
    dedicated-sensor reading so ``ReadingsLive.outdoor_temp`` and the live outdoor-sensor listener
    cannot drift apart again. Returns ``(value_f, None)`` on success, else ``(None, reason)``
    with ``reason`` one of ``"entity_missing"``, ``"unavailable"``, ``"non_numeric"``,
    ``"non_finite"`` — callers own the fallback and the logging.

    ``nan``/``inf`` parse as valid floats, so they are rejected explicitly: otherwise they flow
    into every comparison (all False for nan) and silently disable the windows gate.
    """
    if state is None:
        return None, "entity_missing"
    raw: Any = getattr(state, "state", None)
    if raw in UNAVAILABLE_STATES:
        return None, "unavailable"
    try:
        parsed = float(raw)
    except ValueError, TypeError:
        return None, "non_numeric"
    if not math.isfinite(parsed):
        return None, "non_finite"
    value_f = to_fahrenheit(parsed, unit)
    if not math.isfinite(value_f):
        return None, "non_finite"
    return value_f, None


def display_temp(value_f: float | None, unit: str, ndigits: int = 1) -> float | None:
    """Convert an internal °F *absolute* temperature to a rounded display number (Issue #1049).

    None-safe wrapper over ``from_fahrenheit`` for API/payload boundaries: None stays None.
    """
    if value_f is None:
        return None
    return round(from_fahrenheit(value_f, unit), ndigits)


def display_delta(value_f: float | None, unit: str, ndigits: int = 1) -> float | None:
    """Convert an internal °F *delta or rate* to a rounded display number (scale only, no offset).

    None-safe wrapper over ``convert_delta``; use ``display_temp`` for absolute temperatures.
    """
    if value_f is None:
        return None
    return round(convert_delta(value_f, unit), ndigits)


def _localized_number(value: float, decimals: int, lang: str | None) -> str | None:
    """The locale-formatted number for a non-English ``lang``; None for None/"en" (callers keep the legacy f-string)."""
    if lang is None:
        return None
    from . import i18n  # noqa: PLC0415 - i18n lazily imports this module too

    resolved = i18n.resolve_language(lang)
    if resolved == "en":
        return None
    return i18n.format_number(value, resolved, decimals, grouping=False)


def format_temp(value_fahrenheit: float, unit: str, decimals: int = 0, lang: str | None = None) -> str:
    """Format an internal Fahrenheit temperature for display in the user's unit.

    Examples:
        format_temp(72.0, FAHRENHEIT)     → "72°F"
        format_temp(72.0, CELSIUS)        → "22°C"
        format_temp(72.5, CELSIUS, 1)     → "22.5°C"
        format_temp(85.0, CELSIUS)        → "29°C"

    ``lang`` (Issue #1341): None or English keeps the exact legacy output; any other shipped language uses its
    decimal separator ("22,5°C"), symbol attached, no space.
    """
    display_value = from_fahrenheit(value_fahrenheit, unit)
    symbol = UNIT_SYMBOL.get(unit, "°F")
    localized = _localized_number(display_value, decimals, lang)
    if localized is not None:
        return f"{localized}{symbol}"
    return f"{display_value:.{decimals}f}{symbol}"


def format_temp_delta(delta_fahrenheit: float, unit: str, decimals: int = 0, lang: str | None = None) -> str:
    """Format a temperature *difference* for display in the user's unit.

    Unlike format_temp, this applies scale conversion only (no +32/−32 offset),
    because deltas are scale-only transformations.

    Examples:
        format_temp_delta(10.0, FAHRENHEIT)   → "10°F"
        format_temp_delta(9.0, CELSIUS)       → "5°C"
        format_temp_delta(5.0, CELSIUS)       → "3°C"
        format_temp_delta(0.0, CELSIUS)       → "0°C"

    ``lang`` behaves as in ``format_temp``.
    """
    delta = convert_delta(delta_fahrenheit, unit)
    symbol = UNIT_SYMBOL.get(unit, "°F")
    localized = _localized_number(delta, decimals, lang)
    if localized is not None:
        return f"{localized}{symbol}"
    return f"{delta:.{decimals}f}{symbol}"


def free_cooling_direction_ok(outdoor_temp: float | None, indoor_temp: float | None) -> bool:
    """True if outdoor air is actually cooler than indoor — the precondition for any
    window/fan cooling advice or economizer/nat-vent action. Mirrors the direction
    guard already enforced in automation.py's economizer and nat-vent gates (Issue #327).
    Unknown readings default to True (caller decides whether to act on an unknown).
    """
    return indoor_temp is None or outdoor_temp is None or outdoor_temp < indoor_temp


def outdoor_direction_ok(
    outdoor: float | None,
    indoor: float | None,
    comfort_heat: float,
    comfort_cool: float,
    *,
    heat_margin: float = 0.0,
    cool_margin: float = 0.0,
) -> bool:
    """Stage B of the shared "would outside air help?" rule (Issue #1211): direction.

    Outside air only helps when it moves the house the right way:
      * indoor above the comfort ceiling -> outdoor must be cooler than indoor
        (the existing ``free_cooling_direction_ok``);
      * indoor below the comfort floor   -> outdoor must be warmer than indoor;
      * indoor inside the band           -> nothing to correct, so direction does not veto,
        EXCEPT within ``heat_margin`` above the floor (cooler air would only start the heat) or
        within ``cool_margin`` below the ceiling (warmer air would only start the AC) -- Issue #1276.
        Callers pass the thermostat's own swing tolerance for a side the thermostat holds; the
        default 0 keeps the plain band rule.

    Unknown readings do not veto (same convention as ``free_cooling_direction_ok``): the caller
    decides what to do with an unknown. Used by the live gate and the Next User Action card,
    which have a live outdoor and indoor reading; the forecast-range stage lives in
    ``outdoor_air_helps``.
    """
    if outdoor is None or indoor is None:
        return True
    if indoor > comfort_cool:
        return free_cooling_direction_ok(outdoor, indoor)
    if indoor < comfort_heat:
        return outdoor > indoor
    if outdoor < indoor and indoor < comfort_heat + heat_margin:
        return False
    return not (outdoor > indoor and indoor > comfort_cool - cool_margin)


def outdoor_direction_ok_for_thermostat(
    outdoor: float | None,
    indoor: float | None,
    comfort_heat: float,
    comfort_cool: float,
    *,
    thermostat_mode: str | None,
    swing_heat_f: float | None,
    swing_cool_f: float | None,
) -> bool:
    """``outdoor_direction_ok`` with the thermostat's own swing at a band edge it holds (Issue #1276).

    The ONE place the margin is derived: a side the thermostat holds (``thermostat_holds_direction``) gets the
    learned swing tolerance (``swing_tolerance``), a side it does not hold gets 0. ``coordinator._outdoor_direction_ok``
    (the live Next User Action / windows advice) and the operation timeline's planned-window check
    (``operation_timeline``, Issue #1230 R3a, a planned hour passes the mode the thermostat is expected to hold) both
    call this, so the two can never apply different rules.
    """
    heat_margin = swing_tolerance(swing_heat_f)[0] if thermostat_holds_direction("heat", thermostat_mode) else 0.0
    cool_margin = swing_tolerance(swing_cool_f)[0] if thermostat_holds_direction("cool", thermostat_mode) else 0.0
    return outdoor_direction_ok(
        outdoor, indoor, comfort_heat, comfort_cool, heat_margin=heat_margin, cool_margin=cool_margin
    )


def outdoor_air_helps(
    outdoor_low: float | None,
    outdoor_high: float | None,
    comfort_heat: float,
    comfort_cool: float,
    *,
    low_is_estimated: bool = False,
    was_helping: bool = False,
    delta: float = ECONOMIZER_TEMP_DELTA,
    hysteresis: float = WINDOWS_RECOMMENDED_HYSTERESIS_F,
) -> bool | None:
    """Stage A of the shared "would outside air help?" rule (Issue #1211): forecast range.

    Outside air helps on a day when the outdoor range overlaps the comfort band usefully:

        outdoor_high >= comfort_heat            (it gets warm enough to warm a cold house)
        outdoor_low  <= comfort_cool - delta    (it gets cool enough to cool a warm house)

    ``outdoor_high`` should already be ``max(forecast high, observed so far)`` -- the forecast
    ran 5-10 F low on every recorded flip day. One formula serves mild and warm days; the
    configured comfort values are used (the old warm rule used the DEFAULT ceiling).

    ``was_helping`` applies ``hysteresis`` degrees of slack in the direction that keeps an
    already-recommended day recommended, so a forecast sitting on a threshold does not flip
    every cycle.

    Returns None when a needed reading is missing, or when the low is only an estimate
    (``low_is_estimated``): the caller says nothing / does not recommend. Never invents a value.
    """
    if outdoor_high is None or outdoor_low is None or low_is_estimated:
        return None
    slack = hysteresis if was_helping else 0.0
    return outdoor_high >= comfort_heat - slack and outdoor_low <= comfort_cool - delta + slack


def find_temperature_crossing(
    indoor_curve: list[dict] | None,
    outdoor_curve: list[dict] | None,
    comparator: Callable[[datetime, float, float], bool],
    after: datetime | None = None,
) -> datetime | None:
    """Find the first timestamp where comparator(ts, outdoor_temp, indoor_temp) is True.

    Each curve is a list of {"ts": ISO-8601 string, "temp": float} entries (the shape
    both _build_predicted_indoor_future() and _build_future_forecast_outdoor() in
    coordinator.py already produce). Aligns the two curves by matching ISO timestamps
    — not list position — so an hour present in only one curve is skipped rather than
    silently mismatched against a neighboring hour from the other curve. Curves may
    differ in length, start time, or filtering boundary; alignment is by timestamp
    value only (Issue #528 — replaces the zip()-by-index pairing that produced
    implausible warm-day window-close/reopen times whenever the two curves drifted).

    `ts` is passed to the comparator, not just the two temperatures, because some
    crossing conditions depend on time-of-day (e.g. a sleep-window-aware gate) and
    not on temperature alone.

    `after`, if given, restricts the scan to timestamps strictly after it — lets a
    "first crossing following an earlier crossing" scan reuse this same function.

    Returns None if either curve is empty/None or no crossing is found.
    """
    if not indoor_curve or not outdoor_curve:
        return None

    outdoor_by_ts: dict[datetime, float] = {}
    for entry in outdoor_curve:
        ts_str = entry.get("ts")
        temp = entry.get("temp")
        if ts_str is None or temp is None:
            continue
        try:
            outdoor_by_ts[datetime.fromisoformat(ts_str)] = float(temp)
        except ValueError, TypeError:
            continue

    for entry in indoor_curve:
        ts_str = entry.get("ts")
        indoor_temp = entry.get("temp")
        if ts_str is None or indoor_temp is None:
            continue
        try:
            ts = datetime.fromisoformat(ts_str)
        except ValueError, TypeError:
            continue
        if after is not None and ts <= after:
            continue
        outdoor_temp = outdoor_by_ts.get(ts)
        if outdoor_temp is None:
            continue
        if comparator(ts, outdoor_temp, float(indoor_temp)):
            return ts
    return None


def convert_delta(value_fahrenheit: float, unit: str) -> float:
    """Convert a temperature delta from °F to the display unit (scale only, no offset).

    Unlike convert_temp, this applies scale conversion only — appropriate for
    rates (°F/hr → °C/hr) and differences where the +32/-32 offset does not apply.

    Examples:
        convert_delta(9.0, FAHRENHEIT)  → 9.0
        convert_delta(9.0, CELSIUS)     → 5.0
        convert_delta(0.0, CELSIUS)     → 0.0

    Raises ValueError if ``value_fahrenheit`` is None — see ``to_fahrenheit()``'s
    docstring.
    """
    if value_fahrenheit is None:
        raise ValueError("convert_delta() received None — caller must resolve a fallback before calling")
    if unit == CELSIUS:
        return value_fahrenheit * 5.0 / 9.0
    return float(value_fahrenheit)
