"""Running scores of the radiator / underfloor model in shadow (Issue #1775, phase 2).

Occupant view: how well the model predicts the real house, next to v4 and to "no change", so the owner can see whether
it is worth offering as a choice. Information only: nothing reads these numbers to switch a model or a decision.

The numbers are the promotion criteria of ``docs/predictor-emitter-spec.md``, scored the way the live scorecard scores
v4 (``prediction_accuracy.live_scorecard``): a point is a 30-minute slot ``t`` in the window with a chart-log reading at
``t`` and at ``t - lead`` (the "no change" guess), a prediction written ``lead`` ahead for ``t`` by the emitter archive
and by v4's, and the local day it was made on (``t - lead``) a heating day. All three engines are scored on the SAME
points. Errors are predicted minus actual in degrees F (positive = too warm).

* per lead (1, 4 and 12 h): ``n``, the three mean absolute errors, ``delta`` (emitter minus v4; negative = the emitter
  model is better) and each model's bias;
* ``post_start`` / ``post_stop``: the 1 h look-ahead's bias at the slots in the 2 hours after a heating run starts and
  after it stops (the lag the model exists for), for both models, over the same points;
* ``heating_days`` (per lead, and the top-level number is the 12 h lead's, the slowest to fill): the distinct heating
  days (of the day the forecast was made) with at least one point scored, against the 14 the criteria ask for. A heating
  day seen in the chart log that the model was never scored on does not count.

Pure and blocking (it walks the chart rows and reads two archives): run it in the executor. Never reads a file.
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from . import hvac_season
from .const import (
    EMITTER_POST_EVENT_HOURS,
    EMITTER_SCORE_LEADS,
    EMITTER_SCORE_MIN_HEATING_DAYS,
    EMITTER_SCORE_WINDOW_DAYS,
)
from .prediction_accuracy import _MATCH_TOLERANCE_S, CA_SENSOR, _ChartRows, _epoch, _num, _row_series, _Series
from .v4_archive import V4Archive, lead_hours, slot_key

_LOGGER = logging.getLogger(__name__)
SCORES_VERSION = 1

_Point = tuple[float, float, float | None, float | None]  # (actual, no-change guess, emitter, v4)


def _mean(vals: Sequence[float]) -> float | None:
    return round(sum(vals) / len(vals), 3) if vals else None


def _lead_row(points: Sequence[_Point]) -> dict[str, Any]:
    """One lead's numbers from ``(actual, flat, emitter, v4)`` points that all three engines answered."""
    n = len(points)
    emit_err = [p[2] - p[0] for p in points if p[2] is not None]
    v4_err = [p[3] - p[0] for p in points if p[3] is not None]
    emit_mae = _mean([abs(e) for e in emit_err])
    v4_mae = _mean([abs(e) for e in v4_err])
    return {
        "n": n,
        "emitter_mae": emit_mae,
        "v4_mae": v4_mae,
        "flat_mae": _mean([abs(p[1] - p[0]) for p in points]),
        "delta": round(emit_mae - v4_mae, 3) if emit_mae is not None and v4_mae is not None else None,
        "emitter_bias": _mean(emit_err),
        "v4_bias": _mean(v4_err),
    }


def _events(rows: Sequence[Mapping[str, Any]], lo: float, hi: float) -> tuple[list[float], list[float]]:
    """``(starts, stops)``: the epochs of the first chart row of each heating run and of the first row after it."""
    timed = sorted(
        (t, str(r.get("hvac") or "").lower() == "heating")
        for r in rows
        if r.get("event") is None and (t := _epoch(r.get("ts"))) is not None and lo <= t <= hi
    )
    starts: list[float] = []
    stops: list[float] = []
    prev: bool | None = None
    for t, heating in timed:
        if prev is not None and heating != prev:
            (starts if heating else stops).append(t)
        prev = heating
    return starts, stops


def _bias_after(
    events: Sequence[float],
    actual: _Series,
    emit_line: Mapping[int, float],
    v4_line: Mapping[int, float] | None,
    slots: Sequence[int],
) -> dict[str, Any]:
    """The 1 h look-ahead's bias at the slots within ``EMITTER_POST_EVENT_HOURS`` after each event."""
    span = EMITTER_POST_EVENT_HOURS * 3600.0
    emit_err: list[float] = []
    v4_err: list[float] = []
    seen: set[int] = set()
    ordered = sorted(slots)  # bisect to the slots after each event: the scan was events x slots (quadratic)
    for ev in events:
        for t in ordered[bisect_right(ordered, ev) : bisect_right(ordered, ev + span)]:
            if t in seen:
                continue
            a = actual.nearest(t)
            e = emit_line.get(t)
            v = v4_line.get(t) if v4_line is not None else None
            if a is None or e is None or (v4_line is not None and v is None):
                continue
            seen.add(t)
            emit_err.append(e - a)
            if v is not None:
                v4_err.append(v - a)
    return {"n": len(emit_err), "emitter_bias": _mean(emit_err), "v4_bias": _mean(v4_err)}


def compute_scores(
    *,
    now: datetime,
    chart_rows: Sequence[Mapping[str, Any]],
    emitter_archive: V4Archive,
    v4_archive: V4Archive | None,
    window_days: float = EMITTER_SCORE_WINDOW_DAYS,
    chart: _ChartRows | None = None,
) -> dict[str, Any]:
    """The emitter model's running scores over the last ``window_days`` ending ``now`` (degrees F; see the module doc).

    ``v4_archive`` None (or one with no value for a lead in the window) leaves v4's numbers ``None`` and scores the
    emitter model against "no change" alone. Pure; never raises on odd rows (they are skipped)."""
    tz = now.tzinfo or datetime.now().astimezone().tzinfo
    assert tz is not None  # narrowing: astimezone() always gives an aware datetime
    end = now.timestamp()
    start = end - window_days * 86400
    max_lead_s = max(lead_hours(ld) for ld in EMITTER_SCORE_LEADS) * 3600
    lo = start - max_lead_s - _MATCH_TOLERANCE_S
    near_rows = (chart or _ChartRows(chart_rows)).window(lo - 86400, end + _MATCH_TOLERANCE_S)
    actual = _row_series(near_rows, lambda r: r.get("indoor"), lo, end + _MATCH_TOLERANCE_S)
    window_rows = [r for r in near_rows if (t := _epoch(r.get("ts"))) is not None and lo - 86400 <= t <= end]
    seasons = hvac_season.day_seasons(window_rows, tz)
    heating_dates: set[date] = {d for d, s in seasons.items() if s == hvac_season.HEATING}
    slots = sorted(
        {
            s
            for r in window_rows
            if r.get("event") is None
            and (t := _epoch(r.get("ts"))) is not None
            and start <= t < end
            and _num(r.get("indoor")) is not None
            and start <= (s := slot_key(datetime.fromtimestamp(t, tz))) < end
        }
    )

    leads: dict[str, dict[str, Any]] = {}
    series_1h: tuple[dict[int, float], dict[int, float] | None] = ({}, None)
    for lead in EMITTER_SCORE_LEADS:
        lead_s = lead_hours(lead) * 3600
        emit_line = emitter_archive.series(CA_SENSOR, lead, start, end)
        v4_line = v4_archive.series(CA_SENSOR, lead, start, end) if v4_archive is not None else {}
        v4_has = bool(v4_line)
        points: list[_Point] = []
        scored_days: set[date] = set()
        for t in slots:
            made_on = datetime.fromtimestamp(t - lead_s, tz).date()
            if made_on not in heating_dates:
                continue
            a = actual.nearest(t)
            flat = actual.nearest(t - lead_s)
            e = emit_line.get(t)
            v = v4_line.get(t)
            if a is None or flat is None or e is None or (v4_has and v is None):
                continue
            points.append((a, flat, e, v))
            scored_days.add(made_on)
        leads[lead] = {**_lead_row(points), "heating_days": len(scored_days)}
        if lead == "1h":
            series_1h = (emit_line, v4_line if v4_has else None)

    starts, stops = _events(window_rows, start, end)
    emit_1h, v4_1h = series_1h
    return {
        "v": SCORES_VERSION,
        "at": now.isoformat(),
        "window_days": window_days,
        "heating_days": leads[EMITTER_SCORE_LEADS[-1]]["heating_days"],
        "min_heating_days": EMITTER_SCORE_MIN_HEATING_DAYS,
        "leads": leads,
        "post_start": _bias_after(starts, actual, emit_1h, v4_1h, slots),
        "post_stop": _bias_after(stops, actual, emit_1h, v4_1h, slots),
    }
