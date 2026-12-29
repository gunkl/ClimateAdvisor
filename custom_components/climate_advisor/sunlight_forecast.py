"""The coming hours of sunlight that a sensor lists (Issue #2134).

Occupant view: a home with a lot of sunny glass warms up on a bright day and not on a grey one. A sensor that lists the
sunlight expected in each coming hour lets the indoor forecast tell the two apart. It is used only once it has proven to
describe this home better (``real_sun.fit_best``), and never needed.

Two ways to list it, both on the sensor's attributes, in W/m2 on level ground:
* ``forecast``: ``[{"start": <time>, "value": <W/m2>}, ...]``, each value the average from ``start`` on;
* ``time`` and ``shortwave_radiation``: two lists of equal length, as Open-Meteo answers, each value the average of the
  hour BEFORE its time.
A time is an ISO text (without a timezone: the household's clock) or seconds since 1970.

Pure: no Home Assistant import.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, tzinfo
from typing import Any

FORECAST_ATTRIBUTE = "forecast"
TIME_ATTRIBUTE = "time"
SUNLIGHT_ATTRIBUTE = "shortwave_radiation"
#: The sun outside the atmosphere is 1361 W/m2: more than this is another unit or a broken source.
_MOST_W = 1500.0


def _epoch(raw: Any, tz: tzinfo) -> float | None:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return float(raw) if math.isfinite(raw) and 0 < raw < 1e11 else None
    try:
        at = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).strip())
        return (at if at.tzinfo is not None else at.replace(tzinfo=tz)).timestamp()
    except ValueError, OverflowError:
        return None


def hours_from_attributes(attributes: Mapping[str, Any], tz: tzinfo) -> dict[int, float] | None:
    """The listed sunlight per hour (epoch / 3600), W/m2; None when the sensor lists none that can be read.

    An hour without a value is left out. One unreadable entry or an impossible value makes the whole list unreadable:
    a wrong unit would look like sunshine."""
    listed = attributes.get(FORECAST_ATTRIBUTE)
    pairs: list[tuple[Any, Any, float]] = []
    if isinstance(listed, list | tuple):
        for item in listed:
            if not isinstance(item, Mapping):
                return None
            pairs.append((item.get("start"), item.get("value"), 0.0))
    else:
        times, values = attributes.get(TIME_ATTRIBUTE), attributes.get(SUNLIGHT_ATTRIBUTE)
        if not isinstance(times, list | tuple) or not isinstance(values, list | tuple) or len(times) != len(values):
            return None
        pairs = [(t, v, 3600.0) for t, v in zip(times, values, strict=True)]
    found: dict[int, list[float]] = {}
    for raw, value, back in pairs:
        at = _epoch(raw, tz)
        if at is None:
            return None
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int | float) or not 0.0 <= value <= _MOST_W:
            return None
        found.setdefault(int((at - back) // 3600), []).append(float(value))
    return {h: sum(v) / len(v) for h, v in sorted(found.items())} or None
