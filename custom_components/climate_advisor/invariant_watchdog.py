"""Hard system invariants that must never be violated (Issue #749).

Deliberately minimal — this is NOT a general validation framework. It holds a small,
explicit list of absolute system states, each checked by a pure function over
**ground-truth** inputs only (live sensor/thermostat reads), never internal automation
bookkeeping (override flags, grace flags, session flags). Ground truth is the point: the
2026-08-22 incident that motivated this module (Issue #739/#748 — the AC and the
whole-house fan running simultaneously) happened while CA's own internal bookkeeping
(``fan_owner.override_active``, ``fan_owner.remote_timer_hours``) was entirely self-consistent. Only a
check that ignores that bookkeeping and reads the physical world directly can catch the next
bug of this shape, whatever its internal cause turns out to be.

This module detects and alerts only. It never issues a corrective command — the automation
engine's own command-layer fixes (e.g. ``fan_owner.deactivate()``/``fan_owner.suppress_hvac()``)
are the sole enforcement path for the invariants checked here. A violation firing after such
a fix has landed is itself a signal that something new needs investigating, not something to
silently paper over with a second, independent enforcement path (this codebase has been bitten
before by two parallel copies of the same rule drifting out of sync).

Household promises (Issue #1128): the second half of this module (``PROMISES``,
``run_promise_checks``) holds the broader "household promises" — pure checks over an immutable
``PromiseInput`` built by ``promise_journal.PromiseJournal``. Same ground-truth rule, with ONE
amendment dated 2026-10-29 (user-approved): promise 4 (``override_respected``) may also read
CA's own override/grace *events* (``Episode``/``Mark``), because it is a promise about CA keeping
its own word. Every other promise reads only ground truth: thermostat/fan readings and the
service commands CA actually issued.

Promise 9 (``whf_sealed``, Issue #1144) was added with the owner's sign-off: rule 1 ("the
whole-house fan never runs on a sealed house, off within 30 s even under a manual or RF override")
was declared authoritative on 2026-10-31.

Promise 7 (``comfort_kept``) has ONE named exception, the thermostat's own deadband, signed off by the owner in
Issue #1260 on 2026-11-02 (``_p7_thermostat_deadband``): "...except while the thermostat itself is in the matching
mode, idle, set at or inside the band edge, and the room is within 2.5°F of both that edge and the thermostat's own
setpoint (the thermostat's own deadband)." It reads ground-truth ``Reading`` fields only, so it is
not an amendment to the rule above; ``P7_SLACK_F`` and every other promise are unchanged by it.

Changing the invariant set (adding, removing, or loosening a check) is treated the same as
this project's LOCKED golden-scenario policy (see CLAUDE.md's "Golden Simulation Test
Policy"): it requires explicit human review — show the proposed invariant in human-readable
form, confirm it represents a genuine hard constraint, only then land it. Do not add a new
entry to ``INVARIANTS`` without that sign-off.
"""

from __future__ import annotations

import logging
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from . import i18n
from .awake_schedule import SleepPlan
from .comfort_periods import ComfortPeriod, live_periods
from .const import (
    COMFORT_FAMILY_RECENCY_WINDOW_MIN_MAX,
    COMFORT_FAMILY_RECENCY_WINDOW_MIN_MIN,
    CONF_COMFORT_DEADBAND_COLD_F,
    CONF_COMFORT_DEADBAND_COOL_F,
    CONF_COMFORT_DEADBAND_HOT_F,
    CONF_COMFORT_DEADBAND_MILD_F,
    CONF_COMFORT_DEADBAND_WARM_F,
    CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN,
    CONF_FAN_MODE,
    CONF_SLEEP_COOL,
    CONF_SLEEP_HEAT,
    CONF_TEMP_UNIT,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_DEADBAND_COLD_F,
    DEFAULT_COMFORT_DEADBAND_COOL_F,
    DEFAULT_COMFORT_DEADBAND_HOT_F,
    DEFAULT_COMFORT_DEADBAND_MILD_F,
    DEFAULT_COMFORT_DEADBAND_WARM_F,
    DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_SLEEP_COOL,
    DEFAULT_SLEEP_HEAT,
    DEFAULT_THRESHOLD_MILD,
    DEFAULT_THRESHOLD_WARM,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_WHOLE_HOUSE,
)
from .hvac_action import hvac_action_word, is_hvac_compressor_active
from .promise_journal import JOURNAL_MAX_AGE, NAT_VENT_END_KINDS, Command, Episode, Mark, PromiseInput, Reading, RunKey
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, schedule_time, sleep_plan
from .thermostat_profile import fan_command_starts_blower

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class InvariantViolation:
    """A single hard-invariant violation, ready to log/notify/surface."""

    name: str
    detail: str  # English (records, logs); ``detail_msg`` is the translatable form (Issue #1341)
    detail_msg: i18n.Msg | None = None


def check_ac_whf_mutex(
    *,
    hvac_action: str | None,
    whf_physically_on: bool | None,
    fan_mode: str,
) -> InvariantViolation | None:
    """AC and the whole-house fan must never both be physically active at once.

    Scoped to ``FAN_MODE_WHOLE_HOUSE``/``FAN_MODE_BOTH`` archetypes only —
    ``FAN_MODE_HVAC`` coexists with the compressor by design (that fan IS the thermostat's
    own blower, not a whole-house fan fighting it for outdoor air exchange). See
    docs/08-COMPUTATION-REFERENCE.md's WHF-vs-HVAC-fan distinct-physics note.

    Args:
        hvac_action: The thermostat's live ``hvac_action`` attribute (ground truth —
            "heating"/"cooling"/"fan"/"idle"/"off"/etc.), not the commanded ``hvac_mode``.
        whf_physically_on: The WHF's live physical state (ground truth, e.g. from
            ``coordinator.fan.physical_state()``). ``None`` means unknown (fan state
            feedback not configured/available) — a violation cannot be confirmed without a
            physical read, so this returns no violation rather than guessing.
        fan_mode: The configured ``CONF_FAN_MODE`` value.
    """
    if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
        return None
    if whf_physically_on is not True:
        return None
    if hvac_action is None:
        return None
    if not is_hvac_compressor_active(hvac_action):
        return None
    _msg = i18n.Msg("notify.invariant_ac_whf_mutex", hvac_action=hvac_action_word(hvac_action))
    return InvariantViolation(
        name="ac_whf_mutex",
        detail=i18n.render_en(_msg),
        detail_msg=_msg,
    )


# Deliberately a flat list, not a registry/plugin system — add a new entry only with the
# explicit human sign-off described in this module's docstring.
INVARIANTS = [check_ac_whf_mutex]


def run_invariant_checks(
    *,
    hvac_action: str | None,
    whf_physically_on: bool | None,
    fan_mode: str,
) -> list[InvariantViolation]:
    """Run every registered hard invariant and return any violations found.

    Cheap, synchronous, pure dict/attribute lookups only — safe to call every coordinator
    update cycle with no executor offload.
    """
    violations = []
    for check in INVARIANTS:
        violation = check(hvac_action=hvac_action, whf_physically_on=whf_physically_on, fan_mode=fan_mode)
        if violation is not None:
            violations.append(violation)
    return violations


# ═══════════════════════════════════════════════════════════════════════════════
# Household promises (Issue #1128, Step 3) — pure checks over PromiseInput
# ═══════════════════════════════════════════════════════════════════════════════

SEVERITY_HARD = "hard"
SEVERITY_WARNING = "warning"
LEVEL_LOG = "log"
LEVEL_ALERT = "alert"
KIND_EVENT = "event"
KIND_STATE = "state"
SCOPE_HOME = "home"
SCOPE_TEST = "test"

Evidence = tuple[tuple[str, "str | float | bool | None"], ...]


@dataclass(frozen=True)
class PromiseNumbers:
    """Every tunable promise number, in one place. Each is looser than production (design 3.1).

    ``tests/test_promise_numbers.py`` walks the legal configuration grid and fails if a promise
    ever becomes stricter than production's own allowance.
    """

    P1_WINDOW_MIN: float = 120.0  # = default recency window; effective = min(this, configured) - slack
    P1_SHALLOW_F: float = 2.0  # = default tolerance; effective = min(this, smallest configured) - slack
    READING_SLACK_F: float = 0.5  # whole-degree thermostat readings
    TIME_SLACK_MIN: float = 5.0  # timer jitter
    P1_NATIVE_MARGIN_F: float = 3.0  # forecast-high gate margin around the day-type thresholds
    P1_OCCUPANT_EXCUSE_MIN: float = 30.0
    P4_REVERSAL_SETPOINT_F: float = 2.0  # production's setpoint-match tolerance is 1.0
    P4_MIN_EARLY_END_S: float = 60.0
    P4_START_SLACK_S: float = 10.0
    P4_END_SLACK_S: float = 5.0
    # Issue #1144 rule 2 (newest occupant action wins): the HVAC-off Climate Advisor sends when the occupant turns the
    # fan on after their own thermostat change follows the fan-on within production's 30 s bound; 60 s is looser.
    P4_RULE2_SUPPRESS_S: float = 60.0
    # Issue #1624 (owner rule 2026-11-20): switching automation back on only has to settle the house in a good state.
    # The rule-2 HVAC-off it sends while the occupant's whole-house fan runs follows the re-enable within production's
    # immediate ``automation_enabled`` check; 60 s is looser.
    P4_REENABLE_SETTLE_S: float = 60.0
    # A command older than this has been through at least one promise check (the 5-minute heartbeat, with slack).
    P4_REJUDGE_AFTER_MIN: float = 15.0
    P5_BLIND_CONTINUE_MIN: float = 35.0  # production auto-stops at 30 min
    # Issue #1144: owner rule 1 -- the whole-house fan is off within 30 s of running on a sealed house. Production's
    # worst case is a 10 s settle + the 15 s tick + the 5 s on/off dance of a one-way transmitter; the promise counts
    # 30 s AFTER the 10 s settle, so it is looser than production.
    P9_WHF_SEALED_S: float = 30.0
    P9_WHF_SETTLE_S: float = 10.0
    P6_MAX_FLIPS: int = 2
    P6_WINDOW_MIN: float = 60.0
    P6_OCCUPANT_EXCUSE_MIN: float = 5.0
    # Issue #1368 (P10 heat_cool_settles, owner thrashed-controls rule G2 "it settles"): more than this many
    # heat<->cool switches COMMANDED by Climate Advisor inside the window is a thrash. Calibrated on generated days
    # (docs/household-promises-spec.md, P10). The window is the journal's own 3 h evidence age, so it works at home.
    P10_MAX_SWITCHES: int = 2
    P10_WINDOW_MIN: float = 180.0
    P7_MAX_MIN: float = 45.0
    P7_SLACK_F: float = 1.0  # applies to every state OUTSIDE the thermostat-deadband exception below
    # Issue #1260 (owner-approved 2026-11-02): while the thermostat is in the matching mode, idle, set at or inside
    # the band edge, the room may sit this far past the edge, and no further than this from that setpoint, without it
    # counting (the thermostat's own deadband).
    # A fixed constant, not the learned swing. tests/test_promise_numbers.py holds it >= production's
    # COMFORT_SWING_TOLERANCE_MAX_F and proves the exception never looser than that cap.
    P7_THERMOSTAT_DEADBAND_F: float = 2.5
    P7_MAX_GAP_MIN: float = 35.0
    P7_AGGRESSIVE_WIDEN_F: float = 2.0
    P7_OVERSHOOT_EXPLAINED_F: float = 5.0
    P7_OVERSHOOT_WINDOW_MIN: float = 120.0
    P7_EXCLUSION_MIN: float = 60.0
    TRANSITION_MIN: float = 60.0  # sleep/wake boundary band where the extreme of both values is used
    OCCUPANT_ECHO_S: float = 45.0  # cloud thermostats echo a CA command ~25 s later (#1049)
    OCCUPANT_AFTER_S: float = 5.0
    OCCUPANT_SETPOINT_F: float = 0.5


NUMBERS = PromiseNumbers()


def _num(config: dict[str, Any], key: str, default: float) -> float:
    val = config.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return float(default)
    return float(val)


def _parse_minute(value: Any) -> int | None:
    """'HH:MM[:SS]' -> minute of day; malformed -> None."""
    if not isinstance(value, str):
        return None
    parts = value.split(":")
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError, IndexError:
        return None
    if not (0 <= h < 24 and 0 <= m < 60):
        return None
    return h * 60 + m


@dataclass(frozen=True)
class PromiseConfig:
    """Raw-config view the promises need. Never imports the engine or its band helpers."""

    fan_mode: str = FAN_MODE_DISABLED
    comfort_heat: float = float(DEFAULT_COMFORT_HEAT)
    comfort_cool: float = float(DEFAULT_COMFORT_COOL)
    sleep_heat: float = float(DEFAULT_SLEEP_HEAT)
    sleep_cool: float = float(DEFAULT_SLEEP_COOL)
    # Issue #2004: the comfort period in force at an instant (None: the zone has none)
    period_at: Callable[[datetime], ComfortPeriod | None] | None = None
    sleep_minute: int | None = None
    wake_minute: int | None = None
    sleep_plan: SleepPlan | None = None  # Issue #2008: with an awake schedule, each date's own times
    aggressive_savings: bool = False
    tolerances_f: tuple[float, ...] = (
        DEFAULT_COMFORT_DEADBAND_HOT_F,
        DEFAULT_COMFORT_DEADBAND_WARM_F,
        DEFAULT_COMFORT_DEADBAND_MILD_F,
        DEFAULT_COMFORT_DEADBAND_COOL_F,
        DEFAULT_COMFORT_DEADBAND_COLD_F,
    )
    recency_window_min: float = DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN
    threshold_mild: float = float(DEFAULT_THRESHOLD_MILD)
    threshold_warm: float = float(DEFAULT_THRESHOLD_WARM)
    temp_unit: str = "fahrenheit"
    p2_min_overlap_s: float = 0.0
    # Issue #1144: test worlds excuse an AC/fan overlap while automation is off (Climate Advisor commands nothing
    # then). Production's alert path passes False: it keeps alerting the occupant exactly as before.
    p2_excuse_observe_only: bool = True

    @classmethod
    def from_config(
        cls, config: dict[str, Any], *, p2_min_overlap_s: float = 0.0, p2_excuse_observe_only: bool = True
    ) -> PromiseConfig:
        """Build the promise view of ``config``. ``p2_min_overlap_s`` is the AC/fan overlap P2 ignores.

        Default 0 (every test world keeps its strictness); production passes
        ``const.AC_WHF_OVERLAP_TOLERANCE_S`` (Issue #1144) so a thermostat's seconds-long equipment-report lag
        after the HVAC-off command is not an alert.
        """
        config = config if isinstance(config, dict) else {}
        tol_keys = (
            (CONF_COMFORT_DEADBAND_HOT_F, DEFAULT_COMFORT_DEADBAND_HOT_F),
            (CONF_COMFORT_DEADBAND_WARM_F, DEFAULT_COMFORT_DEADBAND_WARM_F),
            (CONF_COMFORT_DEADBAND_MILD_F, DEFAULT_COMFORT_DEADBAND_MILD_F),
            (CONF_COMFORT_DEADBAND_COOL_F, DEFAULT_COMFORT_DEADBAND_COOL_F),
            (CONF_COMFORT_DEADBAND_COLD_F, DEFAULT_COMFORT_DEADBAND_COLD_F),
        )
        window = _num(config, CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN, DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN)
        window = min(max(window, COMFORT_FAMILY_RECENCY_WINDOW_MIN_MIN), COMFORT_FAMILY_RECENCY_WINDOW_MIN_MAX)
        return cls(
            fan_mode=str(config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)),
            comfort_heat=_num(config, "comfort_heat", DEFAULT_COMFORT_HEAT),
            comfort_cool=_num(config, "comfort_cool", DEFAULT_COMFORT_COOL),
            period_at=live.active if (live := live_periods(config)) is not None else None,
            sleep_heat=_num(config, CONF_SLEEP_HEAT, DEFAULT_SLEEP_HEAT),
            sleep_cool=_num(config, CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL),
            sleep_minute=_parse_minute(schedule_time(config, CONF_SLEEP_TIME)),
            wake_minute=_parse_minute(schedule_time(config, CONF_WAKE_TIME)),
            sleep_plan=sleep_plan(config),
            aggressive_savings=bool(config.get("aggressive_savings", False)),
            tolerances_f=tuple(_num(config, k, d) for k, d in tol_keys),
            recency_window_min=window,
            threshold_mild=_num(config, "threshold_mild", DEFAULT_THRESHOLD_MILD),
            threshold_warm=_num(config, "threshold_warm", DEFAULT_THRESHOLD_WARM),
            temp_unit=str(config.get(CONF_TEMP_UNIT, "fahrenheit")),
            p2_min_overlap_s=float(p2_min_overlap_s),
            p2_excuse_observe_only=bool(p2_excuse_observe_only),
        )

    # ── promise-owned sleep window (midnight wrap; malformed -> never asleep) ──
    def in_sleep(self, t: datetime) -> bool:
        if self.sleep_plan is not None:
            return self.sleep_plan.in_sleep(t)
        if self.sleep_minute is None or self.wake_minute is None:
            return False
        m = t.hour * 60 + t.minute
        s, w = self.sleep_minute, self.wake_minute
        if s == w:
            return False
        return (s <= m < w) if s < w else (m >= s or m < w)

    def in_transition(self, t: datetime, minutes: float = NUMBERS.TRANSITION_MIN) -> bool:
        if self.sleep_plan is not None:
            at, near = t.replace(second=0, microsecond=0), timedelta(minutes=minutes)
            return bool(self.sleep_plan.events(at - near, at + near))
        if self.sleep_minute is None or self.wake_minute is None:
            return False
        m = t.hour * 60 + t.minute
        for b in (self.sleep_minute, self.wake_minute):
            d = abs(m - b)
            if min(d, 1440 - d) <= minutes:
                return True
        return False

    def _comforts(self, t: datetime, key: str, saved: float) -> list[float]:
        """The comfort temperatures that count at ``t``: the one in force, and near a comfort period's start or end
        both sides of it, as around bedtime and wake-up (Issue #2004)."""
        if self.period_at is None:
            return [saved]
        step = NUMBERS.TRANSITION_MIN / 4
        found = [self.period_at(t + timedelta(minutes=step * i)) for i in range(-4, 5)]
        return [p.value(key) if p is not None else saved for p in found]

    def _heats(self, t: datetime) -> list[float]:
        return self._comforts(t, "comfort_heat", self.comfort_heat)

    def _cools(self, t: datetime) -> list[float]:
        return self._comforts(t, "comfort_cool", self.comfort_cool)

    def floor_hi(self, t: datetime) -> float:
        if self.in_transition(t):
            return max(*self._heats(t), self.sleep_heat)
        return self.sleep_heat if self.in_sleep(t) else max(self._heats(t))

    def ceiling_lo(self, t: datetime) -> float:
        if self.in_transition(t):
            return min(*self._cools(t), self.sleep_cool)
        return self.sleep_cool if self.in_sleep(t) else min(self._cools(t))

    def floor_lo(self, t: datetime) -> float:
        if self.in_transition(t):
            return min(*self._heats(t), self.sleep_heat)
        return self.sleep_heat if self.in_sleep(t) else min(self._heats(t))

    def ceiling_hi(self, t: datetime) -> float:
        if self.in_transition(t):
            return max(*self._cools(t), self.sleep_cool)
        return self.sleep_cool if self.in_sleep(t) else max(self._cools(t))

    # ── effective P1 numbers (looser than production by construction) ──────────
    def p1_dip_limit_f(self) -> float:
        """Flag only a dip shallower than this (production holds up to the smallest tolerance)."""
        smallest = min(self.tolerances_f) if self.tolerances_f else NUMBERS.P1_SHALLOW_F
        return min(NUMBERS.P1_SHALLOW_F, smallest) - NUMBERS.READING_SLACK_F

    def p1_window_min(self) -> float:
        """Look back this far for the opposite equipment (production's window is the configured one)."""
        return min(NUMBERS.P1_WINDOW_MIN, self.recency_window_min) - NUMBERS.TIME_SLACK_MIN


@dataclass(frozen=True, slots=True)
class Hit:
    """One broken promise, ready to log / event / assert."""

    promise: str
    ts: datetime
    key: str
    detail: str  # English (records, logs); ``msg`` is the translatable form (Issue #1341)
    evidence: Evidence = ()
    kind: str = KIND_EVENT
    msg: i18n.Msg | None = None


def _detail(msg: i18n.Msg) -> dict[str, Any]:
    """The ``detail`` (English, for records) and ``msg`` (translatable) fields of a ``Hit``, from one ``Msg``."""
    return {"detail": i18n.render_en(msg), "msg": msg}


EXCUSED_BY_THERMOSTAT_DEADBAND = "thermostat_deadband"
# Issue #1537: P7 time not judged because the thermostat does not report hvac_action, so whether its equipment was
# already correcting the room is unknown (owner decision 2026-11-13: never infer it from mode or temperature).
EXCUSED_BY_EQUIPMENT_UNKNOWN = "equipment_unknown"


@dataclass(frozen=True, slots=True)
class Excused:
    """Time a promise did NOT count because a named, owner-approved exception applied (Issue #1260).

    Never a hit: it is recorded beside hits (journal stats, probe report, nightly summary) so a rise in excused
    time is visible instead of disappearing.
    """

    promise: str
    ts: datetime
    key: RunKey
    excused_by: str
    minutes: float
    evidence: Evidence = ()
    # Issue #1262: the excused spans themselves ((start, end), time-ordered, non-overlapping), so a consumer counts
    # each minute once however far the evidence window slides. ``minutes`` is only what the window still shows.
    intervals: tuple[tuple[datetime, datetime], ...] = ()


@dataclass(frozen=True, slots=True)
class OccupantAction:
    ts: datetime
    target: str  # "thermostat" | "fan"
    what: str  # "mode" | "setpoint" | "fan"
    fan_on: bool | None = None  # for what == "fan": the fan's new physical state


def _mins(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds() / 60.0


def _ev(**kw: Any) -> Evidence:
    return tuple((k, round(v, 2) if isinstance(v, float) else v) for k, v in kw.items())


def equipment(r: Reading) -> str | None:
    """'heating' | 'cooling' | 'idle' | 'fan' | None (unknown), from the thermostat's reported ``hvac_action`` only.

    Issue #1537 (owner decision 2026-11-13: never infer heating/cooling from mode, fan, a missing action or room
    temperature): a thermostat that does not report ``hvac_action`` has UNKNOWN equipment state, whatever its mode,
    setpoint and room reading (it used to be guessed from them with a 0.5 F swing, and mode Off read as idle). The
    checks that read this say what they do with unknown: P1 does not judge an edge it cannot see; P7 records the
    time as ``equipment_unknown`` instead of judging it, while the live mode is one that could be correcting it.
    """
    a = r.hvac_action
    if a:
        a = a.lower()
        if a in ("heating", "cooling", "fan"):
            return a
        if a in ("idle", "off"):
            return "idle"
    return None


# One-entry memo: the window is an immutable snapshot, and four promises ask the same question of
# it, so run_promise_checks pays for it once per tick. Identity (``is``), never equality.
_OCC_MEMO: tuple[PromiseInput | None, list[OccupantAction]] = (None, [])


def occupant_actions(inp: PromiseInput) -> list[OccupantAction]:
    """Mode / setpoint / fan changes between consecutive readings with no matching CA command nearby.

    Needs only readings and commands, so production and tests derive the same occupant actions
    without trusting CA's own override detection. Treat the returned list as read-only (it is
    shared by every check of the same input).
    """
    global _OCC_MEMO
    if _OCC_MEMO[0] is inp:
        return _OCC_MEMO[1]
    out = _compute_occupant_actions(inp)
    _OCC_MEMO = (inp, out)
    return out


def _any_in_span(sorted_ts: list[datetime], ts: datetime, span: timedelta, *, inclusive: bool) -> bool:
    """True when some stamp ``s`` has ``0 <= ts - s <= span`` (``< span`` when not inclusive)."""
    hi = bisect_right(sorted_ts, ts)  # stamps <= ts
    if hi == 0:
        return False
    newest = sorted_ts[hi - 1]
    return (ts - newest) <= span if inclusive else (ts - newest) < span


def _rewrote_the_other_family(c: Command, rs: Sequence[Reading], i: int) -> bool:
    """True when CA's command cannot be what changed the mode at ``rs[i]`` (Issue #2144).

    CA wrote heat (or cool) to a thermostat that already read heat (cool), and the change is to the opposite family:
    a rewrite of the mode it was in has no mode echo, so the occupant pressed it, however soon after. Any other command
    near the change still explains it: one that changed the mode may bounce on a cloud thermostat.
    """
    wrote = (c.mode or "").lower()
    now_reads = (rs[i].hvac_mode or "").lower()
    if wrote not in _P10_FAMILIES or now_reads not in _P10_FAMILIES or wrote == now_reads:
        return False
    before = next((r for r in reversed(rs[:i]) if r.ts <= c.ts and r.hvac_mode is not None), None)
    return before is not None and (before.hvac_mode or "").lower() == wrote


def _compute_occupant_actions(inp: PromiseInput) -> list[OccupantAction]:
    ca_by_target: dict[str, list[Command]] = {}
    for c in inp.commands:
        if c.origin == "ca":
            ca_by_target.setdefault(c.target, []).append(c)
    for cmds in ca_by_target.values():
        cmds.sort(key=lambda c: c.ts)
    echo = timedelta(seconds=NUMBERS.OCCUPANT_ECHO_S)
    after = timedelta(seconds=NUMBERS.OCCUPANT_AFTER_S)
    out: list[OccupantAction] = []
    rs = inp.readings
    for i in range(1, len(rs)):
        prev, cur = rs[i - 1], rs[i]
        changes: list[tuple[str, str]] = []
        if prev.hvac_mode is not None and cur.hvac_mode is not None and prev.hvac_mode != cur.hvac_mode:
            changes.append(("thermostat", "mode"))
        if (
            prev.setpoint_f is not None
            and cur.setpoint_f is not None
            and abs(prev.setpoint_f - cur.setpoint_f) >= NUMBERS.OCCUPANT_SETPOINT_F
        ):
            changes.append(("thermostat", "setpoint"))
        if prev.fan_on is not None and cur.fan_on is not None and prev.fan_on != cur.fan_on:
            changes.append(("fan", "fan"))
        for target, what in changes:
            cmds = ca_by_target.get(target, [])
            i0 = bisect_left(cmds, cur.ts - echo, key=lambda c: c.ts)
            near = [c for c in cmds[i0:] if c.ts <= cur.ts + after]
            if what == "mode":
                near = [c for c in near if not _rewrote_the_other_family(c, rs, i)]
            if near:
                continue
            out.append(OccupantAction(cur.ts, target, what, cur.fan_on if what == "fan" else None))
    return out


# ── P1 settling_flip ───────────────────────────────────────────────────────────
# Issue #1150 part B. When True, the 30-min occupant excuse is ALSO measured to the first CA
# ``set_hvac_mode`` that armed the same-side family (heat / cool) within that window, not only to
# the equipment edge: the occupant spoke, CA armed in response, and the equipment lagged the
# command. This WIDENS the excuse (design Invariant 2: loosening needs owner sign-off), so it
# stays False (the original behaviour) until the owner answers.
P1_EXCUSE_ANCHOR_ON_ARMING_COMMAND = False


def _p1_arming_command_ts(inp: PromiseInput, side: str, cur_ts: datetime, excuse: timedelta) -> datetime | None:
    """Timestamp of the first CA ``set_hvac_mode`` into the ``side`` family within ``excuse`` before ``cur_ts``."""
    want = "heat" if side == "heat" else "cool"
    stamps = [
        c.ts
        for c in inp.commands
        if c.origin == "ca"
        and c.target == "thermostat"
        and c.service == "set_hvac_mode"
        and (c.mode or "").lower() == want
        and timedelta(0) <= cur_ts - c.ts <= excuse
    ]
    return min(stamps) if stamps else None


def _p1_occupant_made_the_flip(
    rs: tuple[Reading, ...] | list[Reading], i: int, side: str, last_opposite: datetime, occ_mode_ts: set[datetime]
) -> bool:
    """True when the occupant switched the thermostat into ``side`` after the opposite run and it stayed there.

    Owner ruling 2026-11-08 (nightly seeds 12001000174 / 11005000249): the occupant chose the
    opposite family themselves, so the flip is human-caused. CA keeping that mode and applying
    its comfort edge when the grace ends is correct behaviour, not a settling failure. A flip
    CA made itself (CA switched the mode) is still judged.
    """
    j = i
    while j > 0 and rs[j].ts > last_opposite and (rs[j].hvac_mode or "").lower() == side:
        if (rs[j - 1].hvac_mode or "").lower() != side:
            return rs[j].ts in occ_mode_ts
        j -= 1
    return False


def _p1_start_judged(rs: tuple[Reading, ...] | list[Reading], k: int) -> bool:
    """True when the equipment start at ``rs[k]`` was evaluable by P1 (same input gates as the main loop)."""
    if k <= 0:
        return False
    prev, cur = rs[k - 1], rs[k]
    if equipment(prev) is None or prev.hvac_mode is None or cur.hvac_mode is None:
        return False
    return cur.indoor_f is not None and cur.setpoint_f is not None and cur.forecast_high_f is not None


def check_p1_settling_flip(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """After cooling, a shallow dip must not start the heat (and the mirror).

    Judged only on REPORTED equipment (Issue #1537): an edge where either reading's ``equipment()`` is unknown (no
    hvac_action) is skipped, since a start that cannot be seen cannot be judged; a thermostat that never reports
    hvac_action is therefore never judged by P1.
    """
    hits: list[Hit] = []
    rs = inp.readings
    if len(rs) < 2:
        return hits
    dip_limit = cfg.p1_dip_limit_f()
    window = cfg.p1_window_min()
    if window <= 0 or dip_limit <= 0:
        return hits
    occ_ts = sorted(o.ts for o in occupant_actions(inp) if o.target == "thermostat")
    occ_mode_ts = {o.ts for o in occupant_actions(inp) if o.target == "thermostat" and o.what == "mode"}
    excuse = timedelta(minutes=NUMBERS.P1_OCCUPANT_EXCUSE_MIN)
    for i in range(1, len(rs)):
        prev, cur = rs[i - 1], rs[i]
        ea, eb = equipment(prev), equipment(cur)
        if eb == "heating" and ea not in (None, "heating"):
            side, opposite = "heat", "cooling"
        elif eb == "cooling" and ea not in (None, "cooling"):
            side, opposite = "cool", "heating"
        else:
            continue
        if cur.indoor_f is None or cur.setpoint_f is None or cur.forecast_high_f is None:
            continue
        if prev.hvac_mode is None or cur.hvac_mode is None:
            continue
        if side == "heat":
            edge = cfg.floor_hi(cur.ts)
            dip = edge - cur.indoor_f
            defending = cur.setpoint_f <= edge + NUMBERS.READING_SLACK_F
            applies = cur.forecast_high_f >= cfg.threshold_mild + NUMBERS.P1_NATIVE_MARGIN_F
        else:
            edge = cfg.ceiling_lo(cur.ts)
            dip = cur.indoor_f - edge
            defending = cur.setpoint_f >= edge - NUMBERS.READING_SLACK_F
            applies = cur.forecast_high_f < cfg.threshold_warm - NUMBERS.P1_NATIVE_MARGIN_F
        if not (applies and defending):
            continue
        if not (-NUMBERS.READING_SLACK_F <= dip < dip_limit):
            continue
        # A flip is opposite -> idle* -> same-side with NO same-side run in between (#1150 part A):
        # same-side equipment found first means this is a restart of the family, not a flip -- but
        # only when that earlier run's own start was judged by this check. If its start could not be
        # judged (unknown mode/equipment or missing inputs at that edge), keep looking for the opposite
        # equipment, or a real flip whose first start was unjudgeable would go unreported.
        same_side = "heating" if side == "heat" else "cooling"
        last_opposite: datetime | None = None
        j = i - 1
        while j >= 0:
            r = rs[j]
            if (cur.ts - r.ts) > timedelta(minutes=window):
                break
            eq = equipment(r)
            if eq == same_side:
                k = j
                while k > 0 and equipment(rs[k - 1]) == same_side:
                    k -= 1
                if _p1_start_judged(rs, k):
                    break
                j = k - 1
                continue
            if eq == opposite:
                last_opposite = r.ts
                break
            j -= 1
        if last_opposite is None:
            continue
        if _p1_occupant_made_the_flip(rs, i, side, last_opposite, occ_mode_ts):
            continue
        if _any_in_span(occ_ts, cur.ts, excuse, inclusive=True):
            continue
        if P1_EXCUSE_ANCHOR_ON_ARMING_COMMAND:
            armed = _p1_arming_command_ts(inp, side, cur.ts, excuse)
            if armed is not None and _any_in_span(occ_ts, armed, excuse, inclusive=True):
                continue
        if any(
            e.target == "thermostat"
            and e.kind == "override"
            and e.start_ts <= cur.ts
            and (e.end_ts is None or e.end_ts >= cur.ts)
            for e in inp.episodes
        ):
            continue
        since = _mins(last_opposite, cur.ts)
        msg = i18n.Msg(
            "notify.promise_p1_heat" if side == "heat" else "notify.promise_p1_cool",
            since=round(since),
            near="at" if dip <= 0.05 else "off",
            dip=i18n.TempDelta(dip, cfg.temp_unit, 1),
        )
        hits.append(
            Hit(
                promise="settling_flip",
                ts=cur.ts,
                key=f"settling_flip:{side}@{cur.ts.strftime('%Y-%m-%dT%H:%M')}",
                **_detail(msg),
                evidence=_ev(
                    side=side,
                    minutes_since_opposite=since,
                    dip_f=dip,
                    indoor_f=cur.indoor_f,
                    edge_f=edge,
                    outdoor_f=cur.outdoor_f,
                    setpoint_f=cur.setpoint_f,
                ),
            )
        )
    return hits


# ── P2 ac_whf_mutex (adapter over the existing snapshot check) ──────────────────
def _p2_action(r: Reading) -> str | None:
    """The equipment action P2 judges: the zone's (every thermostat, Issue #1546), else the thermostat's own."""
    return r.zone_hvac_action if r.zone_hvac_action is not None else r.hvac_action


def check_p2_ac_whf_mutex(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    latest = inp.latest
    if latest is None:
        return []
    # Rule-8-style justification (Issue #1144, owner decision 1): with automation switched off Climate Advisor sends
    # no command (P3 enforces that), so it cannot stop the fan or suppress HVAC, and an AC/fan overlap there is the
    # occupant's or the thermostat's own doing, not a Climate Advisor failure. The sealed-house case is covered by
    # the observe-only notice. Could this let a real failure pass silently? Only if automation were reported off while
    # Climate Advisor was commanding; P3 reports exactly that, and the flag comes from the same ground truth.
    if cfg.p2_excuse_observe_only and latest.automation_enabled is False:
        return []
    v = check_ac_whf_mutex(hvac_action=_p2_action(latest), whf_physically_on=latest.fan_on, fan_mode=cfg.fan_mode)
    if v is None:
        return []
    if cfg.p2_min_overlap_s > 0:
        bound = latest.ts - timedelta(seconds=cfg.p2_min_overlap_s)
        older = [r for r in inp.readings if r.ts <= bound]
        if not older:
            return []
        span = [older[-1]] + [r for r in inp.readings if bound < r.ts <= latest.ts]
        if not all(
            check_ac_whf_mutex(hvac_action=_p2_action(r), whf_physically_on=r.fan_on, fan_mode=cfg.fan_mode)
            for r in span
        ):
            return []
        # Issue #1288 (rule-8 justification): the same observe-only excuse, applied to the tolerance window. An overlap
        # that began while automation was off used to count its observe-only minutes toward the 30 s, so the hit
        # fired on the very first reading after the occupant switched automation back on and Climate Advisor was
        # given 0 s to act (seed 7010000139: it did act at that same second). The previous semantics were wrong
        # because they judged Climate Advisor for time in which it is forbidden to command (P3). The clock now starts
        # at the first reading with automation on. Could a real failure pass silently? No: an overlap still running
        # 30 s after automation is back on breaks the promise exactly as any other overlap does.
        if cfg.p2_excuse_observe_only and any(r.automation_enabled is False for r in span):
            return []
    return [
        Hit(
            promise="ac_whf_mutex",
            ts=latest.ts,
            key="ac_whf_mutex",
            detail=v.detail,
            msg=v.detail_msg,
            evidence=_ev(hvac_action=_p2_action(latest), fan_on=latest.fan_on),
            kind=KIND_STATE,
        )
    ]


# ── P3 observe_only_silence ────────────────────────────────────────────────────
def check_p3_observe_only_silence(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """With automation switched off, CA sends no thermostat or fan command (no tolerance)."""
    hits: list[Hit] = []
    for c in inp.commands:
        if c.origin == "ca" and c.target in ("thermostat", "fan") and c.automation_enabled is False:
            hits.append(
                Hit(
                    promise="observe_only_silence",
                    ts=c.ts,
                    key=f"observe_only_silence:{c.ts.isoformat()}:{c.service}",
                    **_detail(i18n.Msg("notify.promise_p3_silence")),
                    evidence=_ev(target=c.target, service=c.service),
                )
            )
    return hits


# ── P4 override_respected ──────────────────────────────────────────────────────
_COMMON_LISTED = frozenset({"grace_expired", "superseded", "restart"})
# ``new_override_during_grace`` is the occupant replacing their own change (#201, "the most recent
# user action always wins"); the replacement's ``override_detected`` mark can be deduped away for
# 5 min, so supersede detection alone cannot be relied on to excuse it.
_THERMOSTAT_LISTED = _COMMON_LISTED | {
    "adopted",
    "adopted_matching_decision",
    "self_resolved",
    "ac_whf_mutex",
    "new_override_during_grace",
}
# Issue #1144: ``whf_safety_stop`` -- the WHF safety enforcer ended a FAN override (and its grace) because the
# whole-house fan was running on a sealed house or against the occupant's newer HVAC action. Fan targets only: a
# thermostat override is never ended by it.
_FAN_OVERRIDE_LISTED = _THERMOSTAT_LISTED | {"bedtime", "morning_wakeup", "whf_safety_stop"}


def _p4_rule2_suppression_ends(ep: Episode, inp: PromiseInput) -> bool:
    """A thermostat override ended by the occupant's NEWER fan press (owner rule 2, Issue #1144).

    Accepted only when all three hold: the fan-on is an OCCUPANT action (``occupant_actions``: a physical
    change with no Climate Advisor fan command nearby, so CA's own fan starts never count), it is stamped after
    the override began, and the episode's ending coincides with a Climate Advisor HVAC-off sent within
    ``P4_RULE2_SUPPRESS_S`` of it (the rule-2 suppression). A CA-initiated off with no occupant fan-on before it
    stays a miss.

    Rule-8-style justification (could this let a real failure pass silently?): the exception needs a physical
    fan-on that CA did not command, which is exactly the occupant action rule 2 gives priority to; a CA bug that
    switched HVAC off on its own would have no such fan-on and is still reported.
    """
    if ep.target != "thermostat" or ep.end_ts is None:
        return False
    window = timedelta(seconds=NUMBERS.P4_RULE2_SUPPRESS_S)
    start = ep.start_ts + timedelta(seconds=NUMBERS.P4_START_SLACK_S)
    fan_ons = [o.ts for o in occupant_actions(inp) if o.target == "fan" and o.fan_on is True and o.ts > start]
    if not any(abs((ep.end_ts - f).total_seconds()) <= window.total_seconds() for f in fan_ons):
        return False
    return any(
        c.origin == "ca"
        and c.target == "thermostat"
        and c.service in _HVAC_MODE_SERVICES
        and c.mode == "off"
        and any(0 <= (c.ts - f).total_seconds() <= window.total_seconds() for f in fan_ons)
        for c in inp.commands
    )


def _p4_reenable_settle(cmd: Command, ep: Episode, inp: PromiseInput) -> bool:
    """The rule-2 HVAC-off that settles the house when automation is switched back on (Issue #1624).

    Owner rule (2026-11-20): switching automation off, making changes, then switching it back on only has to settle
    the house in a good state; which of the occupant's changes wins does not matter. With the occupant's whole-house
    fan running and their thermostat override set while automation was off, the HVAC-off Climate Advisor sends at
    the re-enable is that settling (rule 2: fan and AC never run together), not undoing the change. The fan side
    already accepts the mirror (``whf_safety_stop`` ends a fan override).

    Accepted only when all hold: (1) the override began while automation was off; (2) the command is a Climate
    Advisor HVAC-off sent with automation on, within ``P4_REENABLE_SETTLE_S`` after the re-enable (the first
    automation-on reading after an automation-off one);
    (3) the whole-house fan is physically on in every reading from a reading with automation off up to the
    command, so it is the occupant's fan (Climate Advisor sends nothing with automation off, P3).

    Rule-8 justification (could this let a real failure pass silently?): an HVAC-off at re-enable with no fan the
    occupant had running, a fan Climate Advisor started after the re-enable, a setpoint reversal, or any reversal at
    another time is still a miss. A bad settled state is still caught by P2 (``ac_whf_mutex``), which has its own
    observe-only re-enable handling (#1288). Once the readings before the override age out, an HVAC-off with the fan
    on that an earlier check already judged on full evidence is not judged again, so nothing real is lost; one whose
    evidence was never complete (an override older than the window) is not excused.
    """
    if ep.target != "thermostat" or cmd.target != "thermostat" or cmd.origin != "ca":
        return False
    if cmd.service not in _HVAC_MODE_SERVICES or cmd.mode != "off" or not cmd.automation_enabled:
        return False
    rs = inp.readings
    fan_at_cmd = [r.fan_on for r in rs if r.ts <= cmd.ts and r.fan_on is not None]
    if not fan_at_cmd or fan_at_cmd[-1] is not True:
        return False
    if rs[0].ts > ep.start_ts:
        # The readings before the override are no longer in the window. When the override began less than a window
        # before the command and the command is older than one heartbeat, an earlier check judged it with the full
        # evidence (and reported a real miss then); judging it again on partial evidence could only add a false
        # alarm (the journal's "never a false alarm" rule). Otherwise the evidence was never there: not excused.
        judged_before = _mins(cmd.ts, inp.now) >= NUMBERS.P4_REJUDGE_AFTER_MIN
        return judged_before and ep.start_ts >= cmd.ts - JOURNAL_MAX_AGE
    before_start = [r for r in rs if r.ts <= ep.start_ts]
    if before_start[-1].automation_enabled:
        return False
    # The re-enable instant: the first automation-on reading after an automation-off one. Readings can be minutes
    # apart, so the window starts there, not at the last automation-off reading.
    window = timedelta(seconds=NUMBERS.P4_REENABLE_SETTLE_S)
    if not any(
        not rs[i - 1].automation_enabled and rs[i].automation_enabled and timedelta(0) <= cmd.ts - rs[i].ts <= window
        for i in range(1, len(rs))
    ):
        return False
    # The fan was physically on while automation was off and stayed on through the command. Climate Advisor sends
    # nothing with automation off (P3), so that fan is the occupant's; a fan-on reading survives the window better
    # than the off->on transition ``occupant_actions`` needs.
    fan_rs = [r for r in rs if r.ts <= cmd.ts and r.fan_on is not None]
    run_start = len(fan_rs)
    while run_start > 0 and fan_rs[run_start - 1].fan_on is True:
        run_start -= 1
    return run_start < len(fan_rs) and any(not r.automation_enabled for r in fan_rs[run_start:])


def _p4_end_is_listed(ep: Episode, inp: PromiseInput) -> bool:
    r = ep.end_reason or ""
    if r.startswith("user_cancel"):
        return True
    if ep.target == "thermostat":
        return r in _THERMOSTAT_LISTED or r.startswith("occupancy_") or _p4_rule2_suppression_ends(ep, inp)
    if ep.kind == "override":  # fan override
        return r in _FAN_OVERRIDE_LISTED or r.startswith("occupancy_")
    # fan_off grace (#134 ceiling exception; #1144 whf_safety_stop)
    return r in _COMMON_LISTED or "ceiling" in r or r == "whf_safety_stop"


# Services whose ``Command.mode`` is an HVAC mode. ``set_fan_mode`` also stores its fan mode in
# ``Command.mode`` (P5 reads it), so it must never be compared with the occupant's HVAC mode.
_HVAC_MODE_SERVICES = ("set_hvac_mode", "set_temperature")


def _p4_reverses(cmd: Command, ep: Episode) -> bool:
    if ep.target == "thermostat":
        if (
            cmd.service in _HVAC_MODE_SERVICES
            and cmd.mode is not None
            and ep.value is not None
            and cmd.mode != ep.value
        ):
            return True
        return (
            cmd.setpoint_f is not None
            and ep.setpoint_f is not None
            and abs(cmd.setpoint_f - ep.setpoint_f) >= NUMBERS.P4_REVERSAL_SETPOINT_F
        )
    if cmd.fan_on is None:
        return False
    occupant_wants_off = ep.kind == "fan_off" or str(ep.value).lower() in ("off", "false", "0")
    return cmd.fan_on is True if occupant_wants_off else cmd.fan_on is False


def _p4_changed_msg(label: str, remaining_min: float) -> i18n.Msg:
    """A reversal: minutes of grace left (round half up), or 'still in force' when none."""
    whole = int(remaining_min + 0.5)
    return i18n.Msg(
        "notify.promise_p4_changed",
        target=label,
        when="in_force" if whole <= 0 else "minutes_left",
        minutes=max(whole, 0),
    )


def check_p4_override_respected(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """A manual override is never undone before its grace ends, except by a listed event.

    The only promise that reads CA's own override/grace events (brief Invariant 1 amendment,
    2026-10-29): it asks "after the occupant spoke and CA acknowledged it, did CA send the
    opposite command before a listed ending?".
    """
    hits: list[Hit] = []
    occ_ts = sorted(o.ts for o in occupant_actions(inp))
    start_slack = timedelta(seconds=NUMBERS.P4_START_SLACK_S)
    end_slack = timedelta(seconds=NUMBERS.P4_END_SLACK_S)
    for ep in inp.episodes:
        reported_ts: set[datetime] = set()  # one hit per reversal instant (#1151)
        listed = ep.end_ts is not None and _p4_end_is_listed(ep, inp)
        if ep.end_ts is None:
            until = inp.now
            if ep.target == "fan" and ep.grace_end_ts is not None:
                until = min(inp.now, ep.grace_end_ts)  # Issue #1205: a fan request ends at its own deadline
        elif listed:
            until = ep.end_ts
        else:
            until = max(ep.end_ts, ep.grace_end_ts or ep.end_ts)
        label = "thermostat" if ep.target == "thermostat" else "fan"
        for cmd in inp.commands:
            if cmd.origin != "ca" or cmd.target != ep.target:
                continue
            if not (ep.start_ts < cmd.ts <= until):
                continue
            if listed and ep.end_ts is not None and cmd.ts >= ep.end_ts - end_slack:
                continue
            if not _p4_reverses(cmd, ep):
                continue
            if _p4_reenable_settle(cmd, ep, inp):
                continue
            if cmd.ts in reported_ts:
                continue
            first_after = bisect_right(occ_ts, ep.start_ts + start_slack)
            if first_after < len(occ_ts) and occ_ts[first_after] <= cmd.ts:
                continue
            reported_ts.add(cmd.ts)
            remaining = _mins(cmd.ts, ep.grace_end_ts) if ep.grace_end_ts and ep.grace_end_ts > cmd.ts else 0.0
            hits.append(
                Hit(
                    promise="override_respected",
                    ts=cmd.ts,
                    key=f"override_respected:{ep.id}:{cmd.ts.isoformat()}",
                    **_detail(_p4_changed_msg(label, remaining)),
                    evidence=_ev(
                        target=ep.target,
                        remaining_min=remaining,
                        reversed_to=cmd.mode if cmd.mode is not None else cmd.fan_on,
                        end_reason=ep.end_reason,
                    ),
                )
            )
        # (b) silent early end: unlisted ending while grace remained, so nothing protects it any more.
        if (
            ep.end_ts is not None
            and not listed
            and ep.grace_end_ts is not None
            and (ep.grace_end_ts - ep.end_ts).total_seconds() >= NUMBERS.P4_MIN_EARLY_END_S
        ):
            remaining = _mins(ep.end_ts, ep.grace_end_ts)
            hits.append(
                Hit(
                    promise="override_respected",
                    ts=ep.end_ts,
                    key=f"override_respected:early_end:{ep.id}",
                    **_detail(i18n.Msg("notify.promise_p4_early_end", target=label, minutes=int(remaining + 0.5))),
                    evidence=_ev(target=ep.target, remaining_min=remaining, end_reason=ep.end_reason),
                )
            )
    return hits


# ── P5 / P5b blind fan ─────────────────────────────────────────────────────────
def check_p5_no_blind_fan_start(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """No fan start while CA's indoor reading was unreadable at send time (``Command.indoor_f is None``).

    Adapters MUST stamp ``Command.indoor_f`` from the indoor value CA had when it sent.
    """
    hits: list[Hit] = []
    for c in inp.commands:
        # Issue #1556: a thermostat fan start is whatever value turns its blower on -- stamped by the adapter from the
        # thermostat's profile (``fan_on``), else the name guess (a literal "on" or a named speed such as "Low").
        starts = (c.target == "fan" and c.fan_on is True) or (
            c.target == "thermostat"
            and c.service == "set_fan_mode"
            and (c.fan_on if c.fan_on is not None else fan_command_starts_blower(c.mode))
        )
        if c.origin == "ca" and starts and c.indoor_f is None:
            hits.append(
                Hit(
                    promise="no_blind_fan_start",
                    ts=c.ts,
                    key=f"no_blind_fan_start:{c.ts.isoformat()}",
                    **_detail(i18n.Msg("notify.promise_p5_blind_start")),
                    evidence=_ev(target=c.target, service=c.service),
                )
            )
    return hits


def check_p5b_blind_fan_continue(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """A fan already running does not keep running blind for more than 35 minutes."""
    hits: list[Hit] = []
    rs = inp.readings

    def flush(run: list[Reading], ongoing: bool) -> None:
        if not run:
            return
        end = inp.now if ongoing else run[-1].ts
        minutes = _mins(run[0].ts, end)
        if minutes > NUMBERS.P5_BLIND_CONTINUE_MIN:
            hits.append(
                Hit(
                    promise="blind_fan_continue",
                    ts=run[0].ts,
                    # Stable while the run stays open, even after its first reading ages out of the window.
                    key=RunKey("blind_fan_continue", run[0].ts, end),
                    **_detail(i18n.Msg("notify.promise_p5b_blind_continue", minutes=round(minutes))),
                    evidence=_ev(minutes=minutes),
                )
            )

    run: list[Reading] = []
    for r in rs:
        if r.fan_on is True and r.indoor_f is None:
            run.append(r)
        else:
            flush(run, False)
            run = []
    flush(run, bool(rs) and rs[-1].fan_on is True and rs[-1].indoor_f is None)
    return hits


# ── P9 whf_sealed (Issue #1144) ────────────────────────────────────────────────
def check_p9_whf_sealed(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """The whole-house fan never runs on a sealed house: off within 30 s (after a 10 s settle).

    Owner rule 1 (authoritative, issue #1144; approved as the sign-off this module's docstring asks for
    when adding a promise). Ground truth only: the fan's physical reading and the door/window contacts.
    ``contacts_open is None`` (no sensors configured, or none readable) means sealed-ness cannot be judged,
    so the promise does not apply -- the same rule the enforcer follows. The producer counts a sensor that
    has been unavailable for under 60 s as open, exactly as the enforcer does, so the two never disagree.
    """
    if cfg.fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
        return []
    rs = inp.readings
    hits: list[Hit] = []
    # Rule-8-style justification (Issue #1144, owner decision 1): with automation switched off Climate Advisor sends
    # no command, so the fan CANNOT be stopped; the promise there is "the occupant was told". A run is accepted
    # only when the engine emitted ``whf_sealed_observe_notified`` inside it -- an event the engine raises solely
    # in observe-only after the notification went out. Could this let a real failure pass silently? Only if that
    # event were emitted without a notification; a run with no such mark (or any run with automation on, where the
    # enforcer must stop the fan) is still reported.
    notices = inp.observe_notices

    def flush(run: list[Reading], ongoing: bool, closed_at: datetime | None = None) -> None:
        if not run:
            return
        # Issue #1215: readings are stored on change (or every 5 min), so the last STORED reading inside a run can be
        # minutes before the run really ended -- 2026-11-01 reported 87 s for a fan that ran 177 s, and a run with a
        # single stored reading could never be reported at all. A closed run ends at the reading that closed it (the
        # fan read off, or a door/window read open): the coordinator takes a reading at both transitions, so that
        # reading's time is the transition's.
        end = inp.now if ongoing else (closed_at or run[-1].ts)
        # The notice span [opened, closed) is closed by the first reading with the fan off or a window open, so
        # a run is the noticed one when its start lies inside a span, or it contains the notice (opened inside
        # the run). A run whose start has aged out of the window is still inside its span.
        horizon = end + timedelta(seconds=NUMBERS.P9_WHF_SETTLE_S)
        if any(o <= horizon and (c is None or c >= run[0].ts) for o, c in notices):
            return
        seconds = (end - run[0].ts).total_seconds() - NUMBERS.P9_WHF_SETTLE_S
        if seconds > NUMBERS.P9_WHF_SEALED_S:
            hits.append(
                Hit(
                    promise="whf_sealed",
                    ts=run[0].ts,
                    key=RunKey("whf_sealed", run[0].ts, end),
                    **_detail(
                        i18n.Msg("notify.promise_p9_whf_sealed", seconds=round(seconds + NUMBERS.P9_WHF_SETTLE_S))
                    ),
                    evidence=_ev(seconds=seconds + NUMBERS.P9_WHF_SETTLE_S),
                    kind=KIND_STATE,
                )
            )

    run: list[Reading] = []
    for r in rs:
        if r.fan_on is True and r.contacts_open is False:
            run.append(r)
        else:
            flush(run, False, r.ts)
            run = []
    flush(run, bool(rs) and rs[-1].fan_on is True and rs[-1].contacts_open is False)
    return hits


# ── P6 mode_flip_rate ──────────────────────────────────────────────────────────
def check_p6_mode_flip_rate(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """At most 2 heat/cool flips per hour, counted from the modes the thermostat reported."""
    hits: list[Hit] = []
    occ_ts = sorted(o.ts for o in occupant_actions(inp) if o.target == "thermostat")
    excuse = timedelta(minutes=NUMBERS.P6_OCCUPANT_EXCUSE_MIN)
    flips: list[datetime] = []
    family: str | None = None
    for r in inp.readings:
        m = (r.hvac_mode or "").lower()
        if m not in ("heat", "cool"):
            continue
        if family is not None and m != family and not _any_in_span(occ_ts, r.ts, excuse, inclusive=False):
            flips.append(r.ts)
        family = m
    n = NUMBERS.P6_MAX_FLIPS
    for i in range(n, len(flips)):
        if flips[i] - flips[i - n] <= timedelta(minutes=NUMBERS.P6_WINDOW_MIN):
            hits.append(
                Hit(
                    promise="mode_flip_rate",
                    ts=flips[i],
                    key=f"mode_flip_rate:{flips[i].isoformat()}",
                    **_detail(i18n.Msg("notify.promise_p6_flip_rate", count=n + 1)),
                    evidence=_ev(flips=n + 1, window_min=NUMBERS.P6_WINDOW_MIN),
                )
            )
    return hits


# ── P10 heat_cool_settles ──────────────────────────────────────────────────────
_P10_FAMILIES = ("heat", "cool")


def check_p10_heat_cool_settles(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """Climate Advisor does not keep switching the thermostat between heat and cool (Issue #1368, rule G2).

    Counts only switches Climate Advisor COMMANDED: a CA thermostat command into heat or cool while the current
    family (the last one CA commanded or the occupant chose) is the other one. Pausing through off is not a switch.
    The occupant's own mode change moves the current family, so CA following the occupant is not a switch, and the
    occupant's presses are never counted themselves (owner rule A1-A3: one CA overwrite of a missed press is one
    switch, far below the threshold). Ground truth only: commands sent and modes the thermostat reported.
    """
    timeline: list[tuple[datetime, int, str, bool]] = []  # (ts, order, family, commanded_by_ca)
    for c in inp.commands:
        mode = (c.mode or "").lower()
        if c.origin == "ca" and c.target == "thermostat" and mode in _P10_FAMILIES:
            timeline.append((c.ts, 1, mode, True))
    by_ts = {r.ts: r for r in inp.readings}
    for o in occupant_actions(inp):
        if o.target != "thermostat" or o.what != "mode":
            continue
        r = by_ts.get(o.ts)
        mode = (r.hvac_mode or "").lower() if r is not None else ""
        if mode in _P10_FAMILIES:
            timeline.append((o.ts, 0, mode, False))
    timeline.sort(key=lambda t: (t[0], t[1]))
    switches: list[datetime] = []
    family: str | None = None
    for ts, _order, mode, by_ca in timeline:
        if by_ca and family is not None and mode != family:
            switches.append(ts)
        family = mode
    hits: list[Hit] = []
    n = NUMBERS.P10_MAX_SWITCHES
    window = timedelta(minutes=NUMBERS.P10_WINDOW_MIN)
    for i in range(len(switches)):
        count = i - bisect_left(switches, switches[i] - window) + 1
        if count > n:
            hits.append(
                Hit(
                    promise="heat_cool_settles",
                    ts=switches[i],
                    key=f"heat_cool_settles:{switches[i].isoformat()}",
                    **_detail(i18n.Msg("notify.promise_p10_settles", count=count, hours=NUMBERS.P10_WINDOW_MIN / 60.0)),
                    evidence=_ev(switches=count, window_min=NUMBERS.P10_WINDOW_MIN),
                )
            )
    return hits


# ── P7 comfort_kept ────────────────────────────────────────────────────────────
def _state_timeline(
    marks: tuple[Mark, ...], on: frozenset[str], off: frozenset[str]
) -> tuple[list[datetime], list[bool]]:
    """Stamps and the on/off state each mark leaves behind (marks are time-ordered)."""
    stamps: list[datetime] = []
    states: list[bool] = []
    state = False
    for m in marks:
        if m.kind in on:
            state = True
        elif m.kind in off:
            state = False
        else:
            continue
        stamps.append(m.ts)
        states.append(state)
    return stamps, states


def _state_at(timeline: tuple[list[datetime], list[bool]], ts: datetime) -> bool:
    stamps, states = timeline
    i = bisect_right(stamps, ts)
    return states[i - 1] if i else False


# Issue #1260: the thermostat modes that hold the room on each side (heat below the floor, cool above the ceiling).
# P7's own short rule: deliberately NOT production's swing helper, so a bug there cannot also blind this check.
_P7_DEADBAND_MODES: dict[str, frozenset[str]] = {
    "below": frozenset({"heat", "heat_cool", "auto"}),
    "above": frozenset({"cool", "heat_cool", "auto"}),
}
_P7_EDGE_EPS_F = 0.01  # a setpoint converted from Celsius must not miss "at the edge" by float noise


def _p7_thermostat_deadband(r: Reading, side: str, edge: float) -> bool:
    """True when ``r`` is the thermostat's own deadband (Issue #1260, owner-approved wording).

    ALL of: (1) the live mode matches the side; (2) ``hvac_action`` is idle; (3) the thermostat's setpoint for that
    side is known and at or inside the band edge (heat/cool: ``setpoint_f``; heat_cool/auto: the matching low/high
    setpoint, unknown = not excused); (4) the room is no more than ``P7_THERMOSTAT_DEADBAND_F`` past the edge;
    (5) the room is ALSO no more than ``P7_THERMOSTAT_DEADBAND_F`` from that same setpoint on the side it is
    correcting (heat: setpoint - indoor; cool: indoor - setpoint), so a thermostat idle far below its own setpoint is
    not its deadband (owner-approved tightening, 2026-11-02).
    ``edge`` is the un-slackened, un-widened band edge, so aggressive savings never widens this.
    """
    if r.indoor_f is None:
        return False
    mode = (r.hvac_mode or "").lower()
    if mode not in _P7_DEADBAND_MODES[side]:
        return False
    if (r.hvac_action or "").lower() != "idle":
        return False
    dual = mode in ("heat_cool", "auto")
    # Issue #1678: while the remote-sensor loop holds an offset the thermostat is set to target + offset; the excuse
    # judges the comfort TARGET (the setpoint without the loop's raise), so the loop's own raise -- and the seconds
    # between that raise and the equipment starting -- never turn a deadband reading into a miss.
    single = r.comfort_target_f if r.comfort_target_f is not None else r.setpoint_f
    if side == "below":
        sp = r.setpoint_low_f if dual else single
        if sp is None or sp < edge - _P7_EDGE_EPS_F:
            return False
        past = edge - r.indoor_f
        past_sp = sp - r.indoor_f
    else:
        sp = r.setpoint_high_f if dual else single
        if sp is None or sp > edge + _P7_EDGE_EPS_F:
            return False
        past = r.indoor_f - edge
        past_sp = r.indoor_f - sp
    limit = NUMBERS.P7_THERMOSTAT_DEADBAND_F + 1e-9
    return past <= limit and past_sp <= limit


# Issues #1411/#1412: the occupancy modes in which nobody is home, so P7 does not judge comfort (the house is held to
# the wide Away / Vacation setback the person chose, not to the comfort range this promise protects).
_P7_UNOCCUPIED_MODES = frozenset({"away", "vacation"})


def _p7_unoccupied(r: Reading, away_tl: tuple[list[datetime], list[bool]]) -> bool:
    """True while Climate Advisor holds the house for Away / Vacation at ``r`` (Issues #1411/#1412).

    The reading's own occupancy mode decides when the source reports one: it is known from the very first reading,
    with or without an ``occupancy_setback`` mark (none is journaled when Away is set before the first
    classification) and however long ago the setback was. Only a source that does not report it (``None``) falls
    back to the mark timeline (setback on, comfort restored / restore held off).
    """
    if r.occupancy is not None:
        return r.occupancy.lower() in _P7_UNOCCUPIED_MODES
    return _state_at(away_tl, r.ts)


def _p7_runs(inp: PromiseInput, cfg: PromiseConfig) -> list[dict[str, Any]]:
    """Every open P7 run: ``start``/``last``/``side``/``worst``, ``cross`` (set only by a NON-excused reading past
    the allowance) and ``excused`` (excused_by -> minutes and intervals: the thermostat's deadband, Issue #1260, and
    unknown equipment, Issue #1537).

    No clock reset (Issue #1260): an excused reading continues the run exactly like any other out-of-range
    reading, so the run is timed from when the room FIRST left the range. It just can never be the reading that
    crosses the allowance; a run that leaves the exception later crosses at once if it is already past 45 min.
    """
    rs = inp.readings
    marks = tuple(sorted(inp.marks, key=lambda m: m.ts))
    # Issue #1412: the away and nat-vent timelines start from the state marks carried past the window, so a state that
    # began before the window still governs the readings inside it (the other P7 inputs use the window's marks only).
    state_marks = tuple(sorted(inp.carried_state_marks, key=lambda m: m.ts)) + marks
    # Issue #2000: what the oldest readings follow may itself have left the window; the context before it still counts.
    commands = (*inp.prior_commands, *inp.commands)
    if inp.prior_readings:
        seen = replace(inp, readings=(*inp.prior_readings, *rs), commands=commands)
        occ_ts = sorted(o.ts for o in _compute_occupant_actions(seen))
    else:
        occ_ts = sorted(o.ts for o in occupant_actions(inp))
    widen = NUMBERS.P7_AGGRESSIVE_WIDEN_F if cfg.aggressive_savings else 0.0
    excl = timedelta(minutes=NUMBERS.P7_EXCLUSION_MIN)
    # Issue #1245: a HELD arrival restore (whf_session / blower_hold) also ends the away timeline: the occupant is
    # home and the setback ended, only the write was withheld. The vent_tl exclusion below covers the held window.
    away_tl = _state_timeline(
        state_marks,
        frozenset({"occupancy_setback"}),
        frozenset({"occupancy_comfort_restored", "occupancy_comfort_restore_held"}),
    )
    vent_tl = _state_timeline(state_marks, frozenset({"nat_vent_activated"}), NAT_VENT_END_KINDS)
    off_cmd_ts = sorted(c.ts for c in commands if c.origin == "ca" and c.automation_enabled is False)
    restart_ts = sorted(m.ts for m in (*inp.prior_marks, *marks) if m.kind in ("system_restarted", "startup_coalesced"))
    window = timedelta(minutes=NUMBERS.P7_OVERSHOOT_WINDOW_MIN)
    # Newest earlier reading that was heating / cooling, per reading index (the overshoot excuse).
    last_eq: dict[str, list[datetime | None]] = {"heating": [], "cooling": []}
    seen_eq: dict[str, datetime | None] = {"heating": None, "cooling": None}
    for r in inp.prior_readings:
        e = equipment(r)
        if e in seen_eq:
            seen_eq[e] = r.ts
    for r in rs:
        for k in last_eq:
            last_eq[k].append(seen_eq[k])
        e = equipment(r)
        if e in seen_eq:
            seen_eq[e] = r.ts

    def outside(r: Reading) -> tuple[str, float] | None:
        if r.indoor_f is None:
            return None
        lo = cfg.floor_lo(r.ts) - NUMBERS.P7_SLACK_F - widen
        hi = cfg.ceiling_hi(r.ts) + NUMBERS.P7_SLACK_F + widen
        if r.indoor_f < lo:
            return "below", lo - r.indoor_f
        if r.indoor_f > hi:
            return "above", r.indoor_f - hi
        return None

    def in_control(idx: int, r: Reading, side: str, dist: float) -> bool:
        if r.hvac_mode is None or r.contacts_open is True or r.fan_on is True:
            return False
        # Issue #1544: an edge the zone does not serve (no equipment, a lockout, the season) is advisory, so the room
        # past it is outside what the equipment allows -- never Climate Advisor failing to keep it.
        if (side == "above" and r.serves_cool is False) or (side == "below" and r.serves_heat is False):
            return False
        if _p7_unoccupied(r, away_tl) or _state_at(vent_tl, r.ts):
            return False
        if r.fireplace_hold is True:
            return False  # Issue #1545: the fireplace hold, excused like Away (heating held at the Away range)
        if r.tou_peak_adjusted is True:
            return False  # Issue #1984: a Lower / Off high-cost period, the occupant's choice (never past safety)
        if any(e.start_ts <= r.ts and (e.end_ts is None or e.end_ts >= r.ts) for e in inp.episodes):
            return False
        if (
            _any_in_span(occ_ts, r.ts, excl, inclusive=True)
            or _any_in_span(off_cmd_ts, r.ts, excl, inclusive=True)
            or _any_in_span(restart_ts, r.ts, excl, inclusive=True)
        ):
            return False
        working = "heating" if side == "below" else "cooling"
        if equipment(r) == working:
            return False
        opposite = "cooling" if side == "below" else "heating"
        recent = last_eq[opposite][idx]
        return not (
            dist <= NUMBERS.P7_OVERSHOOT_EXPLAINED_F and recent is not None and timedelta(0) <= r.ts - recent <= window
        )

    runs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    gap = timedelta(minutes=NUMBERS.P7_MAX_GAP_MIN)
    # (run, ts, excused_by) of the previous reading when it was excused: its state holds until the next reading.
    pending: tuple[dict[str, Any], datetime, str] | None = None
    for idx, r in enumerate(rs):
        if pending is not None:
            run_p, ts_p, why = pending
            span = min(_mins(ts_p, r.ts), NUMBERS.P7_MAX_GAP_MIN)
            row = run_p["excused"].setdefault(why, {"min": 0.0, "iv": []})
            row["min"] += span
            if span > 0:
                row["iv"].append((ts_p, ts_p + timedelta(minutes=span)))
            pending = None
        o = outside(r)
        if o is None or not in_control(idx, r, o[0], o[1]):
            cur = None
            continue
        side, dist = o
        if cur is None or side != cur["side"] or r.ts - cur["last"] > gap:
            cur = {
                "start": r.ts,
                "side": side,
                "worst": 0.0,
                "depth": 0.0,  # Issue #1678: the deepest reading past the UN-slackened band edge (what P7 reports)
                "cross": None,
                "last": r.ts,
                "excused": {},  # excused_by -> {"min": minutes, "iv": [(start, end), ...]}
            }
            runs.append(cur)
        cur["last"] = r.ts
        cur["worst"] = max(cur["worst"], dist)
        edge = cfg.floor_lo(r.ts) if side == "below" else cfg.ceiling_hi(r.ts)
        if r.indoor_f is not None:  # always true here (outside() needs a reading); narrows the type for mypy
            cur["depth"] = max(cur["depth"], (edge - r.indoor_f) if side == "below" else (r.indoor_f - edge))
        if _p7_thermostat_deadband(r, side, edge):
            pending = (cur, r.ts, EXCUSED_BY_THERMOSTAT_DEADBAND)
            continue
        # Issue #1537: no hvac_action, and the live mode could be correcting this side -- whether the equipment is
        # already running is unknown, so the reading is not judged (recorded, never a hit; the run's clock goes on).
        if equipment(r) is None and (r.hvac_mode or "").lower() in _P7_DEADBAND_MODES[side]:
            pending = (cur, r.ts, EXCUSED_BY_EQUIPMENT_UNKNOWN)
            continue
        if cur["cross"] is None and _mins(cur["start"], r.ts) > NUMBERS.P7_MAX_MIN:
            cur["cross"] = r.ts
            cur["worst_at_cross"] = cur["worst"]
            cur["depth_at_cross"] = cur["depth"]
    return runs


def check_p7_comfort_kept(inp: PromiseInput, cfg: PromiseConfig) -> list[Hit]:
    """While Climate Advisor is in control, the house is not outside the range for > 45 min.

    Issue #1260 (owner-approved): except while the thermostat itself is in the matching mode, idle, set at or inside
    the band edge, and the room is within 2.5 F of both that edge and the thermostat's own setpoint (the thermostat's
    own deadband). Issue #1537: a reading with no hvac_action while the live mode could be correcting the room is not
    judged either (equipment unknown; recorded as ``equipment_unknown``); with a mode that cannot correct it (Off, the
    opposite mode) it is judged, and the overshoot excuse needs a REPORTED opposite run.
    """
    hits: list[Hit] = []
    for run in _p7_runs(inp, cfg):
        if run["cross"] is None:
            continue
        minutes = _mins(run["start"], run["cross"])
        worst = run["worst_at_cross"]
        # Issue #1678: the occupant is told how far past the comfort range the room went (the band edge), not the
        # distance past P7's own 1 F slack, which read as "0.6 F outside" for a room 1.6 F below its floor.
        depth = run.get("depth_at_cross", worst)
        hits.append(
            Hit(
                promise="comfort_kept",
                ts=run["cross"],
                # Stable while the run stays open, even after its first reading ages out of the window.
                key=RunKey(f"comfort_kept:{run['side']}", run["start"], run["last"]),
                **_detail(
                    i18n.Msg(
                        "notify.promise_p7_comfort_kept",
                        worst=i18n.TempDelta(depth, cfg.temp_unit, 1),
                        minutes=round(minutes),
                    )
                ),
                evidence=_ev(minutes=minutes, worst_f=worst, depth_f=depth, side=run["side"]),
            )
        )
    return hits


def excused_p7_comfort_kept(inp: PromiseInput, cfg: PromiseConfig) -> list[Excused]:
    """The time P7 did not count, one record per open run and exception.

    ``thermostat_deadband`` (Issue #1260) and ``equipment_unknown`` (Issue #1537: no hvac_action while the live mode
    could be correcting the room).
    """
    out: list[Excused] = []
    for run in _p7_runs(inp, cfg):
        for why in (EXCUSED_BY_THERMOSTAT_DEADBAND, EXCUSED_BY_EQUIPMENT_UNKNOWN):
            row = run["excused"].get(why)
            if row is None or row["min"] <= 0:
                continue
            out.append(
                Excused(
                    promise="comfort_kept",
                    ts=run["last"],
                    key=RunKey(f"comfort_kept:{run['side']}:{why}", run["start"], run["last"]),
                    excused_by=why,
                    minutes=row["min"],
                    evidence=_ev(minutes=row["min"], side=run["side"], excused_by=why),
                    intervals=tuple(row["iv"]),
                )
            )
    return out


@dataclass(frozen=True, slots=True)
class PromiseSpec:
    number: int
    key: str
    label: str  # "1".."7", "5b"
    check: Callable[[PromiseInput, PromiseConfig], list[Hit]]
    test_severity: str
    home_level: str | None  # LEVEL_LOG | LEVEL_ALERT | None (not checked at home)
    # Issue #1260: optional record of time the check did not count under a named exception (never a hit).
    excused: Callable[[PromiseInput, PromiseConfig], list[Excused]] | None = None


# Flat tuple, not a plugin registry. Promise 8 (surfaces_agree) is test-only and lives with the
# test-side probe; it is intentionally not listed here. Changing this tuple needs human sign-off.
PROMISES: tuple[PromiseSpec, ...] = (
    PromiseSpec(1, "settling_flip", "1", check_p1_settling_flip, SEVERITY_HARD, LEVEL_LOG),
    PromiseSpec(2, "ac_whf_mutex", "2", check_p2_ac_whf_mutex, SEVERITY_HARD, LEVEL_ALERT),
    PromiseSpec(3, "observe_only_silence", "3", check_p3_observe_only_silence, SEVERITY_HARD, LEVEL_LOG),
    PromiseSpec(4, "override_respected", "4", check_p4_override_respected, SEVERITY_HARD, LEVEL_LOG),
    PromiseSpec(5, "no_blind_fan_start", "5", check_p5_no_blind_fan_start, SEVERITY_HARD, LEVEL_LOG),
    PromiseSpec(5, "blind_fan_continue", "5b", check_p5b_blind_fan_continue, SEVERITY_WARNING, LEVEL_LOG),
    PromiseSpec(6, "mode_flip_rate", "6", check_p6_mode_flip_rate, SEVERITY_WARNING, LEVEL_LOG),
    PromiseSpec(7, "comfort_kept", "7", check_p7_comfort_kept, SEVERITY_WARNING, LEVEL_LOG, excused_p7_comfort_kept),
    # Issue #1144: owner rule 1. 8 is surfaces_agree (test-only, not in this registry).
    PromiseSpec(9, "whf_sealed", "9", check_p9_whf_sealed, SEVERITY_HARD, LEVEL_ALERT),
    # Issue #1368: owner thrashed-controls rule G2 ("it settles") for heat<->cool. New promises start at log.
    PromiseSpec(10, "heat_cool_settles", "10", check_p10_heat_cool_settles, SEVERITY_WARNING, LEVEL_LOG),
)


def run_promise_checks(inp: PromiseInput, cfg: PromiseConfig, *, scope: str) -> list[Hit]:
    """Run every promise that applies to ``scope`` and return the hits (time-ordered).

    ``scope='home'`` runs promises with a home level; ``'test'`` runs all. A check that raises is
    logged once at WARNING and skipped at home (graceful degradation) but re-raised in tests so a
    broken check can never hide a real failure. Pure and cheap: O(window), no I/O.
    """
    if scope not in (SCOPE_HOME, SCOPE_TEST):
        raise ValueError(f"unknown scope: {scope!r}")
    hits: list[Hit] = []
    for spec in PROMISES:
        if scope == SCOPE_HOME and spec.home_level is None:
            continue
        try:
            hits.extend(spec.check(inp, cfg))
        except Exception:
            if scope == SCOPE_TEST:
                raise
            _LOGGER.warning("Household promise check failed: promise=%s", spec.key, exc_info=True)
    hits.sort(key=lambda h: h.ts)
    return hits


def run_promise_excused(inp: PromiseInput, cfg: PromiseConfig, *, scope: str) -> list[Excused]:
    """Time the promises did not count under a named exception (Issue #1260), time-ordered.

    Same scoping and error policy as ``run_promise_checks``; kept apart so no consumer can mistake it for a hit.
    """
    if scope not in (SCOPE_HOME, SCOPE_TEST):
        raise ValueError(f"unknown scope: {scope!r}")
    out: list[Excused] = []
    for spec in PROMISES:
        if spec.excused is None or (scope == SCOPE_HOME and spec.home_level is None):
            continue
        try:
            out.extend(spec.excused(inp, cfg))
        except Exception:
            if scope == SCOPE_TEST:
                raise
            _LOGGER.warning("Household promise excused-time check failed: promise=%s", spec.key, exc_info=True)
    out.sort(key=lambda x: x.ts)
    return out
