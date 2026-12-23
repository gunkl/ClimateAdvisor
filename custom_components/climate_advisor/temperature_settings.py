"""The zone's comfort, away, sleep and vacation temperatures as read and changed while Climate Advisor runs (#1915).

Occupant view: the eight temperatures on Configure > Temperature Setpoints can also be set from Home Assistant
``number`` entities, so an automation (a schedule helper, a workday sensor, a nap time) can change them during the day.
A change is saved like Configure saves it and Climate Advisor plans from it at once, without a reload.

Pure module (no Home Assistant imports, every stored temperature in °F). The rules shared by the entity and the
coordinator live here:

* ``setting_f`` is what the entity shows, in °F: the stored value, else the Settings default; a vacation temperature
  left blank is the one in force (the Away temperature -/+ 3 °F, ``setpoint_combinations.vacation_edges``).
* ``stored_f`` turns a value written in the zone's unit into the °F to store. Writing back the value already shown
  keeps the stored °F exactly (the options form's no-drift rule, Issue #1347), so a °C zone never drifts by rounding.
* ``refusal`` names the only values that are refused: outside the 40-95 °F sanity range, or a heating temperature at
  or above the cooling temperature of the same pair. Everything else is saved; the softer findings
  (``setpoint_combination_findings``) are logged, as the options form warns about them and saves on a resubmit.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

from .const import (
    CONF_SAFETY_COOL,
    CONF_SAFETY_HEAT,
    CONF_SLEEP_COOL,
    CONF_SLEEP_HEAT,
    CONF_VACATION_COOL,
    CONF_VACATION_HEAT,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    DEFAULT_SLEEP_COOL,
    DEFAULT_SLEEP_HEAT,
)
from .setpoint_combinations import (
    COMPARE_EPSILON_F,
    SETPOINT_SANITY_MAX_F,
    SETPOINT_SANITY_MIN_F,
    vacation_edges,
)
from .temperature import CELSIUS, FAHRENHEIT, UNIT_SYMBOL, from_fahrenheit, to_fahrenheit

_LOGGER = logging.getLogger(__name__)

# The eight settings, in the order the options form shows them (each is also the entity's unique-id suffix).
TEMPERATURE_SETTING_KEYS: tuple[str, ...] = (
    "comfort_heat",
    "comfort_cool",
    "setback_heat",
    "setback_cool",
    CONF_SLEEP_HEAT,
    CONF_SLEEP_COOL,
    CONF_VACATION_HEAT,
    CONF_VACATION_COOL,
)
VACATION_KEYS: frozenset[str] = frozenset({CONF_VACATION_HEAT, CONF_VACATION_COOL})
# Issue #1983: the optional lowest / highest safe temperatures. Saved on the same page and applied live like the
# temperatures above, but with no number entity (owner decision: no new entities); blank = not set.
SAFETY_KEYS: tuple[str, ...] = (CONF_SAFETY_HEAT, CONF_SAFETY_COOL)
# The settings that are optional: missing from a saved entry means cleared.
_OPTIONAL_KEYS: frozenset[str] = VACATION_KEYS | frozenset(SAFETY_KEYS)

# Each setting's (heat, cool) pair: the heating temperature must stay below the cooling one of the same pair.
PAIRS: dict[str, tuple[str, str]] = {
    key: pair
    for pair in (
        ("comfort_heat", "comfort_cool"),
        ("setback_heat", "setback_cool"),
        (CONF_SLEEP_HEAT, CONF_SLEEP_COOL),
        (CONF_VACATION_HEAT, CONF_VACATION_COOL),
    )
    for key in pair
}

DEFAULTS_F: dict[str, float] = {
    "comfort_heat": float(DEFAULT_COMFORT_HEAT),
    "comfort_cool": float(DEFAULT_COMFORT_COOL),
    "setback_heat": float(DEFAULT_SETBACK_HEAT),
    "setback_cool": float(DEFAULT_SETBACK_COOL),
    CONF_SLEEP_HEAT: float(DEFAULT_SLEEP_HEAT),
    CONF_SLEEP_COOL: float(DEFAULT_SLEEP_COOL),
}

# A written value this close to the one shown (in the zone's unit) is the shown value: the stored °F is kept. Half of
# the 0.1 °C a dashboard shows, so copying the displayed value back never rewrites 70 °F as 69.98 °F.
NO_DRIFT_TOLERANCE = 0.05

REFUSE_OUT_OF_RANGE = "temperature_setting_out_of_range"
REFUSE_HEAT_NOT_BELOW_COOL = "temperature_setting_heat_not_below_cool"


def _num(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None


def usable_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """A zone's settings as it runs with them: a number that is not finite is left out at any depth, and a required
    temperature saved without a usable value is its default. The one place a saved entry becomes a running config."""
    out: dict[str, Any] = _finite(config)
    for key, default in DEFAULTS_F.items():
        if key in config and _num(config[key]) is None:
            _LOGGER.warning("Temperature setting %s has no usable value (%r): using %s °F", key, config[key], default)
            out[key] = default
    return out


def finite_settings(data: Mapping[str, Any], saved: Mapping[str, Any]) -> dict[str, Any]:
    """``data`` ready to save over ``saved``: a number that is not finite is refused, and the saved value stays."""
    out: dict[str, Any] = _finite(data)
    return out | {k: saved[k] for k in data if k not in out and k in saved and not _not_finite(saved[k])}


def _finite(node: Any) -> Any:
    if isinstance(node, Mapping):
        return {k: _finite(v) for k, v in node.items() if not _not_finite(v)}
    if isinstance(node, (list, tuple)):
        return type(node)(_finite(v) for v in node if not _not_finite(v))
    return node


def _not_finite(value: Any) -> bool:
    return isinstance(value, float) and not math.isfinite(value)


def setting_f(config: Mapping[str, Any], key: str) -> float:
    """The temperature in force for ``key`` in °F: the stored value, else the default (blank vacation: Away -/+ 3)."""
    if key in VACATION_KEYS:
        heat, cool = vacation_edges(dict(config))
        return heat if key == CONF_VACATION_HEAT else cool
    stored = _num(config.get(key))
    return stored if stored is not None else DEFAULTS_F[key]


def shown(value_f: float, unit: str) -> float:
    """``value_f`` in the zone's unit as the entity shows it (two decimals: 70 °F is 21.11 °C)."""
    return round(from_fahrenheit(value_f, unit) if unit == CELSIUS else float(value_f), 2)


def stored_f(written: float, config: Mapping[str, Any], key: str, unit: str) -> float:
    """The °F to store for ``written`` (in the zone's unit). The value already shown keeps the °F in force exactly."""
    current = setting_f(config, key)
    if abs(float(written) - shown(current, unit)) < NO_DRIFT_TOLERANCE:
        return current
    return round(to_fahrenheit(float(written), unit), 2)


def _fmt(value_f: float, unit: str) -> str:
    return f"{shown(value_f, unit):g} {UNIT_SYMBOL[CELSIUS if unit == CELSIUS else FAHRENHEIT]}"


def refusal(key: str, value_f: float, config: Mapping[str, Any], unit: str) -> tuple[str, dict[str, str]] | None:
    """``(reason, placeholders)`` when ``value_f`` for ``key`` cannot be saved, else None.

    Refused only: not a number inside the sanity range every setpoint field shares, or heat at or above cool in the
    same pair (the other side read as in force, a blank vacation side included). Placeholders are in the zone's unit.
    """
    if not (SETPOINT_SANITY_MIN_F - COMPARE_EPSILON_F <= value_f <= SETPOINT_SANITY_MAX_F + COMPARE_EPSILON_F):
        return REFUSE_OUT_OF_RANGE, {
            "value": _fmt(value_f, unit),
            "minimum": _fmt(SETPOINT_SANITY_MIN_F, unit),
            "maximum": _fmt(SETPOINT_SANITY_MAX_F, unit),
        }
    heat_key, cool_key = PAIRS[key]
    heat = value_f if key == heat_key else setting_f(config, heat_key)
    cool = value_f if key == cool_key else setting_f(config, cool_key)
    if heat > cool - COMPARE_EPSILON_F:
        return REFUSE_HEAT_NOT_BELOW_COOL, {"heat": _fmt(heat, unit), "cool": _fmt(cool, unit)}
    return None


def changes(config: Mapping[str, Any], data: Mapping[str, Any]) -> dict[str, tuple[float | None, float | None]]:
    """``{key: (before, after)}`` for the temperature settings ``data`` (a saved entry) changes in ``config``.

    A required setting missing from ``data`` is not a change (the zone keeps its value); a vacation temperature missing
    from ``data`` was cleared in Configure (blank again: Away -/+ 3 °F), and so was a missing safe temperature (Issue
    #1983: not set again).
    """
    out: dict[str, tuple[float | None, float | None]] = {}
    for key in (*TEMPERATURE_SETTING_KEYS, *SAFETY_KEYS):
        new = _num(data.get(key))
        old = _num(config.get(key))
        if new is None and key not in _OPTIONAL_KEYS:
            continue
        if new != old:
            out[key] = (old, new)
    return out
