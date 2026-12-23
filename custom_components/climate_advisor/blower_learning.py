"""Blower balancing learning: does running the furnace blower on its own even out the rooms? (Issue #1587, steps 4-5).

Occupant view: with **Blower Balancing Learning** on (the default), Climate Advisor watches every time the furnace
blower runs on its own (the thermostat's after-run fan, Fan Minimum Runtime, your own automations) and, while the home
is away, runs short blower tests. For each situation it learns whether the blower brings the rooms closer to their own
targets: "helps", "doesn't help" or "not known yet". The verdicts show on the Rooms panel and on the zone's Fan Status
sensor. With **Blower Balancing Runs** on too, it runs the blower to even out the rooms where it helps (step 5).
Spec: ``docs/rooms-spec.md`` ("Release 5", steps 4 and 5).

How a run is judged (all two-way: tuned in simulation):

* **The spread** is ``room_targets.balance_spread_f`` over the balancing rooms (in use only while someone is home; every
  balancing room while the home is away or on vacation, because nobody is in them), with each room's target taken as
  the zone's main sensor plus the room's target offset (``spread_samples``). The main sensor is where the thermostat
  holds the zone's target, so this measures how far the rooms are from their own targets *relative to the zone*, and the
  away setback or a wide comfort band cannot hide it.
* **The improvement** of one blower-only run is how much the spread fell during the run, minus how much it fell over a
  matched stretch with no blower (just before the run, else just after it), scaled to the run's length, so normal drift
  is not counted as help. A run is measured over at most ``MAX_MEASURED_S`` from its start.
* **Situations (contexts):** season (heating / cooling), any door or window open, and time since heating or cooling
  last ran (during the thermostat's after-run fan / under 30 minutes / 30 to 120 minutes / longer).
* **Verdict:** at least ``VERDICT_MIN_RUNS`` results, then "helps" when their average improvement is at least
  ``VERDICT_HELPS_F``, else "doesn't help". Vacation results are tagged and used only for a situation with no home or
  away result (the deep setback is not normal life).

Trial runs (``trial_refusal``): only while the home is away or on vacation, unless **Blower Tests While Home** is on
(then also at home, never in sleep hours, at most ``TRIAL_MAX_HOME_PER_DAY`` a day and only with a larger spread). The
first one about ``TRIAL_AWAY_DELAY_S`` after the home went away, at most one every ``TRIAL_GAP_S`` and
``TRIAL_MAX_PER_DAY`` a day, ``TRIAL_LENGTH_S`` each, only for a situation with no verdict yet, with heating and
cooling idle and the blower (the after-run fan included) off.

Balancing runs (step 5, ``balance_refusal``): with **Blower Balancing Runs** on too, while someone is home, when the
situation's verdict is "helps" and the in-use rooms are at least the zone's start spread apart, Climate Advisor runs the
blower on its own until the spread is under ``balance_stop_f`` (1 degF), at most ``BALANCE_MAX_S``, then waits
``BALANCE_GAP_S``. The same "helps and spread" rule, without the runs switch, drives the published
``binary_sensor.<zone>_blower_would_help_balance`` (``would_help``). A balancing run is measured like any other run
(source ``balance``).

Pure and hass-free: no Home Assistant imports, no I/O. Internal degrees F. The persisted shape is ``BlowerBalanceStore``
(state file key ``STATE_KEY``, versioned).
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .room_targets import Band, SpreadSample, balance_spread_f
from .time_utils import seconds_since

# ---------------------------------------------------------------------------
# Names (the context and verdict codes are shown on the Rooms panel and the Fan Status attribute)
# ---------------------------------------------------------------------------

STATE_KEY = "blower_balance"
STORE_VERSION = 1

SEASON_HEATING = "heating"
SEASON_COOLING = "cooling"
SEASONS = (SEASON_HEATING, SEASON_COOLING)

WINDOWS_CLOSED = "closed"
WINDOWS_OPEN = "open"
WINDOWS = (WINDOWS_CLOSED, WINDOWS_OPEN)

SINCE_AFTER_RUN = "after_run"
SINCE_UNDER_30 = "under_30"
SINCE_30_120 = "30_120"
SINCE_LONGER = "longer"
SINCES = (SINCE_AFTER_RUN, SINCE_UNDER_30, SINCE_30_120, SINCE_LONGER)

VERDICT_HELPS = "helps"
VERDICT_NO_HELP = "no_help"
VERDICT_UNKNOWN = "unknown"
VERDICTS = (VERDICT_HELPS, VERDICT_NO_HELP, VERDICT_UNKNOWN)

SOURCE_AFTER_RUN = "after_run"  # the thermostat's own fan after a heating or cooling run
SOURCE_MIN_RUNTIME = "min_runtime"  # Climate Advisor's Fan Minimum Runtime cycle
SOURCE_TRIAL = "trial"  # Climate Advisor's own blower test
SOURCE_OTHER = "other"  # anything else: the occupant, their automations, the thermostat's schedule
SOURCE_BALANCE = "balance"  # Climate Advisor's own balancing run (step 5)
SOURCES = (SOURCE_AFTER_RUN, SOURCE_MIN_RUNTIME, SOURCE_TRIAL, SOURCE_OTHER, SOURCE_BALANCE)

OCC_HOME = "home"
OCC_AWAY = "away"
OCC_VACATION = "vacation"
OCCUPANCIES = (OCC_HOME, OCC_AWAY, OCC_VACATION)

# ---------------------------------------------------------------------------
# Tunables (two-way: tuned in simulation, owner plan 2026-12-15)
# ---------------------------------------------------------------------------

VERDICT_MIN_RUNS = 5
VERDICT_HELPS_F = 0.5
RESULTS_KEPT = 20  # per situation: the verdict reads the newest results only, so it follows a changed house
AFTER_RUN_WINDOW_S = 120.0  # a blower run starting this soon after heating/cooling stopped is the after-run fan
MIN_RUN_S = 300.0  # shorter blower runs are not measured (too little time to move a room)
MAX_MEASURED_S = 1800.0  # a longer run is measured over its first 30 minutes (the balancing run limit)
MIN_START_SPREAD_F = 0.5  # nothing to even out below this: the run is not counted
STRETCH_MIN_FRACTION = 0.5  # a matched stretch at least half the run's length ...
STRETCH_MAX_FRACTION = 2.0  # ... and at most twice it
HISTORY_KEPT_S = 4 * 3600.0

TRIAL_LENGTH_S = 900.0
TRIAL_AWAY_DELAY_S = 600.0
TRIAL_GAP_S = 3600.0
TRIAL_MAX_PER_DAY = 6
TRIAL_MAX_HOME_PER_DAY = 3
TRIAL_SPREAD_AWAY_F = 1.0
TRIAL_SPREAD_HOME_F = 2.0
TRIAL_HVAC_IDLE_S = AFTER_RUN_WINDOW_S  # heating/cooling idle this long, so the after-run fan has had its chance

# Balancing runs (step 5): the start spread is the zone setting ``blower_balance_start_spread_f``
BALANCE_STOP_F = 1.0  # a run stops once the spread is under this (or under half the start spread, if smaller)
BALANCE_MAX_S = 1800.0  # at most 30 minutes per run
BALANCE_GAP_S = 1800.0  # then at least 30 minutes before the next one

_CONTEXT_SEP = "|"


# ---------------------------------------------------------------------------
# Situations
# ---------------------------------------------------------------------------


def since_bucket(minutes_since_hvac: float | None, *, after_run: bool) -> str:
    """The "time since heating or cooling last ran" part of a situation. Unknown (never seen) reads as longer."""
    if after_run:
        return SINCE_AFTER_RUN
    if minutes_since_hvac is None or not math.isfinite(minutes_since_hvac):
        return SINCE_LONGER
    if minutes_since_hvac < 30:
        return SINCE_UNDER_30
    if minutes_since_hvac <= 120:
        return SINCE_30_120
    return SINCE_LONGER


def context_key(season: str, windows_open: bool, since: str) -> str:
    """The situation's key, for example ``heating|closed|under_30``."""
    return _CONTEXT_SEP.join((season, WINDOWS_OPEN if windows_open else WINDOWS_CLOSED, since))


def parse_context_key(key: object) -> tuple[str, str, str] | None:
    """``(season, windows, since)`` of a valid key, else None."""
    if not isinstance(key, str):
        return None
    parts = key.split(_CONTEXT_SEP)
    if len(parts) != 3:
        return None
    season, windows, since = parts
    if season not in SEASONS or windows not in WINDOWS or since not in SINCES:
        return None
    return season, windows, since


ALL_CONTEXTS: tuple[str, ...] = tuple(
    context_key(season, windows == WINDOWS_OPEN, since) for season in SEASONS for windows in WINDOWS for since in SINCES
)


def season_of(thermostat_mode: str | None, last_hvac_mode: str | None) -> str | None:
    """The season of a run: the thermostat's heat or cool mode, else the mode that last ran; None when unknown."""
    if thermostat_mode == "heat":
        return SEASON_HEATING
    if thermostat_mode == "cool":
        return SEASON_COOLING
    if last_hvac_mode == "heat":
        return SEASON_HEATING
    if last_hvac_mode == "cool":
        return SEASON_COOLING
    return None


# ---------------------------------------------------------------------------
# The spread
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoomInput:
    """One room for the spread: its reading (None when it does not read), offset, priority, and whether it is in use
    and balancing now."""

    temp_f: float | None
    offset_f: float
    priority: str
    in_use: bool
    balancing: bool


def spread_samples(main_f: float, rooms: Iterable[RoomInput], *, away: bool) -> list[SpreadSample]:
    """The rooms that count, as ``SpreadSample`` with the target at the main sensor plus the room's offset.

    Balancing rooms that read; in use only while someone is home (``away`` False), every one while away or on vacation.
    """
    out: list[SpreadSample] = []
    for room in rooms:
        if not room.balancing or room.temp_f is None or not math.isfinite(room.temp_f):
            continue
        if not away and not room.in_use:
            continue
        target = main_f + room.offset_f
        out.append(SpreadSample(temp_f=room.temp_f, band=Band(target, target), priority=room.priority))
    return out


def relative_spread_f(main_f: float | None, rooms: Iterable[RoomInput], *, away: bool) -> float | None:
    """The spread the learning measures (degF), None without a main reading or a room that counts."""
    if main_f is None or not math.isfinite(main_f):
        return None
    return balance_spread_f(spread_samples(main_f, rooms, away=away))


# ---------------------------------------------------------------------------
# Results and verdicts
# ---------------------------------------------------------------------------


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class RunResult:
    """One measured blower-only run: how much it improved the spread beyond normal drift (degF; negative = worse)."""

    at: datetime
    improvement_f: float
    source: str
    occupancy: str

    def to_state(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat(),
            "imp": round(self.improvement_f, 2),
            "src": self.source,
            "occ": self.occupancy,
        }

    @classmethod
    def from_state(cls, raw: object) -> RunResult | None:
        if not isinstance(raw, Mapping):
            return None
        at = _parse_dt(raw.get("at"))
        imp = _finite(raw.get("imp"))
        src, occ = raw.get("src"), raw.get("occ")
        if at is None or imp is None or src not in SOURCES or occ not in OCCUPANCIES:
            return None
        return cls(at=at, improvement_f=imp, source=str(src), occupancy=str(occ))


@dataclass(frozen=True)
class Verdict:
    """A situation's verdict: the code, how many results it rests on, their mean improvement (degF) and whether only
    vacation results were used."""

    code: str
    runs: int
    mean_f: float | None
    vacation_only: bool


def verdict_of(results: Sequence[RunResult]) -> Verdict:
    """The verdict from a situation's results: home and away results; vacation ones only when there is no other."""
    primary = [r for r in results if r.occupancy != OCC_VACATION]
    pool = primary or [r for r in results if r.occupancy == OCC_VACATION]
    vacation_only = not primary and bool(pool)
    used = pool[-RESULTS_KEPT:]
    if not used:
        return Verdict(VERDICT_UNKNOWN, 0, None, False)
    mean = sum(r.improvement_f for r in used) / len(used)
    if len(used) < VERDICT_MIN_RUNS:
        return Verdict(VERDICT_UNKNOWN, len(used), mean, vacation_only)
    return Verdict(VERDICT_HELPS if mean >= VERDICT_HELPS_F else VERDICT_NO_HELP, len(used), mean, vacation_only)


# ---------------------------------------------------------------------------
# The persisted store (state file key ``blower_balance``)
# ---------------------------------------------------------------------------


@dataclass
class BlowerBalanceStore:
    """Everything the learning keeps across restarts (``to_state`` is the stored shape, version ``STORE_VERSION``).

    ``results``: per situation key, the newest ``RESULTS_KEPT`` results of each occupancy kind (home/away and vacation
    are capped separately, so many vacation results never push out the home ones). ``trial_day`` /
    ``trials_today`` / ``home_trials_today``: the local day and its trial counts. ``last_trial_at``: the last trial's
    start. ``last_hvac_mode`` / ``last_hvac_end``: the last heating or cooling run (heat / cool) and when it stopped
    (None while it runs or before any was seen). ``off_pending``: the thermostat a trial's blower-off is still owed to.
    """

    results: dict[str, list[RunResult]] = field(default_factory=dict)
    trial_day: str | None = None
    trials_today: int = 0
    home_trials_today: int = 0
    last_trial_at: datetime | None = None
    last_hvac_mode: str | None = None
    last_hvac_end: datetime | None = None
    off_pending: str | None = None

    def add(self, key: str, result: RunResult) -> None:
        """Record a result for a situation, keeping the newest ``RESULTS_KEPT`` of its kind."""
        if parse_context_key(key) is None:
            return
        listed = [*self.results.get(key, []), result]
        vacation = [r for r in listed if r.occupancy == OCC_VACATION][-RESULTS_KEPT:]
        other = [r for r in listed if r.occupancy != OCC_VACATION][-RESULTS_KEPT:]
        self.results[key] = sorted([*other, *vacation], key=lambda r: r.at)

    def verdict(self, key: str) -> Verdict:
        return verdict_of(self.results.get(key, []))

    def roll_day(self, day: str) -> None:
        """Start the trial counts afresh on a new local day."""
        if self.trial_day != day:
            self.trial_day = day
            self.trials_today = 0
            self.home_trials_today = 0

    def to_state(self) -> dict[str, Any]:
        return {
            "version": STORE_VERSION,
            "results": {key: [r.to_state() for r in listed] for key, listed in sorted(self.results.items()) if listed},
            "trial_day": self.trial_day,
            "trials_today": self.trials_today,
            "home_trials_today": self.home_trials_today,
            "last_trial_at": self.last_trial_at.isoformat() if self.last_trial_at else None,
            "last_hvac_mode": self.last_hvac_mode,
            "last_hvac_end": self.last_hvac_end.isoformat() if self.last_hvac_end else None,
            "off_pending": self.off_pending,
        }

    @classmethod
    def from_state(cls, raw: object) -> BlowerBalanceStore:
        """The stored learning; a fresh store for anything missing, malformed or of another version."""
        store = cls()
        if not isinstance(raw, Mapping) or raw.get("version") != STORE_VERSION:
            return store
        results = raw.get("results")
        if isinstance(results, Mapping):
            for key, listed in results.items():
                if parse_context_key(key) is None or not isinstance(listed, list):
                    continue
                for item in listed:
                    parsed = RunResult.from_state(item)
                    if parsed is not None:
                        store.add(str(key), parsed)
        day = raw.get("trial_day")
        store.trial_day = day if isinstance(day, str) else None
        for name in ("trials_today", "home_trials_today"):
            count = raw.get(name)
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                setattr(store, name, count)
        store.last_trial_at = _parse_dt(raw.get("last_trial_at"))
        mode = raw.get("last_hvac_mode")
        store.last_hvac_mode = mode if mode in ("heat", "cool") else None
        store.last_hvac_end = _parse_dt(raw.get("last_hvac_end"))
        pending = raw.get("off_pending")
        store.off_pending = pending if isinstance(pending, str) and pending.startswith("climate.") else None
        return store


# ---------------------------------------------------------------------------
# Measuring runs against a matched no-blower stretch
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sample:
    """The zone at one moment: the spread (None when it cannot be read), the blower, heating/cooling, any window open
    and a fireplace burning. ``left_out`` (Issue #1920): the fireplace room left out of the spread while the fire burns
    and its heat fades, else None; a run and its quiet stretch are compared only over the same rooms."""

    at: datetime
    spread_f: float | None
    blower: bool
    hvac: bool
    windows_open: bool
    fire: bool
    left_out: str | None = None

    @property
    def quiet(self) -> bool:
        """No blower, no heating or cooling, no fire, and a spread to read: a moment of a matched stretch."""
        return not self.blower and not self.hvac and not self.fire and self.spread_f is not None


@dataclass(frozen=True)
class RunStart:
    """What a blower-only run started with: when, its first sample, its situation, source and occupancy."""

    sample: Sample
    context: str
    source: str
    occupancy: str


@dataclass(frozen=True)
class Measured:
    """A measured run: its situation and the result to record, plus the facts the log line names."""

    context: str
    result: RunResult
    length_s: float
    start_spread_f: float
    end_spread_f: float
    drift_f: float
    stretch: str  # "before" or "after"


@dataclass(frozen=True)
class _ClosedRun:
    start: RunStart
    end: Sample
    ended_by_stop: bool


def _drift_over(first: Sample, last: Sample, length_s: float) -> float | None:
    """How much the spread fell from ``first`` to ``last``, scaled to ``length_s``."""
    span = (last.at - first.at).total_seconds()
    if span <= 0 or first.spread_f is None or last.spread_f is None:
        return None
    return (first.spread_f - last.spread_f) * length_s / span


class RunObserver:
    """Follows the zone's samples, opens a run when the blower starts on its own and measures it when it ends.

    ``observe`` is called with every sample (each 5-minute tick and every thermostat change), in time order, and
    returns what it measured plus why a run was dropped (``dropped``, for the log). In memory only: a run open at a
    restart is lost (the restart cuts it).
    """

    def __init__(self) -> None:
        self.history: deque[Sample] = deque()
        self.run: RunStart | None = None
        self._waiting: list[_ClosedRun] = []
        self.dropped: list[str] = []
        # a run measured at MAX_MEASURED_S while the blower keeps going: no new run opens until the blower stops
        self._long_run_blocks = False

    def _trim(self, now: datetime) -> None:
        horizon = now - timedelta(seconds=HISTORY_KEPT_S)
        while self.history and self.history[0].at < horizon:
            self.history.popleft()

    def _stretch_before(self, start: Sample, length_s: float) -> float | None:
        """The drift over the quiet stretch just before ``start`` (same windows), scaled to ``length_s``."""
        earliest = start.at - timedelta(seconds=length_s * STRETCH_MAX_FRACTION)
        latest = start.at - timedelta(seconds=length_s * STRETCH_MIN_FRACTION)
        target = start.at - timedelta(seconds=length_s)
        before = [s for s in self.history if s.at < start.at]
        best: Sample | None = None
        # walk back from the start while every moment is quiet and the windows did not change
        for sample in reversed(before):
            if not sample.quiet or sample.windows_open != start.windows_open or sample.left_out != start.left_out:
                break
            if sample.at < earliest:
                break
            if sample.at <= latest and (best is None or abs(sample.at - target) < abs(best.at - target)):
                best = sample
        if best is None:
            return None
        # the start sample itself is the blower's first moment: the quiet stretch ends at the sample before it
        quiet_end = before[-1] if before else None
        if quiet_end is None or quiet_end.spread_f is None:
            return None
        return _drift_over(best, quiet_end, length_s)

    def _stretch_after(self, end: Sample, samples: Sequence[Sample], length_s: float) -> tuple[str, float | None]:
        """``("wait", None)`` until the quiet stretch after ``end`` is long enough; ``("done", drift)`` then, or
        ``("drop", None)`` when it was cut (the blower, heating, cooling, a fire or a window)."""
        latest = end.at + timedelta(seconds=length_s * STRETCH_MAX_FRACTION)
        target = end.at + timedelta(seconds=length_s)
        for sample in samples:
            if sample.at <= end.at:
                continue
            if not sample.quiet or sample.windows_open != end.windows_open or sample.left_out != end.left_out:
                return "drop", None
            if sample.at >= target:
                if sample.at > latest:
                    return "drop", None
                return "done", _drift_over(end, sample, length_s)
        return "wait", None

    def _measure(self, closed: _ClosedRun, drift: float, stretch: str) -> Measured | None:
        start, end = closed.start, closed.end
        length_s = (end.at - start.sample.at).total_seconds()
        if start.sample.spread_f is None or end.spread_f is None:
            return None
        fell = start.sample.spread_f - end.spread_f
        improvement = fell - drift
        return Measured(
            context=start.context,
            result=RunResult(
                at=start.sample.at, improvement_f=improvement, source=start.source, occupancy=start.occupancy
            ),
            length_s=length_s,
            start_spread_f=start.sample.spread_f,
            end_spread_f=end.spread_f,
            drift_f=drift,
            stretch=stretch,
        )

    def _close(self, end: Sample, *, by_stop: bool) -> Measured | None:
        run = self.run
        self.run = None
        if run is None:
            return None
        length_s = (end.at - run.sample.at).total_seconds()
        if length_s < MIN_RUN_S:
            self.dropped.append(f"short run ({length_s:.0f}s)")
            return None
        if run.sample.spread_f is None or run.sample.spread_f < MIN_START_SPREAD_F:
            self.dropped.append("rooms already even at the start")
            return None
        if end.spread_f is None:
            self.dropped.append("no spread at the end")
            return None
        closed = _ClosedRun(start=run, end=end, ended_by_stop=by_stop)
        drift = self._stretch_before(run.sample, length_s)
        if drift is not None:
            return self._measure(closed, drift, "before")
        if by_stop:
            self._waiting.append(closed)  # matched with the quiet stretch after it, once it is long enough
            return None
        self.dropped.append("no quiet stretch before a run still going")
        return None

    def observe(self, sample: Sample, *, context: str | None, source: str, occupancy: str) -> list[Measured]:
        """Take one sample. ``context`` / ``source`` / ``occupancy``: what a run starting now would be (``context``
        None: the situation is unknown, so no run opens)."""
        self.dropped = []
        out: list[Measured] = []
        previous = self.history[-1] if self.history else None
        self.history.append(sample)
        self._trim(sample.at)
        # runs waiting for their after-stretch
        still: list[_ClosedRun] = []
        for closed in self._waiting:
            length_s = (closed.end.at - closed.start.sample.at).total_seconds()
            verdict, drift = self._stretch_after(closed.end, list(self.history), length_s)
            if verdict == "wait":
                still.append(closed)
            elif verdict == "done" and drift is not None:
                measured = self._measure(closed, drift, "after")
                if measured is not None:
                    out.append(measured)
            else:
                self.dropped.append("the quiet stretch after the run was cut")
        self._waiting = still
        blower_only = sample.blower and not sample.hvac
        if self.run is not None:
            run = self.run
            elapsed = (sample.at - run.sample.at).total_seconds()
            if sample.hvac or sample.fire or sample.windows_open != run.sample.windows_open:
                self.run = None
                self.dropped.append("heating, cooling, a fire or a window cut the run")
            elif sample.left_out != run.sample.left_out:
                self.run = None  # Issue #1920: the fireplace room left or rejoined the spread mid-run
                self.dropped.append("the fireplace room left or rejoined the rooms during the run")
            elif not sample.blower:
                measured = self._close(sample, by_stop=True)
                if measured is not None:
                    out.append(measured)
            elif elapsed >= MAX_MEASURED_S:
                measured = self._close(sample, by_stop=False)
                if measured is not None:
                    out.append(measured)
                self._long_run_blocks = True
            return out
        if not sample.blower:
            self._long_run_blocks = False
        # a run starts when the blower runs alone after a moment when it did not (off, or with heating/cooling: the
        # after-run fan); never on the first sample (after a restart the blower may be in the middle of a run)
        was_blower_only = previous is not None and previous.blower and not previous.hvac
        starts = blower_only and previous is not None and not was_blower_only and not sample.fire
        if starts and context is not None and not self._long_run_blocks:
            self.run = RunStart(sample=sample, context=context, source=source, occupancy=occupancy)
        return out


# ---------------------------------------------------------------------------
# Trial runs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrialInputs:
    """Everything the trial rule reads, gathered by the coordinator on the loop."""

    now: datetime
    learning_on: bool
    blower_usable: bool  # a forced-air thermostat with fan modes Climate Advisor can turn on and back off
    automation_on: bool  # not observe-only
    occupancy: str  # OCC_HOME / OCC_AWAY / OCC_VACATION (guest counts as home)
    away_since: datetime | None
    trials_when_home: bool
    in_sleep_window: bool
    hvac_running: bool
    blower_on: bool
    hvac_idle_s: float | None  # seconds since heating/cooling last stopped (None: never seen running)
    fire: bool
    blocked: str | None  # a fan rule or a Climate Advisor fan session that blocks the blower now
    spread_f: float | None
    context: str | None
    context_verdict: Verdict | None
    trials_today: int
    home_trials_today: int
    last_trial_at: datetime | None


def trial_refusal(inputs: TrialInputs) -> str | None:
    """Why a blower trial must not start now (a short reason for the log), or None to start one."""
    if not inputs.learning_on:
        return "learning off"
    if not inputs.blower_usable:
        return "no forced-air thermostat with usable fan modes"
    if not inputs.automation_on:
        return "observe only"
    home = inputs.occupancy == OCC_HOME
    if home and not inputs.trials_when_home:
        return "home"
    if home and inputs.in_sleep_window:
        return "sleep hours"
    if not home:
        since = inputs.away_since
        if since is None or seconds_since(since, now=inputs.now) < TRIAL_AWAY_DELAY_S:
            return "just left"
    if inputs.fire:
        return "fireplace burning"
    if inputs.blocked:
        return inputs.blocked
    if inputs.hvac_running:
        return "heating or cooling running"
    if inputs.blower_on:
        return "blower already running"
    if inputs.hvac_idle_s is not None and inputs.hvac_idle_s < TRIAL_HVAC_IDLE_S:
        return "heating or cooling just stopped"
    if inputs.trials_today >= TRIAL_MAX_PER_DAY:
        return "daily limit"
    if home and inputs.home_trials_today >= TRIAL_MAX_HOME_PER_DAY:
        return "daily limit at home"
    if inputs.last_trial_at is not None and seconds_since(inputs.last_trial_at, now=inputs.now) < TRIAL_GAP_S:
        return "a trial ran within the hour"
    if inputs.context is None:
        return "season not known"
    verdict = inputs.context_verdict
    # a vacation-only verdict is still tested while away (a home or away result replaces it)
    retest = verdict is not None and verdict.vacation_only and inputs.occupancy != OCC_VACATION
    if verdict is not None and verdict.code != VERDICT_UNKNOWN and not retest:
        return "verdict known"
    if inputs.spread_f is None:
        return "rooms not read"
    needed = TRIAL_SPREAD_HOME_F if home else TRIAL_SPREAD_AWAY_F
    if inputs.spread_f < needed:
        return "rooms even enough"
    return None


def verdict_summary(store: BlowerBalanceStore) -> dict[str, dict[str, Any]]:
    """Every situation's verdict for the panel and the attribute: ``{key: {verdict, runs, mean_f, vacation_only}}``."""
    out: dict[str, dict[str, Any]] = {}
    for key in ALL_CONTEXTS:
        verdict = store.verdict(key)
        out[key] = {
            "verdict": verdict.code,
            "runs": verdict.runs,
            "mean_f": round(verdict.mean_f, 2) if verdict.mean_f is not None else None,
            "vacation_only": verdict.vacation_only,
        }
    return out


# The situations a blower test can teach in any home: doors and windows closed (many homes never have them open for
# long), and not the thermostat's own after-run fan (a test waits until it has finished).
_TESTABLE_SINCES = (SINCE_UNDER_30, SINCE_30_120, SINCE_LONGER)


def tests_unfinished(store: BlowerBalanceStore, season: str | None) -> bool:
    """Whether blower tests still have something to teach this season (the "turn on Blower Tests While Home" hint).

    Only the season now counts: a summer situation still open in winter must not keep the hint up. A verdict learned on
    vacation only is still tested (``trial_refusal``), so it counts as unfinished. An unknown season: no hint."""
    if season is None:
        return False
    verdicts = (store.verdict(context_key(season, False, since)) for since in _TESTABLE_SINCES)
    return any(v.code == VERDICT_UNKNOWN or v.vacation_only for v in verdicts)


# ---------------------------------------------------------------------------
# Balancing runs and the "blower would help balance" signal (step 5)
# ---------------------------------------------------------------------------

# Why the signal is off although the rooms would even out (``WouldHelp.blocked_by``): the rules that keep the blower off
BLOCK_FIREPLACE = "fireplace"
BLOCK_HUMID_AIR = "humid_air_guard"
BLOCK_OUTDOOR_AIR = "outdoor_air"
BLOCK_FAN_RESTRICTION = "fan_restriction"
BLOCKS = (BLOCK_FIREPLACE, BLOCK_HUMID_AIR, BLOCK_OUTDOOR_AIR, BLOCK_FAN_RESTRICTION)

# ``binary_sensor.<zone>_blower_would_help_balance`` (unique id ``<entry_id>_blower_would_help_balance``; owner
# approved)
WOULD_HELP_KEY = "blower_would_help_balance"
# its attributes: the situation now, its verdict, the in-use rooms' spread and the start spread (both in the zone's
# unit, a difference), the rule keeping the blower off (a ``BLOCKS`` code) and whether Climate Advisor's own balancing
# run is running the blower now
ATTR_CONTEXT = "context"
ATTR_VERDICT = "verdict"
ATTR_SPREAD = "spread"
ATTR_START_SPREAD = "start_spread"
ATTR_BLOCKED_BY = "blocked_by"
ATTR_BALANCING = "balancing"


def balance_stop_f(start_spread_f: float) -> float:
    """The spread a balancing run stops under: ``BALANCE_STOP_F``, or half the start spread when that is smaller (a
    start spread set under 2 degF still leaves room to run)."""
    return min(BALANCE_STOP_F, start_spread_f / 2.0)


@dataclass(frozen=True)
class BalanceInputs:
    """Everything the balancing-run rule reads, gathered by the coordinator on the loop."""

    now: datetime
    learning_on: bool
    runs_on: bool
    blower_usable: bool  # a forced-air thermostat with fan modes Climate Advisor can turn on and back off
    automation_on: bool  # not observe-only
    occupancy: str  # OCC_HOME / OCC_AWAY / OCC_VACATION (guest counts as home)
    fire: bool
    blocked: str | None  # a fan rule, the occupant's fan override or hold, or a Climate Advisor fan session
    hvac_running: bool
    blower_on: bool
    hvac_idle_s: float | None  # seconds since heating/cooling last stopped (None: never seen running)
    spread_f: float | None  # the in-use balancing rooms' spread
    start_spread_f: float
    context: str | None
    context_verdict: Verdict | None
    last_balance_end: datetime | None


def balance_refusal(inputs: BalanceInputs) -> str | None:
    """Why a balancing run must not start now (a short reason for the log), or None to start one."""
    if not inputs.learning_on:
        return "learning off"
    if not inputs.runs_on:
        return "balancing runs off"
    if not inputs.blower_usable:
        return "no forced-air thermostat with usable fan modes"
    if not inputs.automation_on:
        return "observe only"
    if inputs.occupancy != OCC_HOME:
        return "nobody home"
    if inputs.fire:
        return "fireplace burning"
    if inputs.blocked:
        return inputs.blocked
    if inputs.hvac_running:
        return "heating or cooling running"
    if inputs.blower_on:
        return "blower already running"
    if inputs.hvac_idle_s is not None and inputs.hvac_idle_s < TRIAL_HVAC_IDLE_S:
        return "heating or cooling just stopped"
    if inputs.last_balance_end is not None and seconds_since(inputs.last_balance_end, now=inputs.now) < BALANCE_GAP_S:
        return "a balancing run ended within 30 minutes"
    if inputs.context is None:
        return "season not known"
    if inputs.context_verdict is None or inputs.context_verdict.code != VERDICT_HELPS:
        return "the blower is not known to help here"
    if inputs.spread_f is None:
        return "rooms not read"
    if inputs.spread_f < inputs.start_spread_f:
        return "rooms even enough"
    return None


@dataclass(frozen=True)
class WouldHelp:
    """The "blower would help balance" signal: ``on``, plus what it rests on (shown as the entity's attributes).

    ``verdict``: the situation's verdict code (None while the season is unknown); ``spread_f`` / ``start_spread_f``:
    the in-use rooms' spread and the zone's start spread (degF); ``blocked_by``: a ``BLOCKS`` code when a rule keeps
    the blower off, else None; ``running``: Climate Advisor's own balancing run is running the blower now."""

    on: bool
    context: str | None
    verdict: str | None
    spread_f: float | None
    start_spread_f: float
    blocked_by: str | None
    running: bool


def would_help(
    *,
    occupancy: str,
    context: str | None,
    verdict: Verdict | None,
    spread_f: float | None,
    start_spread_f: float,
    blocked_by: str | None,
    running: bool,
    was_on: bool,
) -> WouldHelp:
    """On while someone is home, the situation's verdict is "helps", no rule keeps the blower off and the in-use rooms
    are at least the start spread apart; once on it stays on until the spread is under ``balance_stop_f`` (the same
    rule a balancing run follows). Whether Climate Advisor's own runs are switched on does not matter."""
    helps = verdict is not None and verdict.code == VERDICT_HELPS
    threshold = balance_stop_f(start_spread_f) if (was_on or running) else start_spread_f
    on = (
        occupancy == OCC_HOME
        and helps
        and blocked_by is None
        and spread_f is not None
        and math.isfinite(spread_f)
        and spread_f >= threshold
    )
    return WouldHelp(
        on=on,
        context=context,
        verdict=verdict.code if verdict is not None else None,
        spread_f=spread_f,
        start_spread_f=start_spread_f,
        blocked_by=blocked_by,
        running=running,
    )
