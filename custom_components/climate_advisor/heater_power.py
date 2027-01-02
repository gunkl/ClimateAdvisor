"""An electric heater's real power, learned from its own power reading (Issue #2149, alpha).

Occupant view: a heater on a smart plug often has more than one setting. The thermostat only says "heating", so one
rate was learned for all of them. With "Heating Output" naming a power sensor, every chart row written while the main
thermostat heats keeps the watts (``heat_w``). The nightly fit counts heating by them, and a forecast uses the power
the heater runs at now.

The whole idea is one identity: a model that learned ``q_h`` degrees per hour at ``R`` watts is the same model as one
with ``q_h * W / R`` at ``W`` watts (:func:`rebased`). That holds when heat follows electric power, so for resistance
heaters. The wattage a model was learned at is found in the recorded rows and saved with it (``fit["heat_ref_w"]``); no
wattage or heater size is written down anywhere in this module. A model without that number is never changed.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

#: The chart row column: watts while the main thermostat heats, null when they could not be read.
WATTS_COLUMN = "heat_w"
SHARE_COLUMN = "heat_out"  # the 0..1 share of a modulating device (Issue #1987)
#: In a stored model's ``fit``: the watts its heating gains belong to, and the heater's highest level really used.
REF_KEY = "heat_ref_w"
TOP_KEY = "heat_top_w"
SEEN_KEY = "heat_seen"  # what the fit found in the recorded heating (``seen``), for the Debug page

_HEATING = "heating"
_GAP_S = 2 * 3600.0  # a row holds at most this long (the fits' own gap limit)
#: A run's first minutes: the row at the start is written before the plug reports, and the next look is the 5-minute
#: tick. They count at the power the run settles at. A change during a run must hold as long to become the current
#: level.
SETTLE_S = 360.0
#: A level counts as used when the heater spent this long at or above it, and at least this share of its heating time.
MIN_LEVEL_S = 1800.0
MIN_LEVEL_SHARE = 0.02
#: Below this share of the usual power the heater is off (its own cut-out, switched off by hand, a plug's own use).
NEAR_ZERO_SHARE = 0.05
#: Rows this close (share of the newer one) are one setting when the power in use is looked for.
SAME_LEVEL = 0.2
#: Never read a model at more than this many times its own wattage (or less than its inverse): that is no longer the
#: same heater, and the next nightly fit learns it.
MAX_FACTOR = 20.0
#: The Debug page lists at most this many settings (a heater that adjusts its power has no fixed ones).
MAX_SETTINGS = 6

Rows = Sequence[tuple[float, Mapping[str, Any]]]


@dataclass(frozen=True)
class Levels:
    """``ref_w``: the usual power (what the model is learned at). ``top_w``: the highest level really used."""

    ref_w: float
    top_w: float


@dataclass
class _Span:
    index: int  # the row's place in the rows
    start: float
    end: float
    watts: float | None  # the run's settled value for its first minutes, else the row's own
    settled: bool
    excluded: bool  # learning was off or masked when the row was written


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def timed_rows(entries: Sequence[Mapping[str, Any]]) -> list[tuple[float, Mapping[str, Any]]]:
    """Chart rows with their time as epoch seconds; a row without a readable, aware time is left out."""
    out: list[tuple[float, Mapping[str, Any]]] = []
    for row in entries:
        raw = row.get("ts") if isinstance(row, Mapping) else None
        try:
            at = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            continue
        if at is not None and at.tzinfo is not None:
            out.append((at.timestamp(), row))
    out.sort(key=lambda r: r[0])
    return out


def _spans(rows: Rows, until: float | None = None) -> list[_Span]:
    """The heating rows that carry watts, each with the time it holds. ``until``: when the newest row ends."""
    timeline = [(i, ep, row) for i, (ep, row) in enumerate(rows) if isinstance(row.get("hvac"), str)]
    out: list[_Span] = []
    run: list[_Span] = []

    def close() -> None:
        """Give a run's first minutes the power it settled at."""
        begin = run[0].start if run else 0.0
        for k in range(len(run) - 1, -1, -1):
            run[k].settled = run[k].end - begin >= SETTLE_S
            if not run[k].settled and k + 1 < len(run) and run[k + 1].settled:
                run[k].watts, run[k].settled = run[k + 1].watts, True
        out.extend(run)
        run.clear()

    for n, (i, ep, row) in enumerate(timeline):
        if row["hvac"].lower() != _HEATING or WATTS_COLUMN not in row:
            close()
            continue
        if run and ep > run[-1].end:
            close()
        after = timeline[n + 1][1] if n + 1 < len(timeline) else max(ep, until if until is not None else ep)
        excluded = isinstance(row.get("learn_excl"), list) and bool(row["learn_excl"])
        run.append(_Span(i, ep, min(after, ep + _GAP_S), _number(row[WATTS_COLUMN]), False, excluded))
    close()
    return out


def _is_newest(rows: Rows, column: str) -> bool:
    """True when the newest heating row with a value in either output column carries ``column``."""
    for _ep, row in reversed(rows):
        for name in (WATTS_COLUMN, SHARE_COLUMN):
            if _number(row.get(name)) is not None:
                return name == column
    return False


def _weighted_median(spans: Sequence[tuple[float, float]]) -> float:
    half, seen = sum(s for _w, s in spans) / 2.0, 0.0
    for watts, seconds in sorted(spans):
        seen += seconds
        if seen >= half:
            return watts
    raise ValueError("no spans")


def levels(rows: Rows) -> Levels | None:
    """The heater's usual power and its highest level really used, from the recorded heating; None until there is
    enough of it, or when the newest heating is recorded as a share (the setting names a percentage now)."""
    if not _is_newest(rows, WATTS_COLUMN):
        return None
    seen = [
        (s.watts, s.end - s.start)
        for s in _spans(rows)
        if s.settled and not s.excluded and s.watts is not None and s.watts > 0 and s.end > s.start
    ]
    need = max(MIN_LEVEL_S, MIN_LEVEL_SHARE * sum(seconds for _w, seconds in seen))
    at_or_above = 0.0
    for top, seconds in sorted(seen, reverse=True):
        at_or_above += seconds
        if at_or_above >= need:
            return Levels(_weighted_median([s for s in seen if s[0] >= NEAR_ZERO_SHARE * top]), top)
    return None


def seen(rows: Rows) -> dict[str, Any] | None:
    """What the recorded heating says about the heater, for the Debug page (Issue #2149): the hours that count, the
    hours without a reading and those it drew next to nothing, and the settings found (``[watts, hours]``, lowest
    first). None without any heating that carries watts."""
    spans = [s for s in _spans(rows) if not s.excluded and s.end > s.start]
    if not spans:
        return None
    found = levels(rows)
    unread = sum(s.end - s.start for s in spans if s.watts is None)
    known = [(s.watts, s.end - s.start) for s in spans if s.watts is not None and s.settled]
    floor = NEAR_ZERO_SHARE * (found.top_w if found is not None else max((w for w, _s in known), default=0.0))
    used = sorted((w, seconds) for w, seconds in known if w > 0 and w >= floor)
    total = sum(seconds for _w, seconds in used)
    groups: list[list[tuple[float, float]]] = []
    for watts, seconds in used:
        if groups and watts <= groups[-1][0][0] * (1 + SAME_LEVEL):
            groups[-1].append((watts, seconds))
        else:
            groups.append([(watts, seconds)])
    least = min(MIN_LEVEL_S, MIN_LEVEL_SHARE * total)
    settings = [(_weighted_median(g), sum(seconds for _w, seconds in g)) for g in groups]
    kept = sorted((s for s in settings if s[1] >= least), key=lambda s: -s[1])[:MAX_SETTINGS]
    return {
        "hours": round(total / 3600, 1),
        "unread_hours": round(unread / 3600, 1),
        "idle_hours": round(sum(seconds for w, seconds in known if w <= 0 or w < floor) / 3600, 1),
        "from": datetime.fromtimestamp(spans[0].start, UTC).isoformat(),
        "to": datetime.fromtimestamp(spans[-1].end, UTC).isoformat(),
        "settings": [[round(watts, 1), round(seconds / 3600, 1)] for watts, seconds in sorted(kept)],
    }


def shares(rows: Rows, ref_w: float) -> list[float | None]:
    """For each row, the heating it stands for as a share of ``ref_w`` (above 1 at a higher setting); None = unknown.

    A run too short to settle counts at the level before it. Near-zero is no heat. A heating row without watts is
    unknown until the first row that has them, and full (1.0) after it: only another thermostat's rows come without.
    """
    first = next((ep for ep, row in rows if WATTS_COLUMN in row), math.inf)
    out: list[float | None] = [
        1.0 if ep >= first and SHARE_COLUMN not in row and WATTS_COLUMN not in row else None for ep, row in rows
    ]
    level: float | None = None
    for s in _spans(rows):
        if s.watts is None:
            continue
        watts = s.watts if s.settled else level or s.watts
        if not watts and not s.settled:
            continue  # a first short run that read nothing: nobody knows
        share = watts / ref_w
        out[s.index] = share if share >= NEAR_ZERO_SHARE else 0.0
        if s.settled and share >= NEAR_ZERO_SHARE:
            level = watts
    return out


def current_level(rows: Rows, now: float, ref_w: float) -> float | None:
    """The power the heater runs at now, or ran at last: the newest level that held for ``SETTLE_S``. Near-zero time is
    skipped and rows close to each other are one level, for a heater that cycles on its own thermostat or wobbles. None
    when the rows do not say, or when the newest heating is recorded as a share."""
    if not _is_newest(rows, WATTS_COLUMN):
        return None
    level, held = 0.0, 0.0
    for s in reversed(_spans(rows, now)):
        if s.watts is None or not s.settled or s.watts < NEAR_ZERO_SHARE * ref_w:
            continue
        if abs(s.watts - level) > SAME_LEVEL * level:
            level, held = s.watts, 0.0
        held += s.end - s.start
        if held >= SETTLE_S:
            return level
    return None


# ---------------------------------------------------------------------------------------------- the fitted model
def reference_w(model: Any, key: str = REF_KEY) -> float | None:
    """The watts a stored model (dict) was learned at (or its ``TOP_KEY``); None for a model that has none."""
    fit = model.get("fit") if isinstance(model, Mapping) else None
    watts = _number(fit.get(key)) if isinstance(fit, Mapping) else None
    return watts if watts is not None and watts > 0 else None


def _scaled(values: Any, factor: float, bounds: Mapping[str, tuple[float, float]], *keys: str) -> Any:
    if not isinstance(values, Mapping):
        return values
    out = dict(values)
    for key in keys:
        value = _number(out.get(key))
        if value is not None:
            lo, hi = bounds[key]
            out[key] = min(hi, max(lo, value * factor))
    return out


def rebased(model: Any, watts: float | None, bounds: Mapping[str, tuple[float, float]]) -> Any:
    """``model`` (a stored model dict) as it is with the heater at ``watts``: the ONE place a learned gain is scaled.

    The very same object when the model has no reference, ``watts`` is not known, or it is the model's own wattage. The
    gains stay inside ``bounds`` (the model's own limits), or the predictor would refuse to load them."""
    ref = reference_w(model)
    if ref is None or watts is None or watts <= 0 or not 1.0 / MAX_FACTOR <= watts / ref <= MAX_FACTOR or watts == ref:
        return model
    factor = watts / ref
    fit = dict(model["fit"])
    fit[REF_KEY] = watts
    carried = fit.get("carried")  # the season carry's own record of the heating gain (Issue #1525)
    if isinstance(carried, Mapping) and "heat" in carried:
        fit["carried"] = {**carried, "heat": _scaled(carried["heat"], factor, {"q": bounds["q_h"]}, "q")}
    if isinstance(fit.get("carry_source"), Mapping):
        fit["carry_source"] = rebased(fit["carry_source"], watts, bounds)
    out = {**model, "fit": fit, "house": _scaled(model.get("house"), factor, bounds, "q_h")}
    for key in ("nodes", "display_nodes"):
        if isinstance(model.get(key), Mapping):
            out[key] = {sid: _scaled(node, factor, bounds, "q_b") for sid, node in model[key].items()}
    return out


def with_levels(model: dict[str, Any], found: Levels | None, rows: Rows = ()) -> dict[str, Any]:
    """``model`` (a freshly fitted dict) with the watts it was learned at saved in it, and what ``rows`` (the fit's
    window) showed of the heater; unchanged without them."""
    if found is None or not isinstance(model.get("fit"), Mapping):
        return model
    fit = {**model["fit"], REF_KEY: round(found.ref_w, 1), TOP_KEY: round(found.top_w, 1)}
    fit.pop(SEEN_KEY, None)
    if (what := seen(rows)) is not None:
        fit[SEEN_KEY] = what
    return {**model, "fit": fit}


def fit_levels(rows: Rows, previous: Any = None) -> Levels | None:
    """The levels a nightly fit learns at: the window's own, else the previous model's while the window holds no heating
    without watts (summer, or a sensor that was away): the gain carried from that model belongs to them."""
    found = levels(rows)
    ref = reference_w(previous)
    if found is not None:
        known_off = ref is not None and found.top_w < NEAR_ZERO_SHARE * ref  # only a plug's own use was seen
        if not known_off:
            return found
    if ref is None or any(str(r.get("hvac")).lower() == _HEATING and WATTS_COLUMN not in r for _ep, r in rows):
        return None
    return Levels(ref, reference_w(previous, TOP_KEY) or ref)
