"""The sun the house models feel: its real height for the home's location and date (Issue #2134).

Occupant view: the indoor forecast used one fixed sun, 08:00 to 18:00 and as strong in December as in June. In a home
with much sunny glass a short winter day now warms the forecast room less than a long summer one. Where the real sun
describes the home no better, the fixed curve stays (replayed on two homes, it helped one by 5 % and the other not).

How it fits the models: a model's sun term is ``s * sun(t - phase)``, with the strength ``s`` and the lag ``phase``
(hours) learned per home. Everything that steps a model hands it the local clock hour of the step's end. With the home's
location known that hour is a ``SunHour``: still the clock hour (a float), carrying the sunlight of the hours before it,
so the lag can be looked up. A plain float gives the old fixed curve.

Every nightly fit learns the home with both suns and keeps the one that describes it better (``fit_best``). Which sun a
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
#: The longest lag a model can learn (the upper bound of ``phase``), and the spacing of the sunlight carried for it.
MAX_LAG_H = 5
_LAG_STEPS_PER_H = 4
_LAG_STEP_S = 3600.0 / _LAG_STEPS_PER_H
_LAG_POINTS = MAX_LAG_H * _LAG_STEPS_PER_H + 1
#: Sunlight below this share of a high summer sun warms no room measurably.
FAINT_SUN = 0.02
#: Fewer sunny 15-minute steps than this in the history teach nothing about the sun (about a day's worth).
MIN_SUNNY_STEPS = 40

_home: tuple[float, float] | None = None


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


def encode_home() -> list[float] | None:
    """The location for a worker job's payload (``set_home`` takes it over there); None = unknown."""
    return list(_home) if _home is not None else None


def take_home(raw: Any) -> None:
    """The worker's side of ``encode_home``: a payload without a location means the fixed curve."""
    if isinstance(raw, list | tuple) and len(raw) == 2:
        set_home(raw[0], raw[1])
    else:
        set_home(None, None)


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

    __slots__ = ("epoch", "light")
    epoch: float
    light: tuple[float, ...]

    def __new__(cls, hour: float, epoch: float, light: tuple[float, ...]) -> SunHour:
        self = super().__new__(cls, hour)
        self.epoch = epoch
        self.light = light
        return self


def _light_before(epoch: float, home: tuple[float, float]) -> tuple[float, ...]:
    return tuple(_clear_sky_at(epoch - k * _LAG_STEP_S, home) for k in range(_LAG_POINTS))


def with_sun(hour: float, ts: datetime) -> float:
    """``hour`` (the local clock hour of ``ts``) with the real sunlight up to ``ts``; unchanged without a location."""
    if _home is None:
        return hour
    epoch = ts.timestamp()
    return SunHour(hour, epoch, _light_before(epoch, _home))


def later(hour: float, hours: float) -> float:
    """The clock hour ``hours`` after ``hour``, with its own sunlight when ``hour`` carries any."""
    at = (float(hour) + hours) % 24.0
    if not isinstance(hour, SunHour) or _home is None:
        return at
    epoch = hour.epoch + hours * 3600.0
    return SunHour(at, epoch, _light_before(epoch, _home))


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


def learned_with_real_sun(fit: Any) -> bool:
    return isinstance(fit, Mapping) and fit.get(SUN_KEY) == SUN_REAL


def for_model(hour: float, fit: Any) -> float:
    """``hour`` as the model with this ``fit`` record may read it: its sunlight only if it was learned with it."""
    return hour if learned_with_real_sun(fit) else float(hour)


def enough_sun(times: Iterable[datetime]) -> bool:
    """Whether these moments (15 minutes apart) saw enough sun at home to learn from: not in a polar winter."""
    return sunny_steps([with_sun(0.0, t) for t in times]) >= MIN_SUNNY_STEPS


def fit_best(fit_with: Callable[[Mapping[str, str], Any], Any], previous_fit: Any, times: Iterable[datetime]) -> Any:
    """Learn the home with each sun and return the model that describes its history best (Issue #2134).

    ``fit_with(sun, start)`` fits a model (it has ``fit`` with ``cost``, and ``confidence``) whose record starts with
    ``sun``; ``start`` is the model just fitted with the first sun, a quicker start for the second (first time: None).
    The sun of ``previous_fit`` (none: the fixed curve) stays unless another beats it by ``SWITCH_GAIN``. Both costs go
    into the winner's ``fit["sun_costs"]``. Without a location, or with too little history or sun
    (``times``: the moments learned from), one fit is made."""
    current = REAL_SUN if learned_with_real_sun(previous_fit) and home_known() else FIXED_SUN
    kept = fit_with(current, None)
    cost = kept.fit.get("cost")
    # In the dark any sun fits as well as none: a comparison would only make the home forget what the summer taught it.
    if not home_known() or cost is None or not enough_sun(times):
        return kept
    other = fit_with(FIXED_SUN if current is REAL_SUN else REAL_SUN, kept)
    other_cost = other.fit.get("cost")
    if other_cost is None:
        return kept
    real, fixed = (cost, other_cost) if current is REAL_SUN else (other_cost, cost)
    better = other_cost < (1.0 - SWITCH_GAIN) * cost and not (other.confidence == "none" and kept.confidence != "none")
    best = other if better else kept
    return dataclasses.replace(best, fit={**best.fit, "sun_costs": {"real": real, "fixed": fixed}})


def sun_record(fit: Any) -> dict[str, str]:
    """The part of a ``fit`` record that says which sun it has."""
    return dict(REAL_SUN if learned_with_real_sun(fit) else FIXED_SUN)


def describe(fit: Any) -> str:
    """For the fit's log line: which sun the model uses and, once compared, how the real one's error compares."""
    name = "real" if learned_with_real_sun(fit) else "fixed"
    costs = fit.get("sun_costs") if isinstance(fit, Mapping) else None
    if not isinstance(costs, Mapping) or not costs.get("fixed"):
        return f"sun={name}"
    return f"sun={name} (real sun error {100.0 * (costs['real'] / costs['fixed'] - 1.0):+.1f}%)"
