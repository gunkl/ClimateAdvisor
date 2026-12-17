"""Mechanical ventilation (ERV / HRV) as an input (Issue #1914, part A).

Occupant view: in a house with a heat-recovery or energy-recovery ventilator, Climate Advisor learns how fast the house
gains or loses heat while the ventilator runs (heat recovery) and while it brings outdoor air in around its core
(bypass / fresh-air mode), keeps those hours out of the closed-house rate, and forecasts with them. Climate Advisor
never commands the ventilator: the home's own automations do; it only reads the entities named in the zone's settings.

Pure helpers, no Home Assistant calls of their own: the coordinator hands them a state getter, the config and the
chart_log rows, so the readings, the chart columns, the learning and the forecast all share one rule.

Owner-approved names: settings ``ventilation_entity`` / ``ventilation_outdoor_air_entity`` /
``ventilation_level_entity``; chart_log columns ``vent_on`` (heat-recovery fraction) and ``vent_bypass``
(outdoor-air fraction), each 0..1.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_LEVEL_ENTITY,
    CONF_VENTILATION_OUTDOOR_AIR_ENTITY,
    OBS_TYPE_VENT_BYPASS_DECAY,
    OBS_TYPE_VENT_MECH_DECAY,
)

KIND_RECOVERY = "recovery"  # the ventilator runs through its core (heat recovery)
KIND_OUTDOOR_AIR = "outdoor_air"  # bypass / fresh-air mode: outdoor air without recovery

# The usual daily pattern of heat recovery (forecast): the last VENT_PATTERN_DAYS days of the chart log, by local
# hour of day. A day's hour "ran" when its rows' mean recovery fraction is at least VENT_PATTERN_RUN_SHARE; the hour
# is expected to run when it ran on at least VENT_PATTERN_RUN_SHARE of the days that have readings for it, and only
# once at least VENT_PATTERN_MIN_DAYS days have readings (a single day is not a habit).
VENT_PATTERN_DAYS = 14
VENT_PATTERN_MIN_DAYS = 3
VENT_PATTERN_RUN_SHARE = 0.5

_ON_STATE = "on"

# After the ventilator stops (either mode) the house is still settling for this long: those rows are neither a
# closed-house stretch nor a ventilated one (the issue's measured one-hour tail; cf. the fan's 120 minutes).
VENT_SETTLE_MINUTES = 60

# (observation type, kind, the observation's ``hvac_mode`` tag, learned rate): the live trigger loop, the chart_log
# fits and the learning commit read this one table, so the two modes cannot drift apart.
MECH_VENT_TYPES: tuple[tuple[str, str, str, str], ...] = (
    (OBS_TYPE_VENT_MECH_DECAY, KIND_RECOVERY, "vent_mech", "k_vent_mech"),
    (OBS_TYPE_VENT_BYPASS_DECAY, KIND_OUTDOOR_AIR, "vent_bypass", "k_vent_bypass"),
)
MECH_VENT_MODES: tuple[str, ...] = tuple(m for _t, _k, m, _f in MECH_VENT_TYPES)


def ventilation_configured(config: Mapping[str, Any] | None) -> bool:
    """True when the zone names a ventilator or an outdoor-air entity (a level alone says nothing)."""
    if not isinstance(config, Mapping):
        return False
    return any(
        isinstance(config.get(key), str) and bool(config.get(key))
        for key in (CONF_VENTILATION_ENTITY, CONF_VENTILATION_OUTDOOR_AIR_ENTITY)
    )


def _state_value(state: Any) -> str | None:
    if state is None:
        return None
    value = getattr(state, "state", state)
    return str(value).strip().lower() if value is not None else None


def _is_on(state: Any) -> bool:
    """Only "on" counts: off, unknown, unavailable or a missing entity read as not running."""
    return _state_value(state) == _ON_STATE


def level_scale(state: Any) -> float | None:
    """A level entity's reading as a 0..1 share (0-100 clamped), or None when it cannot be read."""
    raw = _state_value(state)
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if value != value or value in (float("inf"), float("-inf")):  # NaN / infinite
        return None
    return min(max(value, 0.0), 100.0) / 100.0


def ventilation_fractions(get_state: Callable[[str], Any], config: Mapping[str, Any] | None) -> tuple[float, float]:
    """``(heat_recovery, outdoor_air)``, each 0..1, from the zone's ventilation entities now.

    Heat recovery: the ventilator entity is on and the outdoor-air entity is not. Outdoor air: the outdoor-air entity
    is on (it counts with no ventilator entity set). Both are scaled by the level entity's reading / 100 when one is
    set and readable, else 1. Unknown, unavailable or missing entities read as 0. Never raises.
    """
    cfg = config if isinstance(config, Mapping) else {}
    vent_id = cfg.get(CONF_VENTILATION_ENTITY)
    oa_id = cfg.get(CONF_VENTILATION_OUTDOOR_AIR_ENTITY)
    level_id = cfg.get(CONF_VENTILATION_LEVEL_ENTITY)

    def _read(entity_id: Any) -> Any:
        if not isinstance(entity_id, str) or not entity_id:
            return None
        try:
            return get_state(entity_id)
        except Exception:  # noqa: BLE001 - a reading never breaks the cycle
            return None

    oa_on = _is_on(_read(oa_id))
    vent_on = _is_on(_read(vent_id))
    if not oa_on and not vent_on:
        return 0.0, 0.0
    scale = level_scale(_read(level_id)) if level_id else None
    if scale is None:
        scale = 1.0
    recovery = scale if vent_on and not oa_on else 0.0
    outdoor_air = scale if oa_on else 0.0
    return recovery, outdoor_air


def row_fractions(row: Mapping[str, Any]) -> tuple[float, float]:
    """A chart_log row's ``(vent_on, vent_bypass)``; a row without them (older, or no ventilator) reads 0, 0."""

    def _num(key: str) -> float:
        v = row.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return 0.0
        return min(max(float(v), 0.0), 1.0)

    return _num("vent_on"), _num("vent_bypass")


def _row_time(row: Mapping[str, Any]) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(row.get("ts", "")))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def hour_start(ts: datetime) -> datetime:
    """The start of the hour ``ts`` falls in (local, as given)."""
    return ts.replace(minute=0, second=0, microsecond=0)


def span_hours(spans: Iterable[tuple[datetime, datetime]]) -> frozenset[datetime]:
    """The local hour starts any of the ``(start, end)`` periods overlaps (an hour touched only at its edge is not)."""
    out: set[datetime] = set()
    for start, end in spans:
        a, b = dt_util.as_local(start), dt_util.as_local(end)
        h = hour_start(a)
        while h < b:
            out.add(h)
            h += timedelta(hours=1)
    return frozenset(out)


def usual_recovery_hours(rows: Iterable[Mapping[str, Any]], now: datetime) -> frozenset[int]:
    """The local hours of day the ventilator usually runs in heat recovery, from the chart log's ``vent_on``.

    Only rows carrying ``vent_on`` count (rows from before the column, or written with no ventilator, are unknown,
    not "off"). No saved state: recomputed from the last ``VENT_PATTERN_DAYS`` days each time.
    """
    start = now - timedelta(days=VENT_PATTERN_DAYS)
    per_day_hour: dict[tuple[Any, int], list[float]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or "vent_on" not in row:
            continue
        ts = _row_time(row)
        if ts is None or ts < start or ts > now:
            continue
        local = dt_util.as_local(ts)
        per_day_hour.setdefault((local.date(), local.hour), []).append(row_fractions(row)[0])
    days_with: dict[int, int] = {}
    days_ran: dict[int, int] = {}
    for (_day, hour), values in per_day_hour.items():
        days_with[hour] = days_with.get(hour, 0) + 1
        if sum(values) / len(values) >= VENT_PATTERN_RUN_SHARE:
            days_ran[hour] = days_ran.get(hour, 0) + 1
    return frozenset(
        hour
        for hour, n in days_with.items()
        if n >= VENT_PATTERN_MIN_DAYS and days_ran.get(hour, 0) / n >= VENT_PATTERN_RUN_SHARE
    )


@dataclass(frozen=True)
class VentilationForecast:
    """What the forecast assumes about the ventilator, hour by hour (immutable: built on the event loop, read in the
    executor).

    ``recovery_hours``: the usual local hours of day of heat recovery. ``outdoor_air_hours``: the local hour starts
    expected in outdoor-air mode (``span_hours`` of ``planned_ventilation_hours``). ``current_hour`` and the two live
    shares: the hour now follows the live state (``ventilation_fractions``), never the usual pattern.
    """

    recovery_hours: frozenset[int] = frozenset()
    outdoor_air_hours: frozenset[datetime] = frozenset()
    current_hour: datetime | None = None
    live_recovery: float = 0.0
    live_outdoor_air: float = 0.0

    def shares_at(self, start: datetime) -> tuple[float, float]:
        """(heat-recovery share, outdoor-air share), each 0..1, for the hour starting at ``start`` (any time in it).

        Outdoor air and heat recovery never overlap (``vent_on`` is recovery only). A planned outdoor-air hour is a
        full hour of outdoor air (the hour now keeps its live share when outdoor air already runs); the hour now
        otherwise follows the live state; a later hour of the usual recovery pattern is a full hour of recovery.
        """
        h = hour_start(start)
        is_now = self.current_hour is not None and h == self.current_hour
        if h in self.outdoor_air_hours:
            live = float(self.live_outdoor_air) if is_now else 0.0
            return 0.0, live if live > 0.0 else 1.0
        if is_now:
            return float(self.live_recovery), float(self.live_outdoor_air)
        return (1.0 if h.hour in self.recovery_hours else 0.0), 0.0

    def kind_at(self, start: datetime) -> str | None:
        """``KIND_OUTDOOR_AIR`` / ``KIND_RECOVERY`` / None for the hour starting at ``start`` (from ``shares_at``)."""
        recovery, outdoor_air = self.shares_at(start)
        if outdoor_air > 0.0:
            return KIND_OUTDOOR_AIR
        return KIND_RECOVERY if recovery > 0.0 else None
