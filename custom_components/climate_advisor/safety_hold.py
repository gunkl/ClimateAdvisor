"""Hold at the safety limit instead of truly off (Issue #1985; shared with #1984's peak-hours Off).

Occupant view: a thermostat set to **Off** while nobody is home is really turned off when another thermostat of the zone
can do the job. When none can, it is not switched off: it is set to heat at the zone's lowest safe temperature (or to
cool at the highest) and sits idle, so the thermostat itself guards the limit even if Wi-Fi or Home Assistant is down.
An open door or window still turns heating off (owner rule 3; the safety minimum does not override it).

**Completely off** is the other kind: the thermostat is really off while nobody is home and Climate Advisor never starts
it, not as a backup and not past a safe temperature. It is held out of every job (``HOLD_FULL_OFF``, a release-limit row
that never releases), and a family only completely-off thermostats can do is taken away from the zone
(``zone_capability.REASON_AWAY_OFF``); nothing is held at the safety limits for it.

Two pieces:

* :class:`SafetyHold` -- which band edges are held at the safety limits and why (``HOLD_AWAY_OFF`` here,
  ``HOLD_PEAK_OFF`` for #1984's high-cost period set to Off, :func:`peak_off_hold`).
  ``select_comfort_band(..., safety_hold=...)`` applies it last
  (:func:`held_edges`, :func:`held_active_edge`); ``None`` is a no-op, so every band is byte-identical without it.
* the #1985 "When away" policy: each thermostat's choice (:func:`away_strategy`), whether Off is in force for the
  occupancy (:func:`off_while`), which thermostats are Off (:func:`away_off_sources`), the families each Off one is
  held out of (:func:`away_off_source_modes`, fed to the router as ``SourceHold(..., HOLD_AWAY_OFF, modes=...)``) and
  the edges to hold (:func:`away_off_hold`).

The safety limits always come from ``setpoint_combinations.safety_limits`` (the occupant's values, else the Vacation
temperatures in force); this module adds no fallback of its own. When a held-out thermostat may start anyway (every
other thermostat is out and the room passed a safety limit) is the router's release-limit row for ``HOLD_AWAY_OFF``
(``source_router.RELEASE_LIMITS``), run by the coordinator's one hold check.

Pure: no Home Assistant state, no clock, no logging.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .source_router import HOLD_AWAY_OFF, HOLD_FULL_OFF, SourceView

__all__ = [
    "AWAY_STRATEGY_FULL_OFF_AWAY_VACATION",
    "AWAY_STRATEGY_FULL_OFF_VACATION",
    "AWAY_STRATEGY_OFF_AWAY_VACATION",
    "AWAY_STRATEGY_OFF_VACATION",
    "AWAY_STRATEGY_OPTIONS",
    "AWAY_STRATEGY_SETBACK",
    "DEFAULT_AWAY_STRATEGY",
    "FAMILY_MODES",
    "HOLD_AWAY_OFF",
    "HOLD_LINKED",
    "HOLD_FULL_OFF",
    "HOLD_PEAK_OFF",
    "SafetyHold",
    "away_off_hold",
    "away_off_source_modes",
    "away_off_sources",
    "away_strategy",
    "full_off_families",
    "full_off_sources",
    "full_off_while",
    "held_active_edge",
    "held_edges",
    "off_while",
    "peak_off_hold",
]

#: Issue #1984: the hold reason of the peak-hours Off (``_peak_off_hold``); reasons are listed in this order.
HOLD_PEAK_OFF = "peak_off"
#: Issue #1986: another linked zone heats or cools, so this one holds at the safe temperature or a little short of its
#: target (``linked_group.py``).
HOLD_LINKED = "linked"
_REASON_ORDER = (HOLD_AWAY_OFF, HOLD_PEAK_OFF, HOLD_LINKED)

#: The "When away" choice of one thermostat (``away_strategy_main`` / ``away_strategy_second``).
AWAY_STRATEGY_SETBACK = "setback"  # Away and Vacation temperatures (today's behaviour, the default)
AWAY_STRATEGY_OFF_VACATION = "off_vacation"  # Away temperatures; Off on vacation
AWAY_STRATEGY_OFF_AWAY_VACATION = "off_away_vacation"  # Off when away or on vacation
# Completely off: never started by Climate Advisor, no safe temperature held (an older version that does not know these
# two reads them as Away temperatures).
AWAY_STRATEGY_FULL_OFF_VACATION = "full_off_vacation"
AWAY_STRATEGY_FULL_OFF_AWAY_VACATION = "full_off_away_vacation"
AWAY_STRATEGY_OPTIONS: tuple[str, ...] = (
    AWAY_STRATEGY_SETBACK,
    AWAY_STRATEGY_OFF_VACATION,
    AWAY_STRATEGY_OFF_AWAY_VACATION,
    AWAY_STRATEGY_FULL_OFF_VACATION,
    AWAY_STRATEGY_FULL_OFF_AWAY_VACATION,
)
DEFAULT_AWAY_STRATEGY = AWAY_STRATEGY_SETBACK

_AWAY = "away"
_VACATION = "vacation"

#: The job modes of each family a hold can keep a thermostat out of.
FAMILY_MODES: dict[str, frozenset[str]] = {"heat": frozenset({"heat"}), "cool": frozenset({"cool"})}


@dataclass(frozen=True)
class SafetyHold:
    """Which band edges are held at the zone's safety limits, and why."""

    heat: bool = False  # the floor is held at the lowest safe temperature
    cool: bool = False  # the ceiling is held at the highest safe temperature
    reasons: tuple[str, ...] = ()  # HOLD_AWAY_OFF / HOLD_PEAK_OFF / HOLD_LINKED, in that order
    back_heat_f: float = 0.0  # Issue #1986: the floor this much lower, never past the lowest safe temperature
    back_cool_f: float = 0.0  # the ceiling this much higher, never past the highest safe temperature

    @property
    def any(self) -> bool:
        """True when at least one edge is held or moved."""
        return self.heat or self.cool or self.back_heat_f > 0 or self.back_cool_f > 0

    @property
    def edges(self) -> str | None:
        """``"heat"`` / ``"cool"`` / ``"both"``, or None when nothing is held (the events and describe_zone word)."""
        if self.heat and self.cool:
            return "both"
        if self.heat:
            return "heat"
        if self.cool:
            return "cool"
        return None

    def merge(self, other: SafetyHold | None) -> SafetyHold:
        """Either hold's edges (OR), the union of the reasons in ``_REASON_ORDER``."""
        if other is None:
            return self
        reasons = set(self.reasons) | set(other.reasons)
        ordered = tuple(r for r in _REASON_ORDER if r in reasons) + tuple(
            sorted(r for r in reasons if r not in _REASON_ORDER)
        )
        return SafetyHold(
            heat=self.heat or other.heat,
            cool=self.cool or other.cool,
            reasons=ordered,
            back_heat_f=max(self.back_heat_f, other.back_heat_f),
            back_cool_f=max(self.back_cool_f, other.back_cool_f),
        )


def peak_off_hold(day_mode: str | None) -> SafetyHold | None:
    """The edge a high-cost period set to Off holds (Issue #1984, part C): on a heating day the floor (heating off down
    to the lowest safe temperature), on a cooling day the ceiling (cooling off up to the highest). Only the day's own
    direction, so the active family stays the day's (no switch to cooling at the highest safe temperature on a
    heating day). None on a day with no heating or cooling direction (as Lower and the bank: nothing changes)."""
    if day_mode == "heat":
        return SafetyHold(heat=True, reasons=(HOLD_PEAK_OFF,))
    if day_mode == "cool":
        return SafetyHold(cool=True, reasons=(HOLD_PEAK_OFF,))
    return None


def merge_holds(holds: Iterable[SafetyHold | None]) -> SafetyHold | None:
    """All ``holds`` merged; None when none holds an edge."""
    out: SafetyHold | None = None
    for hold in holds:
        if hold is None or not hold.any:
            continue
        out = hold if out is None else out.merge(hold)
    return out


def held_edges(
    floor_f: float, ceiling_f: float, hold: SafetyHold | None, limits_f: tuple[float, float]
) -> tuple[float, float]:
    """``(floor, ceiling)`` with the held edges at the safety limits ``limits_f`` = (lowest, highest), °F.

    floor -> min(floor, lowest) when ``hold.heat``; ceiling -> max(ceiling, highest) when ``hold.cool``. A hold never
    makes Climate Advisor heat or cool MORE than the band it replaces. ``None`` (or a hold of nothing): unchanged."""
    floor, ceiling = float(floor_f), float(ceiling_f)
    if hold is None or not hold.any:
        return floor, ceiling
    low, high = float(limits_f[0]), float(limits_f[1])
    if hold.heat:
        floor = min(floor, low)
    elif hold.back_heat_f > 0:
        floor = min(floor, max(low, floor - hold.back_heat_f))
    if hold.cool:
        ceiling = max(ceiling, high)
    elif hold.back_cool_f > 0:
        ceiling = max(ceiling, min(high, ceiling + hold.back_cool_f))
    return floor, ceiling


def held_active_edge(hold: SafetyHold | None, day_mode: str | None, fallback: str) -> str:
    """The edge the single setpoint arms under a hold: the ceiling on a cooling day (``day_mode == "cool"``), else the
    floor, so on a heating or mild day the thermostat already sits in heat at the lowest safe temperature and guards
    it by itself during an outage. Without an edge held at a safe temperature: ``fallback``."""
    if hold is None or not (hold.heat or hold.cool):
        return fallback
    return "ceiling" if day_mode == "cool" else "floor"


def away_strategy(config: Mapping[str, Any], key: str) -> str:
    """The stored "When away" choice under ``key``, normalized (unknown or unset: ``setback``)."""
    raw = config.get(key)
    return raw if isinstance(raw, str) and raw in AWAY_STRATEGY_OPTIONS else DEFAULT_AWAY_STRATEGY


def off_while(strategy: str, occupancy_mode: str) -> bool:
    """Whether ``strategy`` turns the thermostat Off for ``occupancy_mode``: Off on vacation (Vacation only), Off when
    away or on vacation (both), completely off included; never at home or with guests."""
    if occupancy_mode == _VACATION:
        return strategy in (AWAY_STRATEGY_OFF_VACATION, AWAY_STRATEGY_OFF_AWAY_VACATION) or full_off_while(
            strategy, occupancy_mode
        )
    if occupancy_mode == _AWAY:
        return strategy == AWAY_STRATEGY_OFF_AWAY_VACATION or full_off_while(strategy, occupancy_mode)
    return False


def full_off_while(strategy: str, occupancy_mode: str) -> bool:
    """Whether ``strategy`` turns the thermostat completely off for ``occupancy_mode`` (never started)."""
    if occupancy_mode == _VACATION:
        return strategy in (AWAY_STRATEGY_FULL_OFF_VACATION, AWAY_STRATEGY_FULL_OFF_AWAY_VACATION)
    return occupancy_mode == _AWAY and strategy == AWAY_STRATEGY_FULL_OFF_AWAY_VACATION


def full_off_sources(
    config: Mapping[str, Any],
    occupancy_mode: str,
    *,
    main: str,
    second: str | None,
    main_key: str = "away_strategy_main",
    second_key: str = "away_strategy_second",
) -> frozenset[str]:
    """The thermostats set to completely off for ``occupancy_mode`` (a subset of :func:`away_off_sources`)."""
    out: set[str] = set()
    if full_off_while(away_strategy(config, main_key), occupancy_mode):
        out.add(main)
    if second is not None and full_off_while(away_strategy(config, second_key), occupancy_mode):
        out.add(second)
    return frozenset(out)


def full_off_families(full: frozenset[str], views: Mapping[str, SourceView]) -> frozenset[str]:
    """The families the zone loses: those no thermostat outside ``full`` can do (one that reports no modes yet counts
    as able to do both). Empty when nothing is completely off."""
    if not full:
        return frozenset()
    return frozenset(
        f for f in FAMILY_MODES if not any(view.can_do(f) for entity, view in views.items() if entity not in full)
    )


def away_off_sources(
    config: Mapping[str, Any],
    occupancy_mode: str,
    *,
    main: str,
    second: str | None,
    main_key: str = "away_strategy_main",
    second_key: str = "away_strategy_second",
) -> frozenset[str]:
    """The thermostats set to Off for ``occupancy_mode`` (entity ids; ``second`` None: one thermostat)."""
    out: set[str] = set()
    if off_while(away_strategy(config, main_key), occupancy_mode):
        out.add(main)
    if second is not None and off_while(away_strategy(config, second_key), occupancy_mode):
        out.add(second)
    return frozenset(out)


def away_off_excluded(off: frozenset[str], views: Mapping[str, SourceView], family: str) -> frozenset[str]:
    """The Off thermostats kept out of ``family``: all of ``off`` when a thermostat NOT set to Off can do ``family``
    (its reported modes, ``SourceView.can_do``; availability is the backup takeover's business), else none (the Off
    one may then carry ``family``, held at the safety limit)."""
    if any(view.can_do(family) for entity, view in views.items() if entity not in off):
        return frozenset(off)
    return frozenset()


def away_off_source_modes(
    off: frozenset[str], views: Mapping[str, SourceView], full: frozenset[str] = frozenset()
) -> dict[str, frozenset[str] | None]:
    """Each Off thermostat that is held out of at least one family -> the job modes it is held out of (``SourceHold``
    ``modes``): None when it is held out of both families (then of every job); absent when it is held out of none.
    One in ``full`` (completely off) is always held out of every job."""
    out: dict[str, frozenset[str] | None] = {}
    for entity in sorted(off):
        if entity in full:
            out[entity] = None
            continue
        families = [f for f in FAMILY_MODES if entity in away_off_excluded(off, views, f)]
        if not families:
            continue
        out[entity] = None if len(families) == len(FAMILY_MODES) else FAMILY_MODES[families[0]]
    return out


def away_off_hold(
    off: frozenset[str], carriers: Mapping[str, Iterable[str]], full: frozenset[str] = frozenset()
) -> SafetyHold | None:
    """The edges to hold: a family whose every carrier (``carriers[family]``: the thermostats that would run it now,
    holds applied) is set to Off is held at the safety limit. None when no edge is held. One in
    ``full`` (completely off) guards nothing: it is no carrier."""
    off = off - full
    if not off:
        return None
    carriers = {f: tuple(e for e in c if e not in full) for f, c in carriers.items()}
    held = {f: bool(c) and all(e in off for e in c) for f, c in ((f, tuple(carriers.get(f, ()))) for f in FAMILY_MODES)}
    hold = SafetyHold(heat=held["heat"], cool=held["cool"], reasons=(HOLD_AWAY_OFF,))
    return hold if hold.any else None
