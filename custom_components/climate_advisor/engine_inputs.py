"""The coordinator-owned facts the automation engine's decisions read, passed in at the decision (Issue #1443).

Occupant view: the decisions Climate Advisor makes for the house (may a window-open fan session start, the
nat-vent soft start, the time-of-use Away bank) act on the forecast, today's observed outdoor peak and the active
TOU window the coordinator holds at the moment it asks, never on a copy that one path forgot to refresh.

Ownership rule (owner's choice, "number 2"): the coordinator is the single owner and the engine holds no copy.
Single facts are VALUES PASSED IN at the decision call:

* The coordinator computes ``EngineFacts`` (a frozen snapshot: the 2-hour forecast peak, today's outdoor peak and
  sample count, the Away/Vacation TOU window) with ``coordinator.engine_facts(now)`` and hands it to the engine call
  it makes (``decide(coordinator, ...)`` -> ``engine.decision_facts(facts)``). The engine reads it for that call
  only; nothing is stored on the engine and a snapshot is never reused across calls (it expires after
  ``FACTS_MAX_AGE``).
* The pure decisions get the single values as arguments, as before: ``decide_nat_vent_start_veto(forecast_peak_2h=)``
  (Issue #1138) and the soft-start peak/sample count (Issue #540). The engine never sees the forecast list.

Accessors that stay, each because an argument is not practical (listed in the plan's "Owner decisions"):

* ``facts source`` fallback: an engine-internal timer (grace expiry re-check, override confirmation, the fan
  min-runtime cycle, ...) or a read-only reader (API, sensors) has no coordinator call frame to pass facts in, so
  the engine asks its source to BUILD a fresh frozen snapshot at that moment (``build_facts(now)``).
* the learned thermal model (``thermal_model()``, then ``_control_model_provider``): a whole model, read by many
  decision helpers.

``StaticEngineInputs`` is the source for a bare engine (the headless engine-only harness, unit tests): the caller
that built the engine owns its fields.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from homeassistant.util import dt as dt_util

from .feels_like import dew_point_f

# A passed-in snapshot is for ONE decision: older than this (a timer that fires later inside the context that
# captured it, a long await) it is not used, and a fresh one is built instead.
FACTS_MAX_AGE = timedelta(seconds=60)


@dataclass(frozen=True)
class TouAvWindow:
    """The active Away/Vacation time-of-use window (Issue #899): band expansion, schedule id, precondition target.

    ``TOU_AV_INACTIVE`` outside a window (0.0 / None / None), exactly the engine's former defaults.
    """

    expansion_f: float = 0.0
    schedule_id: str | None = None
    precondition_target: float | None = None


TOU_AV_INACTIVE = TouAvWindow()


def _parse_forecast_dt(dt_str: str | None) -> datetime | None:
    """Parse an ISO 8601 forecast datetime string; return None on failure."""
    if not dt_str:
        return None
    try:
        return dt_util.parse_datetime(dt_str)
    except Exception:  # noqa: BLE001
        return None


def forecast_peak_next_2h(hourly: list[dict] | None, now: datetime) -> float | None:
    """Highest hourly-forecast temperature in the next 2 hours, or None (Issue #1138).

    The shell half of the forecast-peak start guard: clock and datetime parsing live here, the comparison lives in
    ``nat_vent_gate.decide_nat_vent_start_veto``. Moved verbatim from ``AutomationEngine._forecast_peak_next_2h``.
    """
    hourly = hourly or []
    if not hourly:
        return None
    now_dt = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    temps = [
        h["temperature"]
        for h in hourly
        if h.get("temperature") is not None
        and (parsed := _parse_forecast_dt(h.get("datetime"))) is not None
        and now_dt
        < (parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC))
        <= now_dt + timedelta(hours=2)
    ]
    return max(temps) if temps else None


def forecast_high_next_24h(hourly: list[dict] | None, now: datetime) -> float | None:
    """The highest hourly-forecast temperature over ``(now, now + 24 h]``, or None (Issue #1872).

    None unless the hourly forecast reaches at least 12 hours ahead: a short or missing forecast cannot say "no
    cooling today", so the start guards that block on it abstain. (The day classification's highs are carried
    separately, ``EngineFacts.day_high_max``, and may only permit a start.)
    """
    now_dt = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    points: list[tuple[datetime, float]] = []
    for h in hourly or []:
        temp = h.get("temperature")
        parsed = _parse_forecast_dt(h.get("datetime"))
        if not isinstance(temp, (int, float)) or isinstance(temp, bool) or parsed is None:
            continue
        at = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        if now_dt < at <= now_dt + timedelta(hours=24):
            points.append((at, float(temp)))
    if points and max(at for at, _ in points) >= now_dt + timedelta(hours=12):
        return max(t for _, t in points)
    return None


def day_high_max(day_highs: tuple[float | None, ...]) -> float | None:
    """The higher of the day classification's today/tomorrow forecast highs, or None (Issue #1872)."""
    highs = [float(h) for h in day_highs if isinstance(h, (int, float)) and not isinstance(h, bool)]
    return max(highs) if highs else None


@dataclass(frozen=True)
class EngineFacts:
    """The single coordinator-owned facts one decision reads, frozen at ``as_of`` (Issue #1443)."""

    as_of: datetime
    forecast_peak_2h: float | None = None  # hourly-forecast peak over (as_of, as_of + 2 h], #1138
    forecast_high_24h: float | None = (
        None  # hourly-forecast high over the next 24 h (None = not enough forecast), #1872
    )
    day_high_max: float | None = (
        None  # the day classification's today/tomorrow high (a cooling-need permit only), #1872
    )
    outdoor_today_peak: float | None = None  # today's observed outdoor peak so far, #540
    outdoor_today_sample_count: int = 0
    tou_av: TouAvWindow = TOU_AV_INACTIVE  # the active Away/Vacation TOU window, #899
    # Issue #1690 (#1507 H0): the filtered dew points (humidity_facts: same-device pairing, glitch / freshness / unit
    # checks, 15-minute median) and the names of the humid latches that are on. None / empty = unknown = today's
    # behaviour. No decision reads them yet (the #1507 wave-2/3 rules will).
    indoor_dew_point_f: float | None = None
    outdoor_dew_point_f: float | None = None
    humid_latches: frozenset[str] = frozenset()
    # The humidity source each dew point came from (entity id or "<entity>#<attribute>"), for display, None = none.
    indoor_dew_point_source: str | None = None
    outdoor_dew_point_source: str | None = None

    def fresh_for(self, now: datetime) -> bool:
        """True when this snapshot was built for a decision at ``now`` (within ``FACTS_MAX_AGE``)."""
        try:
            return abs(now - self.as_of) <= FACTS_MAX_AGE
        except TypeError:  # naive vs aware: not the same clock
            return False


def build_engine_facts(
    now: datetime,
    *,
    hourly_forecast: list[dict] | None,
    outdoor_history: list[tuple[str, float]] | None,
    tou_av: TouAvWindow | None,
    outdoor_today: tuple[float | None, int] | None = None,
    indoor_dew_point_f: float | None = None,
    outdoor_dew_point_f: float | None = None,
    humid_latches: frozenset[str] | None = None,
    indoor_dew_point_source: str | None = None,
    outdoor_dew_point_source: str | None = None,
    day_highs: tuple[float | None, ...] = (),
) -> EngineFacts:
    """The one place a snapshot is computed (the coordinator's ``engine_facts`` and a bare engine's source).

    ``outdoor_today`` (peak, sample count) replaces the values derived from ``outdoor_history`` when the caller holds
    them directly (``StaticEngineInputs``).
    """
    if outdoor_today is not None:
        peak, count = outdoor_today
    else:
        temps = [t for _, t in (outdoor_history or [])]
        peak, count = (max(temps) if temps else None), len(temps)
    return EngineFacts(
        as_of=now,
        forecast_peak_2h=forecast_peak_next_2h(hourly_forecast, now),
        forecast_high_24h=forecast_high_next_24h(hourly_forecast, now),
        day_high_max=day_high_max(day_highs),
        outdoor_today_peak=peak,
        outdoor_today_sample_count=count,
        tou_av=tou_av if isinstance(tou_av, TouAvWindow) else TOU_AV_INACTIVE,
        indoor_dew_point_f=indoor_dew_point_f,
        outdoor_dew_point_f=outdoor_dew_point_f,
        humid_latches=frozenset(humid_latches or ()),
        indoor_dew_point_source=indoor_dew_point_source,
        outdoor_dew_point_source=outdoor_dew_point_source,
    )


class EngineInputs(Protocol):
    """The engine's facts source: builds a frozen snapshot on request, plus the thermal-model accessor."""

    def build_facts(self, now: datetime) -> EngineFacts:
        """A fresh frozen snapshot for a decision at ``now`` (only where no snapshot was passed in)."""

    def thermal_model(self) -> dict:
        """The learned thermal model (``learning.get_thermal_model()``'s last answer); ``{}`` when none."""


@dataclass
class StaticEngineInputs:
    """Source for a bare engine (no coordinator): the caller that built the engine owns these fields.

    Issue #1690: ``humidity`` / ``outdoor_humidity`` (%) with ``indoor_f`` / ``outdoor_f`` give the dew-point facts
    through the one ``feels_like.dew_point_f`` (the caller owns the readings, so no glitch or freshness filter
    applies); ``humid_latches`` is handed through as given.
    """

    thermal: dict = field(default_factory=dict)
    hourly_forecast: list[dict] = field(default_factory=list)
    today_peak: float | None = None
    today_sample_count: int = 0
    tou_av: TouAvWindow = TOU_AV_INACTIVE
    indoor_f: float | None = None
    humidity: float | None = None
    outdoor_f: float | None = None
    outdoor_humidity: float | None = None
    humid_latches: frozenset[str] = frozenset()
    day_highs: tuple[float | None, ...] = ()  # Issue #1872: the day's forecast highs (today, tomorrow)

    def build_facts(self, now: datetime) -> EngineFacts:
        return build_engine_facts(
            now,
            hourly_forecast=self.hourly_forecast,
            outdoor_history=None,
            tou_av=self.tou_av,
            outdoor_today=(self.today_peak, self.today_sample_count),
            indoor_dew_point_f=dew_point_f(self.indoor_f, self.humidity),
            outdoor_dew_point_f=dew_point_f(self.outdoor_f, self.outdoor_humidity),
            humid_latches=self.humid_latches,
            day_highs=self.day_highs,
        )

    def thermal_model(self) -> dict:
        return self.thermal or {}


class _EmptyEngineInputs:
    """The immutable 'nothing known' source (an engine built via ``object.__new__`` in tests)."""

    __slots__ = ()

    def build_facts(self, now: datetime) -> EngineFacts:
        return EngineFacts(as_of=now)

    def thermal_model(self) -> dict:
        return {}


EMPTY_ENGINE_INPUTS = _EmptyEngineInputs()


class CoordinatorEngineInputs:
    """Production source: asks the coordinator to compute a snapshot (no copy, no setters, no live per-fact reads).

    ``build_facts`` delegates to ``coordinator.engine_facts(now)``, the same builder the coordinator uses for the
    snapshots it passes in itself; ``thermal_model`` is the model accessor (the coordinator's ``_thermal_model``).
    """

    __slots__ = ("_coordinator",)

    def __init__(self, coordinator: Any) -> None:
        self._coordinator = coordinator

    def build_facts(self, now: datetime) -> EngineFacts:
        builder = getattr(self._coordinator, "engine_facts", None)
        return builder(now) if callable(builder) else EngineFacts(as_of=now)

    def thermal_model(self) -> dict:
        return getattr(self._coordinator, "_thermal_model", None) or {}

    def today_record(self) -> Any:
        """The coordinator's live DailyRecord (Issue #1474: replaced each day, so never held by the engine)."""
        return getattr(self._coordinator, "_today_record", None)


# --------------------------------------------------------------------------- passing the facts in (the call sites)
def _facts_scope(coordinator: Any, method: Any, at: datetime) -> contextlib.AbstractContextManager[Any]:
    """The engine's ``decision_facts`` scope holding the coordinator's snapshot for ``at`` (a no-op scope when either
    side is not a real one, e.g. a test stub: the engine then builds its facts from its own source, as before)."""
    engine = getattr(method, "__self__", None)
    if engine is None:
        engine = getattr(coordinator, "automation_engine", None)
    builder = getattr(coordinator, "engine_facts", None)
    scope = getattr(engine, "decision_facts", None)
    facts = builder(at) if callable(builder) else None
    if not isinstance(facts, EngineFacts) or not callable(scope):
        return contextlib.nullcontext()
    ctx: contextlib.AbstractContextManager[Any] = scope(facts)
    return ctx


async def decide(coordinator: Any, method: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
    """Await an engine decision method with ``coordinator``'s facts passed in, computed when the call starts.

    Every call from outside automation.py into an engine method that reaches a coordinator-owned fact goes through
    this (or ``decide_sync``); ``tests/test_engine_state_ownership_static.py`` enforces it.
    """
    with _facts_scope(coordinator, method, dt_util.now()):
        return await method(*args, **kwargs)


def decide_sync(
    coordinator: Any, method: Callable[..., Any], *args: Any, facts_at: datetime | None = None, **kwargs: Any
) -> Any:
    """Call a synchronous engine decision method with ``coordinator``'s facts passed in (as of ``facts_at``)."""
    with _facts_scope(coordinator, method, facts_at if facts_at is not None else dt_util.now()):
        return method(*args, **kwargs)
