"""The sun the house models feel: its real height for the home's location and date (Issue #2134).

Occupant view: the indoor forecast used one fixed sun, 08:00 to 18:00 and as strong in December as in June. In a home
with much sunny glass a short winter day now warms the forecast room less than a long summer one. Where the real sun
describes the home no better, the fixed curve stays (replayed on two homes, it helped one by 5 % and the other not).

How it fits the models: a model's sun term is ``s * sun(t - phase)``, with the strength ``s`` and the lag ``phase``
(hours) learned per home. Everything that steps a model hands it the local clock hour of the step's end. With the home's
location known that hour is a ``SunHour``: still the clock hour (a float), carrying the sunlight of the hours before it,
so the lag can be looked up. A plain float gives the old fixed curve.

Clouds: a home may name a sensor that lists the coming hours of sunlight (``sunlight_forecast.py``). Each hour's value
is kept as its share of a clear sky (``set_sunlight``); a third sun, the forecast one, is the real sun times that share.

Every nightly fit learns the home with each sun and keeps the one that describes it best (``fit_best``). Which sun a
stored model uses is recorded with its fit (``fit["sun"]``) and every step obeys it (``for_model``), so an update never
pairs old learned values with a new curve.

Pure: no Home Assistant import, no I/O, and nothing leaves the process. The location is the installation's own (Home
Assistant has one), held here like Home Assistant holds its time zone; a worker process gets it with its job.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

#: ``fit[SUN_KEY]`` of a model learned with the real sun; absent = the fixed curve.
SUN_KEY = "sun"
SUN_REAL = "real"
SUN_FORECAST = "forecast"
#: ``fit[SHARE_KEY]`` of a model learned with the sunlight forecast: the usual share of a clear sky, for hours without.
SHARE_KEY = "sun_share"
#: The longest lag a model can learn (the upper bound of ``phase``), and the spacing of the sunlight carried for it.
MAX_LAG_H = 5
_LAG_STEPS_PER_H = 4
_LAG_STEP_S = 3600.0 / _LAG_STEPS_PER_H
_LAG_POINTS = MAX_LAG_H * _LAG_STEPS_PER_H + 1
#: Sunlight below this share of a high summer sun warms no room measurably.
FAINT_SUN = 0.02
#: Fewer sunny 15-minute steps than this in the history teach nothing about the sun (about a day's worth).
MIN_SUNNY_STEPS = 40
#: The sunlight forecast is tried once this many sunny 15-minute steps have a value (about a week).
MIN_FORECAST_STEPS = 200
#: Sunlight (W/m2) on level ground with ``clear_sky`` 1.0, and the lowest sun whose cloudiness can be told.
_CLEAR_W = 1000.0
_LOW_SUN = 0.15
_SOURCE_GONE_H = 48
_JOB = "job"

_home: tuple[float, float] | None = None
#: Per zone that has a source: the hour (epoch / 3600) -> its share of a clear sky. ``_shares`` is all of them together
#: (the zones of one home share the sky).
_by_owner: dict[str, dict[int, float]] = {}
_shares: dict[int, float] = {}


# ------------------------------------------------------------------------------------------------- the home's location
def set_home(latitude: Any, longitude: Any) -> bool:
    """Take over the home's location; True when it changed. Anything that is not a place on Earth, and 0 / 0 (Home
    Assistant's value before a location is set), means unknown: the models keep the fixed curve."""
    global _home
    place: tuple[float, float] | None = None
    if all(isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) for v in (latitude, longitude)):
        lat, lon = float(latitude), float(longitude)
        if abs(lat) <= 90.0 and abs(lon) <= 180.0 and (lat, lon) != (0.0, 0.0):
            place = (lat, lon)
    changed = place != _home
    _home = place
    return changed


def home_known() -> bool:
    return _home is not None


def encode_home(rows: Sequence[Any] = ()) -> dict[str, Any] | None:
    """The sun for a worker job's payload (``take_home`` takes it over there); None = no location.

    ``rows``: the zone's chart rows. Their recorded sunlight goes along while the zone still has a source: the newest
    value is less than ``_SOURCE_GONE_H`` older than the newest row."""
    if _home is None:
        return None
    hours: dict[int, float] = {}
    last = 0
    for row in rows:
        try:
            last = max(last, hour := int(datetime.fromisoformat(str(row["ts"])).timestamp() // 3600))
            if row.get("sunlight") is not None:
                hours[hour] = float(row["sunlight"])
        except AttributeError, KeyError, TypeError, ValueError:
            continue
    alive = bool(hours) and last - max(hours) < _SOURCE_GONE_H
    return {"at": list(_home), "sunlight": [[h, v] for h, v in hours.items()] if alive else []}


def take_home(raw: Any) -> None:
    """The worker's side of ``encode_home``: a payload without a location means the fixed curve.

    Without worker processes a job runs inside Home Assistant itself: the zones' own sunlight stays, and the job's
    recorded hours are added to it."""
    at = raw.get("at") if isinstance(raw, Mapping) else None
    if not isinstance(raw, Mapping) or not isinstance(at, list | tuple) or len(at) != 2:
        set_home(None, None)
        return
    set_home(at[0], at[1])
    set_sunlight(_JOB, {int(h): float(v) for h, v in raw.get("sunlight") or ()})


# ------------------------------------------------------------------------------------------------ the sunlight forecast
def set_sunlight(owner: str, watts: Mapping[int, float]) -> None:
    """Take over a zone's sunlight, W/m2 on level ground per hour (epoch / 3600), as shares of a clear sky.

    An hour with the sun too low to tell is left out: the model then uses the home's usual share."""
    shares: dict[int, float] = {}
    if _home is not None:
        for hour, value in watts.items():
            clear = sum(_clear_sky_at(hour * 3600.0 + 450.0 + 900.0 * k, _home) for k in range(4)) / 4.0
            if clear >= _LOW_SUN:
                shares[hour] = min(1.2, max(0.0, value / (_CLEAR_W * clear)))
    if shares:
        _merge({**_by_owner, owner: shares})
    else:
        drop_sunlight(owner)


def drop_sunlight(owner: str) -> None:
    """The zone has no sunlight source (any more)."""
    _merge({k: v for k, v in _by_owner.items() if k != owner})


def _merge(by_owner: dict[str, dict[int, float]]) -> None:
    # whole new dicts, so a model stepping in another thread never sees half of them; a zone's own values win
    global _by_owner, _shares
    merged: dict[int, float] = {}
    for owner in sorted(by_owner, key=lambda o: o != _JOB):
        merged.update(by_owner[owner])
    _by_owner, _shares = by_owner, merged


def sky_share(start: float, end: float) -> float | None:
    """How sunny the time between two epochs is expected to be, as a share of a clear sky (None = not known)."""
    if _home is None or not _shares:
        return None
    clear = seen = 0.0
    for hour in range(int(start // 3600), int(end // 3600) + 1):
        if hour in _shares:
            c = _clear_sky_at(hour * 3600.0 + 1800.0, _home)
            clear, seen = clear + c, seen + c * _shares[hour]
    return seen / clear if clear > 0.0 else None


def day_length(noon: datetime) -> tuple[datetime, datetime] | None:
    """Sunrise and sunset around ``noon`` (its local date's midday) to the minute, None in a polar day or night."""
    if _home is None:
        return None
    mid = noon.timestamp()

    def crossing(step: int) -> datetime | None:
        # the upper edge of the sun at the horizon, bent light included: its centre 0.833 degrees below
        up = [elevation(mid + step * 60.0 * k, *_home) > -0.833 for k in range(0, 13 * 60)]
        if not up[0] or all(up):
            return None
        return datetime.fromtimestamp(mid + step * 60.0 * up.index(False), noon.tzinfo)

    rise, fall = crossing(-1), crossing(1)
    return (rise, fall) if rise is not None and fall is not None else None


# ---------------------------------------------------------------------------------------------------- the sun itself
def elevation(epoch: float, latitude: float, longitude: float) -> float:
    """The sun's height above the horizon in degrees (NOAA's low-accuracy formula, within about half a degree)."""
    days = epoch / 86400.0
    minutes = (days % 1.0) * 1440.0
    year = datetime.fromtimestamp(epoch, UTC).timetuple().tm_yday - 1 + minutes / 1440.0
    b = 2.0 * math.pi * year / 365.0
    equation = 229.18 * (
        0.000075
        + 0.001868 * math.cos(b)
        - 0.032077 * math.sin(b)
        - 0.014615 * math.cos(2 * b)
        - 0.040849 * math.sin(2 * b)
    )
    declination = (
        0.006918
        - 0.399912 * math.cos(b)
        + 0.070257 * math.sin(b)
        - 0.006758 * math.cos(2 * b)
        + 0.000907 * math.sin(2 * b)
        - 0.002697 * math.cos(3 * b)
        + 0.00148 * math.sin(3 * b)
    )
    angle = math.radians((minutes + equation + 4.0 * longitude) / 4.0 - 180.0)
    lat = math.radians(latitude)
    s = math.sin(lat) * math.sin(declination) + math.cos(lat) * math.cos(declination) * math.cos(angle)
    return math.degrees(math.asin(max(-1.0, min(1.0, s))))


def clear_sky(height: float) -> float:
    """Sunlight on the ground under a clear sky, about 1.0 with the sun high: a low sun shines through more air."""
    if height <= 0.0:
        return 0.0
    s = math.sin(math.radians(height))
    air_mass = 1.0 / (s + 0.50572 * (height + 6.07995) ** -1.6364)
    return float(0.7 ** (air_mass**0.678) * (s + 0.1) / 0.77)


@lru_cache(maxsize=8192)
def _clear_sky_at(epoch: float, home: tuple[float, float]) -> float:
    return clear_sky(elevation(epoch, *home))


# ---------------------------------------------------------------------------------------------- the hour a model steps
class SunHour(float):
    """The local clock hour at the end of a step, carrying the sunlight of the ``MAX_LAG_H`` hours up to it
    (``light``: every 15 minutes, newest first). ``float(hour)`` drops the sunlight: the fixed curve."""

    __slots__ = ("epoch", "light", "shares")
    epoch: float
    light: tuple[float, ...]
    #: each point's share of a clear sky (None = not known); empty without a sunlight source
    shares: tuple[float | None, ...]

    def __new__(
        cls, hour: float, epoch: float, light: tuple[float, ...], shares: tuple[float | None, ...] = ()
    ) -> SunHour:
        self = super().__new__(cls, hour)
        self.epoch = epoch
        self.light = light
        self.shares = shares
        return self


def _light_before(epoch: float, home: tuple[float, float]) -> tuple[float, ...]:
    return tuple(_clear_sky_at(epoch - k * _LAG_STEP_S, home) for k in range(_LAG_POINTS))


def _sun_hour(hour: float, epoch: float, home: tuple[float, float]) -> SunHour:
    shares: tuple[float | None, ...] = ()
    if _shares:
        shares = tuple(_shares.get(int((epoch - k * _LAG_STEP_S) // 3600)) for k in range(_LAG_POINTS))
    return SunHour(hour, epoch, _light_before(epoch, home), shares)


def with_sun(hour: float, ts: datetime) -> float:
    """``hour`` (the local clock hour of ``ts``) with the real sunlight up to ``ts``; unchanged without a location."""
    if _home is None:
        return hour
    epoch = ts.timestamp()
    return _sun_hour(hour, epoch, _home)


def later(hour: float, hours: float) -> float:
    """The clock hour ``hours`` after ``hour``, with its own sunlight when ``hour`` carries any."""
    at = (float(hour) + hours) % 24.0
    if not isinstance(hour, SunHour) or _home is None:
        return at
    epoch = hour.epoch + hours * 3600.0
    return _sun_hour(at, epoch, _home)


def sun_term(hour: float, phase: float) -> float:
    """The sun a model feels at ``hour`` with its learned lag: the sunlight ``phase`` hours earlier, 0..about 1."""
    if isinstance(hour, SunHour):
        x = min(max(phase, 0.0), float(MAX_LAG_H)) * _LAG_STEPS_PER_H
        i = min(int(x), _LAG_POINTS - 2)
        f = x - i
        return hour.light[i] * (1.0 - f) + hour.light[i + 1] * f
    e = hour - phase
    return math.sin((e - 8.0) * 0.3141592653589793) if 8.0 <= e < 18.0 else 0.0


def sun_terms(hours: Sequence[float], phase: float) -> list[float]:
    return [sun_term(h, phase) for h in hours]


def sunny_steps(hours: Sequence[float]) -> int:
    """How many of ``hours`` had sun worth learning from. The fixed curve shines every day, so all of them count."""
    return sum(1 for h in hours if not isinstance(h, SunHour) or h.light[0] > FAINT_SUN)


# ------------------------------------------------------------------------------------------- which sun a model learned
FIXED_SUN: Mapping[str, str] = {}
REAL_SUN: Mapping[str, str] = {SUN_KEY: SUN_REAL}
#: Another sun replaces the one in use only when it describes the home's history this much better (share of the fit's
#: squared error): homes where the choice makes no difference do not switch back and forth.
SWITCH_GAIN = 0.02


def sun_of(fit: Any) -> str:
    """The sun the model with this ``fit`` record was learned with: "real", "forecast", or "fixed"."""
    name = fit.get(SUN_KEY) if isinstance(fit, Mapping) else None
    return name if name in (SUN_REAL, SUN_FORECAST) else "fixed"


def for_model(hour: float, fit: Any) -> float:
    """``hour`` as the model with this ``fit`` record may read it: with the sun it was learned with, no other."""
    sun = sun_of(fit)
    if sun == "fixed" or not isinstance(hour, SunHour):
        return float(hour)
    if sun == SUN_REAL:
        return hour
    usual = fit.get(SHARE_KEY)
    usual = float(usual) if isinstance(usual, int | float) else 1.0
    shares = hour.shares or (None,) * len(hour.light)
    light = tuple(v * (usual if s is None else s) for v, s in zip(hour.light, shares, strict=True))
    return SunHour(float(hour), hour.epoch, light)


def _candidates(times: Iterable[datetime]) -> dict[str, Mapping[str, Any]]:
    """The suns this history can teach, by name, each as the start of a ``fit`` record. Only the fixed curve without a
    location; none to choose from in a polar winter, where any sun fits as well as none."""
    suns: dict[str, Mapping[str, Any]] = {"fixed": FIXED_SUN}
    if _home is None:
        return suns
    lit = [e for e in (t.timestamp() for t in times) if _clear_sky_at(e, _home) > FAINT_SUN]
    if len(lit) < MIN_SUNNY_STEPS:
        return suns
    suns[SUN_REAL] = REAL_SUN
    known = [s for s in (_shares.get(int(e // 3600)) for e in lit) if s is not None]
    if len(known) >= MIN_FORECAST_STEPS:
        suns[SUN_FORECAST] = {SUN_KEY: SUN_FORECAST, SHARE_KEY: round(sum(known) / len(known), 3)}
    return suns


def fit_best(fit_with: Callable[[Mapping[str, Any], Any], Any], previous_fit: Any, times: Iterable[datetime]) -> Any:
    """Learn the home with each sun and return the model that describes its history best (Issue #2134).

    ``fit_with(sun, start)`` fits a model (it has ``fit`` with ``cost``, and ``confidence``) whose record starts with
    ``sun``; ``start`` is the model just fitted with the first sun, a quicker start for the others (first time: None).
    The sun of ``previous_fit`` stays unless another beats it by ``SWITCH_GAIN``. All costs go into the winner's
    ``fit["sun_costs"]``. With one sun to choose from (no location, a polar winter: ``times`` are the moments learned
    from) or too little history, one fit is made, with the sun in use."""
    suns = _candidates(times)
    name = sun_of(previous_fit)
    if _home is None:
        name = "fixed"
    elif len(suns) == 1:  # a polar winter: nothing to compare, the sun in use stays
        return fit_with(sun_record(previous_fit), None)
    elif name not in suns:  # the sunlight source is gone
        name = SUN_REAL
    kept = fit_with(suns[name], None)
    costs = {name: kept.fit.get("cost")}
    if len(suns) == 1 or costs[name] is None:
        return kept
    best, best_cost = kept, (1.0 - SWITCH_GAIN) * costs[name]
    for other in (n for n in suns if n != name):
        model = fit_with(suns[other], kept)
        cost = costs[other] = model.fit.get("cost")
        usable = not (model.confidence == "none" and kept.confidence != "none")
        if cost is not None and cost < best_cost and usable:
            best, best_cost = model, cost
    return dataclasses.replace(best, fit={**best.fit, "sun_costs": costs})


def sun_record(fit: Any) -> dict[str, Any]:
    """The part of a ``fit`` record that says which sun it has."""
    return {} if sun_of(fit) == "fixed" else {k: fit[k] for k in (SUN_KEY, SHARE_KEY) if k in fit}


def gains(fit: Any) -> dict[str, float]:
    """How much closer (percent) each sun came to the home than the fixed curve at the last comparison."""
    costs = fit.get("sun_costs") if isinstance(fit, Mapping) else None
    base = costs.get("fixed") if isinstance(costs, Mapping) else None
    if not isinstance(costs, Mapping) or not base:
        return {}
    # costs are squared errors; a typical miss follows their root
    return {
        n: round(100.0 * (1.0 - math.sqrt(c / base)), 1) for n, c in costs.items() if n != "fixed" and c is not None
    }


def describe(fit: Any) -> str:
    """For the fit's log line: which sun the model uses and, once compared, how much each improves on the fixed one."""
    better = " ".join(f"{n}:{g:+.1f}%" for n, g in gains(fit).items())
    return f"sun={sun_of(fit)}" + (f" (better than fixed by {better})" if better else "")
