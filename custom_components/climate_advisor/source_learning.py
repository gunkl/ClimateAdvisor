"""Each heat source learned on its own, and planning from the source in use (Issue #1546, part 2).

Occupant view: a zone with two thermostats (for example a pellet boiler on radiators and a heat-pump split, #1350)
learns ONE model of the house (how fast it loses heat, the sun, the building's own thermal mass) and, for each source,
how fast it heats or cools the room and, for radiators or underfloor, how long it keeps heating after it stops. Pre-heat
timing, the early turn-down before bedtime, the time-of-use pre-heat and the chart's prediction then follow the source
in use, and a change of the heat source selector re-plans them. With **Both**, planning uses the slower source until
enough time with both running has been seen.

What this module holds (pure: no Home Assistant, no clock, no logging; callers pass epochs):

* :class:`SourceRuns`: when each source ran (credited by its own ``hvac_action``; one that reports ``auto`` is credited
  by the selector and the last command, ``source_router.source_running``). Recorded live, stored in the per-source store
  (``source_learning_store``) and used to build each source's view of the chart log.
* :func:`source_view`: the chart log as one source's learning sees it. A row where the OTHER source's heat is present
  (it runs, or a radiator / underfloor source is still giving off the heat it stored, ``after_heat_s``) is masked
  (``learn_excl`` gains ``other_source``), so neither source is credited with the other's heat, and the new source is
  never credited with the remaining heat of the one it replaced. Rows from before the runs were recorded, and from
  a recording gap, are masked for the second source (nothing says whose heat they hold). Both running is masked for
  both sources.
* :func:`both_stats`: time with both sources running checks the combined effect: the measured combined rate.
* :func:`choose_planning`: which source a mode is planned from (the source in use; with Both the slower one until
  ``BOTH_MIN_RUNS`` / ``BOTH_MIN_HOURS`` of both running are learned, then the measured combined rate).
* :func:`overlay_rates` / :func:`overlay_house`: the planning source's own response laid over the shared house model.

The main source's models are the zone's existing ones (files and format unchanged), so an older release still reads
them; the second source's models live in the per-source store, which an older release ignores.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .learning_exclusion import REASON_SECOND_SOURCE

SOURCE_MAIN = "main"
SOURCE_SECOND = "second"
SOURCES: tuple[str, str] = (SOURCE_MAIN, SOURCE_SECOND)
MODES: tuple[str, str] = ("heat", "cool")

#: The ``learn_excl`` reason a source's view adds to a row where the other source's heat is present.
REASON_OTHER_SOURCE = "other_source"

#: Run history kept: the 30-day training window of the fits plus margin.
RUNS_KEEP_S = 40 * 86400.0
#: Hard cap per source (a thermostat cycling every few minutes for 40 days stays well under it).
RUNS_MAX_PER_SOURCE = 6000
#: Observations further apart than this leave a recording gap (the runs are observed every 5 minutes and at every
#: thermostat change): Home Assistant down, an older Climate Advisor running, or the second thermostat removed for a
#: while. Nothing says whose heat the rows of a gap hold, so the second source's view masks them.
RECORDING_GAP_S = 20 * 60.0
#: Cap on the recording gaps kept.
GAPS_MAX = 1000

#: After-heat (seconds of remaining heat credited to a radiator / underfloor source after it stops): three emitter time
#: constants, i.e. until about 5 % of the heat it stored is left. The time constant is that source's own learned one
#: (its radiator / underfloor model, ``tau_e``), else the model's prior for the system.
AFTER_HEAT_TAUS = 3.0
AFTER_HEAT_DEFAULT_TAU_H: dict[str, float] = {"radiators": 1.0, "underfloor": 3.0, "room_heater": 0.5}
AFTER_HEAT_MIN_S = 3600.0
AFTER_HEAT_MAX_S = 12 * 3600.0

#: Both selected: the combined effect is planned from only once both sources have run together in that mode at least
#: ``BOTH_MIN_RUNS`` separate times of at least ``BOTH_MIN_RUN_S`` each, ``BOTH_MIN_HOURS`` in all. Why: five is the
#: number of separate starts v4 needs before it trusts a mode (``predictor_v4.GATE_MIN_ACCEPTED_STARTS``), so one odd
#: evening cannot decide; five hours makes a whole-degree sensor's steps small against the rise measured (about one
#: step in ten at 2 F/h). Until then the slower source is planned from, which never starts too late.
BOTH_MIN_RUNS = 5
BOTH_MIN_HOURS = 5.0
BOTH_MIN_RUN_S = 1800.0

#: The rate keys each mode's planning lays over the shared house model (v3's names; every engine exports them).
RATE_KEYS: dict[str, tuple[str, str]] = {
    "heat": ("k_active_heat", "heating_rate_f_per_hour"),
    "cool": ("k_active_cool", "cooling_rate_f_per_hour"),
}
#: The house-model gain each mode's planning swaps (v4's and the radiator / underfloor model's parameter names).
GAIN_KEYS: dict[str, str] = {"heat": "q_h", "cool": "q_c"}
#: v4's per-mode grades that count as learned (``fit["modes"][mode]["grade"]``; "none" / "unseen" do not).
LEARNED_GRADES = frozenset({"low", "ok"})


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def row_epoch(row: Mapping[str, Any]) -> float | None:
    """A chart row's ``ts`` as epoch seconds (None when missing, unreadable or without an offset)."""
    raw = row.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


# ------------------------------------------------------------------------------------------------- run history


@dataclass
class SourceRuns:
    """When each source ran: ``runs[source] = [[start, end_or_None, mode], ...]`` (epoch seconds, mode heat/cool).

    ``since`` is when recording started (rows before it are not attributed; raised when old history is dropped);
    ``seen`` the last observation; ``gaps`` the ``[start, end]`` periods between two observations more than
    ``RECORDING_GAP_S`` apart (not attributed either). A run still open when Home Assistant stopped is closed at
    ``seen`` on load (``close_open``): what happened while it was down is unknown, so nothing is inferred.
    """

    runs: dict[str, list[list[Any]]] = field(default_factory=lambda: {s: [] for s in SOURCES})
    since: float | None = None
    seen: float | None = None
    gaps: list[list[float]] = field(default_factory=list)

    def observe(self, now_ts: float, running: Mapping[str, str | None]) -> bool:
        """Record ``running`` (source -> mode heat/cool, or None) at ``now_ts``. True when a run started or ended.

        A clock that went backwards never makes a run end before it started."""
        if self.since is None:
            self.since = now_ts
        if self.seen is not None and now_ts > self.seen + RECORDING_GAP_S:  # epoch seconds, not datetimes
            self.gaps.append([self.seen, now_ts])  # not observed in between: whose heat it was is unknown
        changed = False
        for source in SOURCES:
            mode = running.get(source)
            mode = mode if mode in MODES else None
            runs = self.runs.setdefault(source, [])
            last = runs[-1] if runs else None
            open_run = last if last is not None and last[1] is None else None
            if open_run is not None and mode != open_run[2]:
                open_run[1] = max(float(open_run[0]), now_ts)
                open_run = None
                changed = True
            if mode is not None and open_run is None:
                runs.append([now_ts, None, mode])
                changed = True
        self.seen = now_ts if self.seen is None else max(self.seen, now_ts)
        return changed

    def close_open(self) -> None:
        """Close every open run at ``seen`` (after a restart)."""
        for runs in self.runs.values():
            if runs and runs[-1][1] is None:
                start = float(runs[-1][0])
                runs[-1][1] = max(start, self.seen) if self.seen is not None else start

    def prune(self, now_ts: float) -> None:
        """Drop runs and gaps that ended more than ``RUNS_KEEP_S`` ago, and the oldest past the caps. History dropped by
        a cap raises ``since`` to the oldest entry kept (the rows before it are no longer attributed)."""
        cutoff = now_ts - RUNS_KEEP_S
        floor = cutoff
        for source, runs in self.runs.items():
            kept = [r for r in runs if r[1] is None or float(r[1]) >= cutoff]
            if len(kept) > RUNS_MAX_PER_SOURCE:
                kept = kept[-RUNS_MAX_PER_SOURCE:]
                floor = max(floor, float(kept[0][0]))
            self.runs[source] = kept
        gaps = [g for g in self.gaps if float(g[1]) >= cutoff]
        if len(gaps) > GAPS_MAX:
            gaps = gaps[-GAPS_MAX:]
            floor = max(floor, float(gaps[0][0]))
        self.gaps = gaps
        if self.since is not None and self.since < floor:
            self.since = floor

    def restart(self, source: str, now_ts: float) -> None:
        """Forget ``source``'s runs and attribute nothing before ``now_ts`` (another thermostat is that source now)."""
        self.runs[source] = []
        self.since = now_ts if self.since is None else max(self.since, now_ts)

    def running(self, source: str) -> str | None:
        """The mode ``source`` runs in now (an open run), else None."""
        runs = self.runs.get(source) or []
        return str(runs[-1][2]) if runs and runs[-1][1] is None else None

    def intervals(self, source: str, now_ts: float, tail_s: float = 0.0) -> list[tuple[float, float, str]]:
        """``(start, end + tail, mode)`` of each run of ``source`` (an open run ends at ``now_ts``); heating runs only
        get the tail (after-heat is heat)."""
        out: list[tuple[float, float, str]] = []
        for start, end, mode in self.runs.get(source) or []:
            stop = now_ts if end is None else float(end)
            tail = tail_s if mode == "heat" else 0.0
            out.append((float(start), stop + tail, str(mode)))
        return out

    def to_dict(self) -> dict[str, Any]:
        """The stored form."""
        return {
            "runs": {s: [list(r) for r in self.runs.get(s, [])] for s in SOURCES},
            "since": self.since,
            "seen": self.seen,
            "gaps": [list(g) for g in self.gaps],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> SourceRuns:
        """Read the stored form tolerantly (bad entries dropped); open runs are closed at ``seen``."""
        out = cls()
        if not isinstance(raw, Mapping):
            return out
        out.since = _num(raw.get("since"))
        out.seen = _num(raw.get("seen"))
        stored = raw.get("runs")
        if isinstance(stored, Mapping):
            for source in SOURCES:
                rows = stored.get(source)
                if not isinstance(rows, list):
                    continue
                for r in rows:
                    if not isinstance(r, list) or len(r) != 3 or r[2] not in MODES:
                        continue
                    start, end = _num(r[0]), _num(r[1]) if r[1] is not None else None
                    if start is None or (r[1] is not None and (end is None or end < start)):
                        continue
                    out.runs[source].append([start, end, r[2]])
                out.runs[source].sort(key=lambda r: float(r[0]))
        gaps = raw.get("gaps")
        if isinstance(gaps, list):
            for g in gaps:
                if isinstance(g, list) and len(g) == 2:
                    a, b = _num(g[0]), _num(g[1])
                    if a is not None and b is not None and b >= a:
                        out.gaps.append([a, b])
            out.gaps.sort()
        out.close_open()
        return out


def after_heat_s(heating_system: str | None, tau_e_h: float | None = None) -> float:
    """Seconds of after-heat credited to a source of ``heating_system`` after it stops (0 for forced air).

    ``tau_e_h`` is that source's own learned emitter time constant (hours), else the prior for its system."""
    prior = AFTER_HEAT_DEFAULT_TAU_H.get(str(heating_system or ""))
    if prior is None:
        return 0.0
    tau = tau_e_h if tau_e_h is not None and tau_e_h > 0 else prior
    return min(max(AFTER_HEAT_TAUS * tau * 3600.0, AFTER_HEAT_MIN_S), AFTER_HEAT_MAX_S)


def _merged(intervals: Iterable[tuple[float, float, str]], mode: str | None = None) -> list[tuple[float, float]]:
    """``intervals`` (of ``mode``, or any) as sorted, non-overlapping ``(start, end)`` spans."""
    out: list[tuple[float, float]] = []
    for a, b, m in sorted(intervals):
        if mode is not None and m != mode:
            continue
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _inside(ts: float, spans: Sequence[tuple[float, float]], starts: Sequence[float]) -> bool:
    """True when ``ts`` lies in one of the merged ``spans`` (``starts`` their start times): a bisection."""
    i = bisect_right(starts, ts) - 1
    return i >= 0 and ts <= spans[i][1]


def after_heat_present(runs: SourceRuns, source: str, now_ts: float, tail_s: float) -> bool:
    """True while a radiator / underfloor source that stopped heating still gives off the heat it stored (``tail_s``
    after its last heating run; a run still open in ``runs`` but no longer running ends now). Running itself is the
    caller's live read."""
    stored = runs.runs.get(source) or []
    if tail_s <= 0 or not stored or stored[-1][2] != "heat":
        return False
    end = now_ts if stored[-1][1] is None else float(stored[-1][1])
    return now_ts <= end + tail_s


def source_view(
    rows: Iterable[Mapping[str, Any]],
    runs: SourceRuns,
    source: str,
    *,
    tails: Mapping[str, float],
    now_ts: float,
) -> list[dict[str, Any]]:
    """The chart rows as ``source``'s learning sees them (a copy; rows are never changed in place).

    A row where the other source's heat is present gets ``learn_excl`` ``other_source`` (every fit masks it). For the
    second source its own reason (``second_source``) is dropped (its own heat is what it learns from), and rows from
    before the runs were recorded or inside a recording gap are masked (nothing says whose heat they hold)."""
    other = SOURCE_SECOND if source == SOURCE_MAIN else SOURCE_MAIN
    other_iv = _merged(runs.intervals(other, now_ts, tails.get(other, 0.0)))
    other_starts = [a for a, _b in other_iv]
    since = runs.since
    gaps = _merged((float(a), float(b), "") for a, b in runs.gaps)
    gap_starts = [a for a, _b in gaps]
    out: list[dict[str, Any]] = []
    for row in rows:
        ts = row_epoch(row)
        reasons = (
            {r for r in (row.get("learn_excl") or []) if isinstance(r, str) and r}
            if isinstance(row.get("learn_excl"), list)
            else set()
        )
        if source == SOURCE_SECOND:
            reasons.discard(REASON_SECOND_SOURCE)
            if since is None or ts is None or ts < since or _inside(ts, gaps, gap_starts):
                reasons.add(REASON_OTHER_SOURCE)
        if ts is not None and _inside(ts, other_iv, other_starts):
            reasons.add(REASON_OTHER_SOURCE)
        copy = dict(row)
        if reasons:
            copy["learn_excl"] = sorted(reasons)
        else:
            copy.pop("learn_excl", None)
        out.append(copy)
    return out


# ------------------------------------------------------------------------------------- both running: combined effect


@dataclass(frozen=True)
class BothStats:
    """Time with both sources running in one mode: ``runs`` separate times, ``hours`` in all, ``rate`` the measured
    combined rate (F/h, magnitude) net of the house's leak, or None when it could not be measured."""

    runs: int = 0
    hours: float = 0.0
    rate: float | None = None

    @property
    def learned(self) -> bool:
        """Enough both-running time to plan from the combined effect (see ``BOTH_MIN_RUNS`` / ``BOTH_MIN_HOURS``)."""
        return self.runs >= BOTH_MIN_RUNS and self.hours >= BOTH_MIN_HOURS and self.rate is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "runs": self.runs,
            "hours": round(self.hours, 2),
            "rate": None if self.rate is None else round(self.rate, 3),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> BothStats:
        if not isinstance(raw, Mapping):
            return cls()
        runs = raw.get("runs")
        return cls(
            runs=runs if isinstance(runs, int) and not isinstance(runs, bool) and runs > 0 else 0,
            hours=max(_num(raw.get("hours")) or 0.0, 0.0),
            rate=_num(raw.get("rate")),
        )


def _overlaps(
    a: Sequence[tuple[float, float, str]], b: Sequence[tuple[float, float, str]], mode: str
) -> list[tuple[float, float]]:
    """The spans where both ``a`` and ``b`` run ``mode``: a sweep over the two sorted, merged lists."""
    left, right = _merged(a, mode), _merged(b, mode)
    out: list[tuple[float, float]] = []
    i = j = 0
    while i < len(left) and j < len(right):
        lo, hi = max(left[i][0], right[j][0]), min(left[i][1], right[j][1])
        if hi > lo:
            out.append((lo, hi))
        if left[i][1] < right[j][1]:
            i += 1
        else:
            j += 1
    return out


_BOTH_IGNORED_REASONS = frozenset({REASON_SECOND_SOURCE, REASON_OTHER_SOURCE})


def both_stats(
    rows: Sequence[Mapping[str, Any]],
    runs: SourceRuns,
    mode: str,
    *,
    k_passive: float | None,
    now_ts: float,
) -> BothStats:
    """Measure the combined effect from the times both sources ran ``mode`` together (no after-heat).

    Each such time whose rate could be measured counts once toward ``runs`` and ``hours``: its clean readings span at
    least ``BOTH_MIN_RUN_S``, and its rate is the room's change from the first to the last of them, net of the leak
    toward the outdoor temperature (``dT/dt = k (T - T_out) + q``, ``k_passive`` negative). Rows another learning
    reason marks (paused, off, recalibration, fireplace) are left out. The combined rate is the duration-weighted mean;
    nothing counts without a finite ``k_passive`` (the shared house model has not learned its leak)."""
    if k_passive is None or not math.isfinite(k_passive):
        return BothStats()
    spans = _overlaps(runs.intervals(SOURCE_MAIN, now_ts), runs.intervals(SOURCE_SECOND, now_ts), mode)
    clean: list[tuple[float, float, float]] = []
    for row in rows:
        reasons = (
            {r for r in (row.get("learn_excl") or []) if isinstance(r, str)}
            if isinstance(row.get("learn_excl"), list)
            else set()
        )
        if reasons - _BOTH_IGNORED_REASONS:
            continue
        ts, indoor, outdoor = row_epoch(row), _num(row.get("indoor")), _num(row.get("outdoor"))
        if ts is not None and indoor is not None and outdoor is not None:
            clean.append((ts, indoor, outdoor))
    clean.sort()
    times = [c[0] for c in clean]
    n_runs, hours, weighted, weight = 0, 0.0, 0.0, 0.0
    for lo, hi in spans:
        if hi - lo < BOTH_MIN_RUN_S:
            continue
        inside = clean[bisect_left(times, lo) : bisect_right(times, hi)]
        if len(inside) < 2 or inside[-1][0] - inside[0][0] < BOTH_MIN_RUN_S:
            continue
        dt_h = (inside[-1][0] - inside[0][0]) / 3600.0
        slope = (inside[-1][1] - inside[0][1]) / dt_h
        gap = sum(c[1] - c[2] for c in inside) / len(inside)
        q = slope - k_passive * gap
        n_runs += 1
        hours += (hi - lo) / 3600.0
        weighted += (q if mode == "heat" else -q) * dt_h
        weight += dt_h
    rate = weighted / weight if weight > 0 and weighted > 0 else None
    return BothStats(runs=n_runs, hours=hours, rate=rate)


# --------------------------------------------------------------------------------------------------- planning


@dataclass(frozen=True)
class PlanningChoice:
    """Which source one mode is planned from.

    ``source``: ``main`` (nothing changes: the zone's own models), ``second`` (that source's model), or ``None`` when
    the mode has no source in use. ``basis`` says why: ``in_use``, ``slower`` (Both, combined effect not learned yet),
    ``combined`` (Both, learned: ``scale`` multiplies the planning source's rate to the measured combined rate)."""

    source: str | None
    basis: str = "in_use"
    scale: float = 1.0


def mode_rate(rates: Mapping[str, Any] | None, mode: str) -> float | None:
    """A mode's rate magnitude (F/h) from a rates dict (``RATE_KEYS``), None when unknown or zero."""
    if not rates:
        return None
    value = _num(rates.get(RATE_KEYS[mode][1]))
    return abs(value) if value is not None and value != 0 else None


def choose_planning(
    active: Sequence[str],
    mode: str,
    rates: Mapping[str, Mapping[str, Any] | None],
    both: BothStats | None = None,
) -> PlanningChoice:
    """The source ``mode`` is planned from. ``active`` are the sources in use for it (``main`` / ``second`` labels),
    ``rates`` each source's learned rates (None: not learned), ``both`` the measured combined effect.

    One source in use: that one. Both: the slower one (a source whose rate is not learned yet counts as the slower:
    planning then waits for it) until ``both`` is learned, then the slower source scaled to the measured combined
    rate, which is held between the faster source alone and the two rates added up."""
    labels = [s for s in SOURCES if s in active]
    if not labels:
        return PlanningChoice(None)
    if len(labels) == 1:
        return PlanningChoice(labels[0])
    r_main, r_second = mode_rate(rates.get(SOURCE_MAIN), mode), mode_rate(rates.get(SOURCE_SECOND), mode)
    if r_main is None or r_second is None:
        return PlanningChoice(SOURCE_MAIN if r_main is None else SOURCE_SECOND, "slower")
    slower = SOURCE_MAIN if r_main <= r_second else SOURCE_SECOND
    r_slow = min(r_main, r_second)
    if both is not None and both.learned and both.rate is not None:
        combined = min(max(both.rate, max(r_main, r_second)), r_main + r_second)
        return PlanningChoice(slower, "combined", combined / r_slow)
    return PlanningChoice(slower, "slower")


def model_rates(model_dict: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The rate scalars a stored v4 / radiator-underfloor model gives the decisions (``rates_from_house``), or None
    when it is missing or not usable."""
    if not isinstance(model_dict, Mapping) or model_dict.get("confidence", "none") == "none":
        return None
    house = model_dict.get("house")
    if not isinstance(house, Mapping):
        return None
    from .predictor_v4 import (  # noqa: PLC0415 - heavy, on use
        HOUSE_KEYS,
        NEAR_HOUSE_KEYS,
        VENT_HOUSE_KEYS,
        rates_from_house,
    )

    if any(_num(house.get(k)) is None for k in HOUSE_KEYS):
        return None
    fit = model_dict.get("fit")
    # Issue #1914: the ventilation terms are optional (a model saved before them, the radiator / underfloor model)
    # Issue #1986: so are a linked room zone's neighbour terms
    vent = {k: float(house[k]) for k in (*VENT_HOUSE_KEYS, *NEAR_HOUSE_KEYS) if _num(house.get(k)) is not None}
    return rates_from_house(
        {**{k: float(house[k]) for k in HOUSE_KEYS}, **vent},
        str(model_dict.get("confidence")),
        fit if isinstance(fit, Mapping) else None,
    )


def mode_learned(model_dict: Mapping[str, Any] | None, mode: str) -> bool:
    """True when a stored model learned ``mode``: usable, and its per-mode grade is ``low`` / ``ok`` (a model without
    per-mode grades counts as learned for both)."""
    if model_rates(model_dict) is None:
        return False
    assert model_dict is not None  # narrowing: model_rates returned a dict
    fit = model_dict.get("fit")
    modes = fit.get("modes") if isinstance(fit, Mapping) else None
    if not isinstance(modes, Mapping):
        return True
    record = modes.get(mode)
    grade = record.get("grade") if isinstance(record, Mapping) else None
    return grade in LEARNED_GRADES


def overlay_rates(
    base: Mapping[str, Any] | None,
    mode: str,
    source_rates: Mapping[str, Any] | None,
    scale: float = 1.0,
) -> dict[str, Any]:
    """``base`` with ``mode``'s rate keys taken from ``source_rates`` (times ``scale``); blanked (the "still learning"
    defaults) when the planning source has not learned the mode (``source_rates`` None)."""
    out = dict(base or {})
    k_key, f_key = RATE_KEYS[mode]
    k = _num(source_rates.get(k_key)) if source_rates else None
    if k is None:
        out[k_key] = None
        out[f_key] = None
        return out
    out[k_key] = k * scale
    out[f_key] = round(abs(k * scale), 2)
    return out


def overlay_house(
    main_dict: Mapping[str, Any],
    gains: Mapping[str, tuple[Mapping[str, Any], float]],
    *,
    heat_tau_e: float | None = None,
) -> dict[str, Any]:
    """A copy of the shared house model (the main source's v4 / radiator-underfloor model) with each mode's gain taken
    from its planning source's model (``gains[mode] = (model_dict, scale)``). A main radiator / underfloor model's
    ``tau_e`` becomes ``heat_tau_e`` (the heating planning source's own after-heat; its lower bound for forced air)."""
    out = dict(main_dict)
    house = dict(out.get("house") or {})
    for mode, (src, scale) in gains.items():
        key = GAIN_KEYS[mode]
        value = _num((src.get("house") or {}).get(key)) if isinstance(src.get("house"), Mapping) else None
        if value is not None:
            house[key] = value * scale
    if "tau_e" in house and heat_tau_e is not None:
        house["tau_e"] = heat_tau_e
    out["house"] = house
    return out


def model_tau_e(model_dict: Mapping[str, Any] | None) -> float | None:
    """A radiator / underfloor model's learned emitter time constant (hours), None for v4 or no usable model."""
    if model_rates(model_dict) is None:
        return None
    assert model_dict is not None  # narrowing: model_rates returned a dict
    return _num((model_dict.get("house") or {}).get("tau_e"))


def both_stats_all(
    rows: Sequence[Mapping[str, Any]], runs: SourceRuns, *, k_passive: float | None, now_ts: float
) -> dict[str, BothStats]:
    """:func:`both_stats` for each mode (blocking: run in the executor)."""
    return {mode: both_stats(rows, runs, mode, k_passive=k_passive, now_ts=now_ts) for mode in MODES}


def second_fit_payload(
    kind: str,
    *,
    rows: Sequence[Mapping[str, Any]],
    runs: SourceRuns,
    tails: Mapping[str, float],
    now: datetime,
    train_days: float | None,
    **fit_kwargs: Any,
) -> dict[str, Any]:
    """The worker payload of the second source's fit (blocking: the executor builds it, ``_process_job``).

    The same fit as the main source's (``v4_shadow`` / ``emitter_shadow.fit_job_payload``) on the second source's view
    of the same window: the rows where the main source's heat was present, and those from before the runs were
    recorded, are masked (:func:`source_view`)."""
    from . import emitter_shadow, v4_shadow  # noqa: PLC0415 - heavy modules, imported on use

    window = v4_shadow.window_chart_rows(list(rows), now, train_days, None) if train_days else list(rows)
    view = source_view(window, runs, SOURCE_SECOND, tails=tails, now_ts=now.timestamp())
    if kind == "v4":
        return v4_shadow.fit_job_payload(chart_entries=view, now=now, train_days=train_days, **fit_kwargs)
    return emitter_shadow.fit_job_payload(chart_entries=view, now=now, train_days=train_days, **fit_kwargs)
