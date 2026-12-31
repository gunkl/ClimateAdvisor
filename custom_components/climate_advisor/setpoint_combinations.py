"""Setpoint combination checks and the vacation band resolver (Issue #1347).

Owner direction (2026-11-06): no hard limits on the values an occupant can enter beyond physical
sanity bounds. Instead the setpoints page WARNS when a combination would make the system switch
back and forth (heat and AC taking turns) or settle somewhere that does not make sense, and a
second identical submit saves it anyway (the #1144 two-pass pattern in ``config_flow.py``).

Pure module: no Home Assistant imports, every temperature internal Fahrenheit. The config flow
converts the submitted display values to °F, reads the thermostat's capabilities and limits, and
calls :func:`setpoint_combination_findings`.

Issue #1983 adds the zone's optional lowest / highest safe temperatures: :func:`safety_limits` is the one resolver
(blank = the Vacation temperatures in force), :func:`clamp_to_safety` keeps a band inside the limits the occupant set,
:func:`safety_limit_errors` names the two combinations the page refuses, and the findings warn about the rest.

Two band thresholds:

* **Inverted (heat at or above cool) - proven.** Tier-A generated-day harness (real production engine,
  ToyHouse, three seeds x two day types, 2026-11-06): heat<->cool switched 8-40 times a day (72/72
  equal: 8-10 on a warm day) against 0-3 for a normal 68/74 band.
* **Narrow (gap under ``MIN_HEAT_COOL_GAP_F`` = 4 °F) - owner decision, 2026-11-06.** Because it only
  warns, it is deliberately conservative. The harness ToyHouse models no equipment overshoot, so its
  result (extra flips only under a 1 °F gap) is NOT the basis. The basis is: below 3 °F the engine's own
  selector already loses interior switching (``comfort_family_decision.effective_margin()`` returns None
  under ``3 x COMFORT_MIN_USABLE_MARGIN_F``); thermostats commonly enforce 2-3 °F between heat and cool
  in auto mode (3 °F a common default); real compressors/furnaces overshoot and the learned swing
  defaults to 1.5 °F. 4 °F sits one degree above all of these. A test pins it above the engine's limit.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .const import (
    CONF_SAFETY_COOL,
    CONF_SAFETY_HEAT,
    CONF_VACATION_COOL,
    CONF_VACATION_HEAT,
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    VACATION_SETBACK_EXTRA,
)

# Physical sanity bounds for every setpoint field (°F). The only hard limit left on the setpoints
# page; the °C bounds are derived from these in config_flow.setpoint_slider_ranges().
SETPOINT_SANITY_MIN_F = 40.0
SETPOINT_SANITY_MAX_F = 95.0

# Warn when heat sits less than this far below cool in any band (see docstring; owner decision 2026-11-06).
MIN_HEAT_COOL_GAP_F = 4.0

# Vacation heat below this risks frozen pipes on a long trip (a safety advisory, not a thrash rule).
VACATION_FREEZE_ADVISORY_F = 45.0

# Comparisons tolerate this much so a °C value round-tripped through °F (18.5 °C = 65.3 °F) never
# reads as "warmer than" its own rounded display (Issue #1049 history).
COMPARE_EPSILON_F = 0.05

# Warning keys (config.error.* / options.error.* in strings.json). Every text ends with
# "Submit again to keep this." because HA renders these in the errors slot.
WARN_BAND_INVERTED = "setpoint_band_inverted_warning"
WARN_BAND_NARROW = "setpoint_band_narrow_warning"
WARN_OUTSIDE_THERMOSTAT = "setpoint_outside_thermostat_warning"
WARN_AWAY_HEAT_ABOVE_HOME = "away_heat_above_home_warning"
WARN_AWAY_COOL_BELOW_HOME = "away_cool_below_home_warning"
WARN_SLEEP_HEAT_BELOW_AWAY = "sleep_heat_below_away_warning"
WARN_SLEEP_COOL_ABOVE_AWAY = "sleep_cool_above_away_warning"
WARN_VACATION_HEAT_ABOVE_AWAY = "vacation_heat_above_away_warning"
WARN_VACATION_COOL_BELOW_AWAY = "vacation_cool_below_away_warning"
WARN_VACATION_FREEZE = "vacation_freeze_warning"
# Issue #1983: the lowest / highest safe temperatures.
WARN_SAFETY_HEAT_ABOVE_HEAT = "safety_heat_above_heat_warning"
WARN_SAFETY_COOL_BELOW_COOL = "safety_cool_below_cool_warning"
WARN_SAFETY_HEAT_FREEZE = "safety_heat_freeze_warning"
# Issue #1985: a thermostat set to Off while nobody is home with a safe temperature blank: the held edge then uses the
# Vacation temperature in force (``safety_limits``), which saves less than a lower (higher) safe temperature would.
WARN_AWAY_OFF_SAFETY_HEAT_BLANK = "away_off_safety_heat_blank_warning"
WARN_AWAY_OFF_SAFETY_COOL_BLANK = "away_off_safety_cool_blank_warning"
# The "When away" choices that turn a thermostat Off (``safety_hold.AWAY_STRATEGY_OFF_*``; a test keeps them equal).
AWAY_OFF_STRATEGIES: tuple[str, ...] = ("off_vacation", "off_away_vacation")
# Completely off (``AWAY_STRATEGY_FULL_OFF_*``): no safe temperature is held, so its own warning names the risk.
AWAY_FULL_OFF_STRATEGIES: tuple[str, ...] = ("full_off_vacation", "full_off_away_vacation")
WARN_AWAY_FULL_OFF = "away_full_off_warning"
# Off, restarts past a safe temperature (``AWAY_STRATEGY_RESTART_*``): it needs Home Assistant and Wi-Fi to restart.
AWAY_RESTART_STRATEGIES: tuple[str, ...] = ("off_restart_vacation", "off_restart_away_vacation")
WARN_AWAY_RESTART = "away_restart_warning"
AWAY_STRATEGY_FIELDS: tuple[str, ...] = ("away_strategy_main", "away_strategy_second")

# Issue #1983: hard errors (they block saving). A lowest safe temperature at or above a cooling temperature in force
# (or a highest safe temperature at or below a heating one) would make the safety clamp lift the heating edge past the
# cooling edge of the same band.
ERROR_SAFETY_HEAT_NOT_BELOW_COOL = "safety_heat_not_below_cool"
ERROR_SAFETY_COOL_NOT_ABOVE_HEAT = "safety_cool_not_above_heat"

# Most severe first: when one field has several findings, the first in this list is shown.
WARNING_PRIORITY: tuple[str, ...] = (
    WARN_BAND_INVERTED,
    WARN_BAND_NARROW,
    WARN_OUTSIDE_THERMOSTAT,
    WARN_AWAY_HEAT_ABOVE_HOME,
    WARN_AWAY_COOL_BELOW_HOME,
    WARN_SLEEP_HEAT_BELOW_AWAY,
    WARN_SLEEP_COOL_ABOVE_AWAY,
    WARN_VACATION_HEAT_ABOVE_AWAY,
    WARN_VACATION_COOL_BELOW_AWAY,
    WARN_VACATION_FREEZE,
    WARN_SAFETY_HEAT_FREEZE,
    WARN_SAFETY_HEAT_ABOVE_HEAT,
    WARN_SAFETY_COOL_BELOW_COOL,
    WARN_AWAY_OFF_SAFETY_HEAT_BLANK,
    WARN_AWAY_OFF_SAFETY_COOL_BLANK,
)

SETPOINT_FIELDS: tuple[str, ...] = (
    "comfort_heat",
    "comfort_cool",
    "setback_heat",
    "setback_cool",
    "sleep_heat",
    "sleep_cool",
    CONF_VACATION_HEAT,
    CONF_VACATION_COOL,
)
# Issue #1983: the two optional safety limits, checked on the same page but outside the band rules above.
SAFETY_FIELDS: tuple[str, ...] = (CONF_SAFETY_HEAT, CONF_SAFETY_COOL)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None


def vacation_edges(config: Mapping[str, Any]) -> tuple[float, float]:
    """The vacation ``(heat, cool)`` setpoints in °F — the ONE place they are derived.

    The optional ``vacation_heat``/``vacation_cool`` when set, otherwise the away setpoint ∓
    ``VACATION_SETBACK_EXTRA`` (pre-#1347 behaviour, unchanged). Each side falls back on its own.
    Used by ``comfort_band.select_comfort_band()``, ``scheduler`` TOU vacation phase and the chart.
    """
    heat = _num(config.get(CONF_VACATION_HEAT))
    cool = _num(config.get(CONF_VACATION_COOL))
    if heat is None:
        heat = float(config.get("setback_heat", DEFAULT_SETBACK_HEAT)) - VACATION_SETBACK_EXTRA
    if cool is None:
        cool = float(config.get("setback_cool", DEFAULT_SETBACK_COOL)) + VACATION_SETBACK_EXTRA
    return heat, cool


@dataclass(frozen=True)
class SafetyLimits:
    """The zone's lowest and highest safe temperatures in force, °F (Issue #1983).

    ``low_f`` / ``high_f``: the occupant's value when set, else the Vacation heating / cooling temperature in force
    (owner decision 2026-12-22; ``vacation_edges``, so Away -/+ 3 °F when Vacation is blank too). ``low_set`` /
    ``high_set`` are True only when the occupant set that side: the band clamp acts only then, while a backup or hold
    that needs a limit uses the value in force either way.
    """

    low_f: float
    high_f: float
    low_set: bool
    high_set: bool


def _limit_num(value: Any) -> float | None:
    """A stored safety limit (°F), or None when not set. Only a real number counts (never a bool or an object)."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    return _num(value)


def _set_limits(config: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """The lowest / highest safe temperatures the occupant set (°F), None for a side left blank."""
    return _limit_num(config.get(CONF_SAFETY_HEAT)), _limit_num(config.get(CONF_SAFETY_COOL))


def safety_limits(config: Mapping[str, Any]) -> SafetyLimits:
    """The lowest / highest safe temperatures in force (°F) -- the ONE place they are derived (Issue #1983).

    Every reader (the band clamp here, the backup takeover's safety limit, a hold at the safety minimum) calls this and
    adds no fallback of its own. Each side falls back on its own.
    """
    low, high = _set_limits(config)
    vac_heat, vac_cool = vacation_edges(config)
    return SafetyLimits(
        low_f=low if low is not None else vac_heat,
        high_f=high if high is not None else vac_cool,
        low_set=low is not None,
        high_set=high is not None,
    )


def clamp_to_safety(floor_f: float, ceiling_f: float, config: Mapping[str, Any]) -> tuple[float, float]:
    """``(floor, ceiling)`` kept inside the safe range the occupant SET (Issue #1983); unchanged for an unset side.

    floor = max(floor, low) when the lowest safe temperature is set; ceiling = min(ceiling, high) when the highest is.
    The page refuses a limit that crosses a temperature of the other side; for a band built elsewhere (an overnight
    pre-cool ceiling) that still meets it, the safety edge wins and the other edge moves to it, so the band is never
    inverted.
    """
    low, high = _set_limits(config)
    floor, ceiling = float(floor_f), float(ceiling_f)
    if low is not None and floor < low:
        floor = low
        if ceiling < floor:
            ceiling = floor
    if high is not None and ceiling > high:
        ceiling = high
        if floor > ceiling:
            floor = ceiling
    return floor, ceiling


def _heat_temperatures_in_force(values_f: Mapping[str, Any]) -> list[float]:
    """The comfort, away, sleep and vacation heating temperatures in force among ``values_f`` (°F)."""
    out = [v for k in ("comfort_heat", "setback_heat", "sleep_heat") if (v := _num(values_f.get(k))) is not None]
    if (vh := _num(values_f.get(CONF_VACATION_HEAT))) is not None:
        out.append(vh)
    elif (ah := _num(values_f.get("setback_heat"))) is not None:
        out.append(ah - VACATION_SETBACK_EXTRA)
    return out


def _cool_temperatures_in_force(values_f: Mapping[str, Any]) -> list[float]:
    """The comfort, away, sleep and vacation cooling temperatures in force among ``values_f`` (°F)."""
    out = [v for k in ("comfort_cool", "setback_cool", "sleep_cool") if (v := _num(values_f.get(k))) is not None]
    if (vc := _num(values_f.get(CONF_VACATION_COOL))) is not None:
        out.append(vc)
    elif (ac := _num(values_f.get("setback_cool"))) is not None:
        out.append(ac + VACATION_SETBACK_EXTRA)
    return out


def safety_limit_errors(values_f: Mapping[str, Any]) -> dict[str, str]:
    """``{field: error_key}`` for safety limits that cannot be saved (Issue #1983); empty when none.

    Refused: the lowest safe temperature at or above any cooling temperature in force (the highest safe one included),
    and the mirror for the highest safe temperature. ``values_f`` is the submitted page in °F.
    """
    eps = COMPARE_EPSILON_F
    low = _num(values_f.get(CONF_SAFETY_HEAT))
    high = _num(values_f.get(CONF_SAFETY_COOL))
    out: dict[str, str] = {}
    cools = _cool_temperatures_in_force(values_f) + ([high] if high is not None else [])
    heats = _heat_temperatures_in_force(values_f) + ([low] if low is not None else [])
    if low is not None and cools and low > min(cools) - eps:
        out[CONF_SAFETY_HEAT] = ERROR_SAFETY_HEAT_NOT_BELOW_COOL
    if high is not None and heats and high < max(heats) + eps and CONF_SAFETY_HEAT not in out:
        out[CONF_SAFETY_COOL] = ERROR_SAFETY_COOL_NOT_ABOVE_HEAT
    return out


def setpoint_combination_findings(
    values_f: dict[str, Any],
    *,
    supports_heat: bool | None = None,
    supports_cool: bool | None = None,
    thermostat_min_f: float | None = None,
    thermostat_max_f: float | None = None,
) -> dict[str, str]:
    """Return ``{field: warning_key}`` for risky setpoint combinations; empty when all is coherent.

    ``values_f`` holds the setpoints in °F (missing keys are skipped; a missing vacation key means
    "derived from away"). ``supports_heat``/``supports_cool`` come from the thermostat; ``None``
    (unknown, e.g. entity unavailable) is treated as supported. The heat/cool band rules run only for
    a two-mode system — a heat-only or cool-only thermostat cannot flip between them. Heat-side
    ordering rules are skipped on a known cool-only system and cool-side rules on a known heat-only
    one. Warnings are keyed on the field the occupant would change; one per field, most severe first.
    """
    eps = COMPARE_EPSILON_F
    can_heat = supports_heat is not False
    can_cool = supports_cool is not False
    found: dict[str, list[str]] = {}

    def add(field: str, key: str) -> None:
        found.setdefault(field, []).append(key)

    v = {k: _num(values_f.get(k)) for k in SETPOINT_FIELDS}
    ch, cc = v["comfort_heat"], v["comfort_cool"]
    ah, ac = v["setback_heat"], v["setback_cool"]
    sh, sc = v["sleep_heat"], v["sleep_cool"]
    vh_set, vc_set = v[CONF_VACATION_HEAT], v[CONF_VACATION_COOL]
    vh = vh_set if vh_set is not None else (ah - VACATION_SETBACK_EXTRA if ah is not None else None)
    vc = vc_set if vc_set is not None else (ac + VACATION_SETBACK_EXTRA if ac is not None else None)

    # 1. Heat at or above cool, or too close, in each band (two-mode systems only).
    if can_heat and can_cool:
        bands = [("comfort_heat", ch, cc), ("setback_heat", ah, ac), ("sleep_heat", sh, sc)]
        if vh_set is not None or vc_set is not None:
            vac_field = CONF_VACATION_HEAT if vh_set is not None else CONF_VACATION_COOL
            bands.append((vac_field, vh, vc))
        for field, heat, cool in bands:
            if heat is None or cool is None:
                continue
            gap = cool - heat
            if gap <= eps:
                add(field, WARN_BAND_INVERTED)
            elif gap < MIN_HEAT_COOL_GAP_F - eps:
                add(field, WARN_BAND_NARROW)

    # 2. Outside what the thermostat accepts: it would hold a different temperature than commanded.
    safety = {k: _num(values_f.get(k)) for k in SAFETY_FIELDS}
    for field, value in (*v.items(), *safety.items()):
        if value is None:
            continue
        if (thermostat_min_f is not None and value < thermostat_min_f - eps) or (
            thermostat_max_f is not None and value > thermostat_max_f + eps
        ):
            add(field, WARN_OUTSIDE_THERMOSTAT)

    # 3. Ordering that makes the settled state incoherent (heat side, then the cool mirror).
    if can_heat:
        if ah is not None and ch is not None and ah > ch + eps:
            add("setback_heat", WARN_AWAY_HEAT_ABOVE_HOME)
        if sh is not None and ah is not None and ah > sh + eps:
            add("sleep_heat", WARN_SLEEP_HEAT_BELOW_AWAY)
        if vh_set is not None and ah is not None and vh_set > ah + eps:
            add(CONF_VACATION_HEAT, WARN_VACATION_HEAT_ABOVE_AWAY)
        if vh is not None and vh < VACATION_FREEZE_ADVISORY_F - eps:
            add(CONF_VACATION_HEAT if vh_set is not None else "setback_heat", WARN_VACATION_FREEZE)
    if can_cool:
        if ac is not None and cc is not None and ac < cc - eps:
            add("setback_cool", WARN_AWAY_COOL_BELOW_HOME)
        if sc is not None and ac is not None and ac < sc - eps:
            add("sleep_cool", WARN_SLEEP_COOL_ABOVE_AWAY)
        if vc_set is not None and ac is not None and vc_set < ac - eps:
            add(CONF_VACATION_COOL, WARN_VACATION_COOL_BELOW_AWAY)

    # 4. Issue #1983: a safety limit that overrides a temperature set on this page (Climate Advisor then holds the
    # safety value instead), and a lowest safe temperature low enough for pipes to freeze.
    low, high = safety[CONF_SAFETY_HEAT], safety[CONF_SAFETY_COOL]
    if can_heat and low is not None:
        heats = _heat_temperatures_in_force(values_f)
        if heats and low > min(heats) + eps:
            add(CONF_SAFETY_HEAT, WARN_SAFETY_HEAT_ABOVE_HEAT)
        if low < VACATION_FREEZE_ADVISORY_F - eps:
            add(CONF_SAFETY_HEAT, WARN_SAFETY_HEAT_FREEZE)
    if can_cool and high is not None:
        cools = _cool_temperatures_in_force(values_f)
        if cools and high < max(cools) - eps:
            add(CONF_SAFETY_COOL, WARN_SAFETY_COOL_BELOW_COOL)

    # 5. Issue #1985: a thermostat set to Off while nobody is home with a safe temperature blank.
    for field, key in away_off_blank_limit_warnings(values_f).items():
        add(field, key)

    return {field: min(keys, key=WARNING_PRIORITY.index) for field, keys in found.items()}


def away_off_chosen(values: Mapping[str, Any]) -> bool:
    """Issue #1985: whether a "When away" choice (``away_strategy_main`` / ``away_strategy_second``) is an Off that uses
    the safe temperatures (completely off does not)."""
    return any(values.get(key) in (*AWAY_OFF_STRATEGIES, *AWAY_RESTART_STRATEGIES) for key in AWAY_STRATEGY_FIELDS)


def away_full_off_warnings(values: Mapping[str, Any]) -> dict[str, str]:
    """Issue #1985: ``{strategy field: warning}`` for each thermostat that is really off while nobody is home:
    completely off (with nothing else running the pipes can freeze in winter, the house can overheat in summer), or
    restarted by Home Assistant past a safe temperature (nothing protects the house while it or Wi-Fi is down). Never
    blocks."""
    out = {k: WARN_AWAY_FULL_OFF for k in AWAY_STRATEGY_FIELDS if values.get(k) in AWAY_FULL_OFF_STRATEGIES}
    out.update({k: WARN_AWAY_RESTART for k in AWAY_STRATEGY_FIELDS if values.get(k) in AWAY_RESTART_STRATEGIES})
    return out


def away_off_blank_limit_warnings(values: Mapping[str, Any]) -> dict[str, str]:
    """Issue #1985: ``{safety field: warning}`` for each blank safe temperature while a thermostat is set to Off when
    nobody is home. Never blocks: the held edge then uses the Vacation temperature in force (``safety_limits``)."""
    if not away_off_chosen(values):
        return {}
    out: dict[str, str] = {}
    if _num(values.get(CONF_SAFETY_HEAT)) is None:
        out[CONF_SAFETY_HEAT] = WARN_AWAY_OFF_SAFETY_HEAT_BLANK
    if _num(values.get(CONF_SAFETY_COOL)) is None:
        out[CONF_SAFETY_COOL] = WARN_AWAY_OFF_SAFETY_COOL_BLANK
    return out


# Issue #1514: the band each heat/cool finding is keyed on, as the runtime log names it.
BAND_LABELS: dict[str, str] = {
    "comfort_heat": "home",
    "setback_heat": "away",
    "sleep_heat": "sleep",
    CONF_VACATION_HEAT: "vacation",
    CONF_VACATION_COOL: "vacation",
}


def narrow_band_findings(
    values_f: dict[str, Any], *, supports_heat: bool | None = None, supports_cool: bool | None = None
) -> dict[str, str]:
    """The bands setup warns are narrow or inverted, ``{heat field: warning key}`` (Issue #1514).

    Exactly setup's rule (:func:`setpoint_combination_findings`), filtered to the two band warnings; they rank first in
    ``WARNING_PRIORITY``, so another warning on the same field never hides them. Outcomes that follow from such a band
    are expected (owner ruling 2026-11-10): the runtime log names the gap as their cause, and P8 excuses them.
    """
    found = setpoint_combination_findings(values_f, supports_heat=supports_heat, supports_cool=supports_cool)
    return {f: k for f, k in found.items() if k in (WARN_BAND_INVERTED, WARN_BAND_NARROW)}
