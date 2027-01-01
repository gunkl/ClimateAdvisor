"""Evidence journal for the household promises (Issue #1128, Step 3).

Pure leaf module: NO Home Assistant imports, no I/O, no clock reads. It defines the shape of
the evidence the promise checks in ``invariant_watchdog.py`` decide on (``Reading``,
``Command``, ``Mark``, ``Episode``, ``PromiseInput``) and a bounded in-memory
``PromiseJournal`` that collects it.

The same journal class is fed by production hooks and by the test adapters, so one pure check
runs in both worlds. Every store is capped (CLAUDE.md: lists that grow MUST have a cap).
Every temperature is internal degrees F. The journal is deliberately not persisted: after a
restart it is empty, every history-needing check sees "no data" and reports nothing (a blind
window of at most ``JOURNAL_MAX_AGE`` and never a false alarm).
"""

from __future__ import annotations

import contextlib
from collections import OrderedDict, deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, TypeGuard

Scalar = str | float | int | bool | None
Attrs = tuple[tuple[str, Scalar], ...]

# ── Retention (design section 2.3) ─────────────────────────────────────────────
JOURNAL_MAX_AGE = timedelta(hours=3)
# Issue #2000: evidence kept this much longer than the window and handed over apart from it (``PromiseInput.prior_*``).
# P7 excuses a reading for P7_EXCLUSION_MIN after what it follows, so the oldest reading needs that much history.
JOURNAL_CONTEXT = timedelta(minutes=60)
MAX_READINGS = 400
MAX_COMMANDS = 128
MAX_MARKS = 128
MAX_EPISODE_MARKS = 64
MAX_NOTICES = 16
MAX_OPEN_EPISODES = 8
MAX_SEEN_KEYS = 256
MAX_EXCUSED_REASONS = 4  # excused_by reasons kept per promise in the persisted stats
PROMISE_STATS_WINDOW_DAYS = 30  # Issue #1490: misses and excused time count over the last 30 days only
MAX_PROMISE_MISSES = 50  # per-miss records kept per promise in the persisted stats (the day counts stay exact)
# A reading is stored when a discrete field changed, indoor moved this far, or this long passed.
READING_STORE_DELTA_F = 0.5
READING_STORE_INTERVAL = timedelta(minutes=5)
# CA event followed by a new episode of the same target within this many seconds => "superseded".
SUPERSEDE_WINDOW_S = 5.0


class RunKey(str):
    """Dedup key for a hit that describes a long-running episode (P5b, P7).

    The episode's first in-window reading slides forward once the run outlives the journal window,
    so a key built from that start would change every tick. A ``RunKey`` carries the run's
    ``series`` plus the (start, end) span the check saw; ``PromiseJournal.is_new`` treats a span
    that starts at or before the last reported span's end as the same, still-open episode.
    """

    series: str
    start: datetime
    end: datetime

    def __new__(cls, series: str, start: datetime, end: datetime) -> RunKey:
        obj = super().__new__(cls, f"{series}:{start.isoformat()}")
        obj.series = series
        obj.start = start
        obj.end = end
        return obj


@dataclass(frozen=True, slots=True)
class Reading:
    """One observation of reality (ground truth)."""

    ts: datetime
    hvac_mode: str | None = None
    hvac_action: str | None = None
    indoor_f: float | None = None
    outdoor_f: float | None = None
    forecast_high_f: float | None = None
    setpoint_f: float | None = None
    # Issue #1260: the thermostat's own dual setpoints (``target_temp_low`` / ``target_temp_high``), read from its
    # attributes like ``setpoint_f``. None when the thermostat reports none; P7's deadband exception then does not
    # apply in heat_cool / auto (strict default).
    setpoint_low_f: float | None = None
    setpoint_high_f: float | None = None
    # Issue #1678: the comfort TARGET behind ``setpoint_f`` while the remote-sensor loop holds an offset (the thermostat
    # is then set to target + offset in heat, target - offset in cool); None = no offset, ``setpoint_f`` is the target.
    comfort_target_f: float | None = None
    fan_on: bool | None = None
    contacts_open: bool | None = None
    # Issue #1144: False while automation is switched off (observe-only). Climate Advisor commands nothing then,
    # so the AC/whole-house-fan mutex (P2) cannot be CA's failure; see check_p2_ac_whf_mutex.
    automation_enabled: bool = True
    # Issues #1411/#1412: the occupancy mode Climate Advisor is acting on at this instant ("home" / "away" /
    # "vacation" / "guest", ``AutomationEngine._occupancy_mode``). P7 decides Away/Vacation from it, so an Away
    # period is known even when no ``occupancy_setback`` was journaled (Away set before the first classification)
    # or the setback mark has aged out of the window. None = the source does not know (P7 then falls back to the
    # occupancy marks).
    occupancy: str | None = None
    # Issue #1544: the families the zone serves now (``AutomationEngine.zone_service()``): False when it has no heating
    # (cooling) equipment, or a lockout / the season takes that side away. P7 never judges the room past an edge the
    # zone does not serve (that breach is outside what the equipment or the lockout allows). None = unknown: judged.
    serves_heat: bool | None = None
    serves_cool: bool | None = None
    # Issue #1545: True while a fireplace burns and heating is held at the Away range (someone home). P7 does not judge
    # comfort then, as for Away (the fire warms the house; the hold is the occupant's choice). None = unknown.
    fireplace_hold: bool | None = None
    # Issue #1984 (part B): True while a high-cost period whose schedule says Lower holds the house below (above) the
    # comfort range at home. P7 does not judge comfort then, as for the fireplace hold: the savings are the occupant's
    # choice, and the lowered band never passes the lowest / highest safe temperature. None = unknown.
    tou_peak_adjusted: bool | None = None
    # Issue #1546: with a second thermostat, what the zone's equipment does (cooling if any source cools, else heating
    # if any heats, else the lead's report; ``AutomationEngine.zone_hvac_action``). Only the AC / whole-house-fan mutex
    # (P2) reads it; every other check keeps the lead's ``hvac_action`` / mode / setpoint. None (one thermostat): P2
    # reads ``hvac_action``.
    zone_hvac_action: str | None = None


@dataclass(frozen=True, slots=True)
class Command:
    """One climate/fan command CA actually sent. ``target`` is a generic label, never an entity id."""

    ts: datetime
    target: str  # "thermostat" | "fan"
    service: str  # set_hvac_mode | set_temperature | set_fan_mode | turn_on | turn_off
    mode: str | None = None
    setpoint_f: float | None = None
    fan_on: bool | None = None
    origin: str = "ca"  # "ca" | "external"
    automation_enabled: bool = True
    indoor_f: float | None = None  # indoor reading CA had when it sent; None = blind
    cause: str | None = None  # log text only, never used to excuse


@dataclass(frozen=True, slots=True)
class Mark:
    """CA's declared lifecycle word, mapped from its event stream."""

    ts: datetime
    kind: str
    attrs: Attrs = ()


@dataclass(frozen=True, slots=True)
class Episode:
    """An override / fan-off grace window derived from marks (design section 2.4)."""

    id: str
    target: str  # "thermostat" | "fan"
    kind: str  # "override" | "fan_off"
    start_ts: datetime
    value: Scalar
    grace_end_ts: datetime | None
    end_ts: datetime | None
    end_reason: str | None
    setpoint_f: float | None = None


@dataclass(frozen=True, slots=True)
class PromiseInput:
    now: datetime
    latest: Reading | None
    readings: tuple[Reading, ...]
    commands: tuple[Command, ...]
    marks: tuple[Mark, ...]
    episodes: tuple[Episode, ...]
    # Issue #1144: (opened, closed-or-None) spans of observe-only sealed-fan notices, kept past the window so a long
    # run whose start has aged out is still recognised as the noticed one (see PromiseJournal.on_event).
    observe_notices: tuple[tuple[datetime, datetime | None], ...] = ()
    # Issue #1412: per STATE_MARK_FAMILIES family, the newest of its marks that has left ``marks`` (aged out of the
    # window or evicted by the cap), time-ordered. A state timeline starts from these, so a state that began before
    # the window (an Away setback, a nat-vent session) still governs the readings inside it.
    carried_state_marks: tuple[Mark, ...] = ()
    # Issue #2000: the JOURNAL_CONTEXT before the window, time-ordered. Never judged: it only says what the oldest
    # readings in the window followed (an occupant's change, an observe-only command, a restart).
    prior_readings: tuple[Reading, ...] = ()
    prior_commands: tuple[Command, ...] = ()
    prior_marks: tuple[Mark, ...] = ()


# event type -> payload keys read into Mark.attrs. A test asserts every mapped type exists in
# ai_skills_context's renderer table so a renamed event fails loudly instead of blinding P4.
# UNVERIFIED payloads: occupancy_* (only presence is used). A nat-vent session opens on
# nat_vent_activated and ends on any *_exit / nat_vent_exit_resume event (NAT_VENT_END_KINDS).
EVENT_MARK_MAP: dict[str, tuple[str, ...]] = {
    "override_detected": ("detected_mode", "source"),
    "override_confirmed": ("mode", "confirm_delay_seconds"),
    "override_self_resolved": ("detected_mode", "current_mode"),
    "override_cleared": ("was_mode", "old_setpoint_f", "reason", "continues"),
    "override_adopted": (),
    "grace_started": ("source", "duration_seconds", "trigger"),
    "fan_off_hold_ended": ("reason", "hold_until"),
    "grace_cancelled": ("reason", "trigger", "grace_source", "remaining_minutes", "protects_override", "continues"),
    "grace_expired": ("source", "re_paused"),
    "fan_manual_override": ("fan_before", "fan_after", "remote_timer_hours"),
    "fan_override_cleared": ("reason", "source", "remote_timer_hours"),
    "stuck_grace_recovered": ("reason",),
    "occupancy_setback": ("mode",),
    "occupancy_comfort_restored": (),
    "occupancy_comfort_restore_held": ("reason",),
    "nat_vent_activated": (),
    "nat_vent_comfort_floor_exit": (),
    "nat_vent_outdoor_rise_exit": (),
    "nat_vent_away_ceiling_exit": (),
    "nat_vent_manual_override_exit": (),
    "nat_vent_reconcile_exit": (),
    "nat_vent_exit_resume": (),
    "system_restarted": (),
    "startup_coalesced": (),
    # Issue #1144: observe-only (automation off) and the occupant was notified that the fan runs on a sealed house.
    "whf_sealed_observe_notified": (),
}

NAT_VENT_END_KINDS = frozenset(
    {
        "nat_vent_comfort_floor_exit",
        "nat_vent_outdoor_rise_exit",
        "nat_vent_away_ceiling_exit",
        "nat_vent_manual_override_exit",
        "nat_vent_reconcile_exit",
        "nat_vent_exit_resume",
    }
)

# Issue #1412: marks that SET a lasting state (P7's away and nat-vent timelines). When such a mark leaves the window
# (aged out after 3 h, or evicted by the mark cap) the newest one of its family is kept and handed back with the
# window (``PromiseInput.carried_state_marks``): it is the state the house was in when the window starts. Without it
# an Away setback journaled at 13:00 stopped excusing the 13:05-15:40 Away readings once the window slid past 13:00,
# and P7 judged them against the home band.
STATE_MARK_FAMILIES: dict[str, frozenset[str]] = {
    "occupancy": frozenset({"occupancy_setback", "occupancy_comfort_restored", "occupancy_comfort_restore_held"}),
    "nat_vent": frozenset({"nat_vent_activated"}) | NAT_VENT_END_KINDS,
}
_STATE_FAMILY_OF: dict[str, str] = {k: fam for fam, kinds in STATE_MARK_FAMILIES.items() for k in kinds}

# Marks that drive episode derivation (kept longer than the window while an episode is open).
_EPISODE_KINDS = frozenset(
    {
        "override_detected",
        "override_self_resolved",
        "override_cleared",
        "override_adopted",
        "grace_started",
        "grace_cancelled",
        "fan_off_hold_ended",
        "grace_expired",
        "fan_manual_override",
        "fan_override_cleared",
        "stuck_grace_recovered",
        "system_restarted",
    }
)


def _scalar(value: Any) -> Scalar:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def mark_from_event(ts: datetime, event_type: str, payload: dict[str, Any] | None) -> Mark | None:
    """Map one CA event to a ``Mark`` (None for event types the promises do not read)."""
    keys = EVENT_MARK_MAP.get(event_type)
    if keys is None:
        return None
    data = payload if isinstance(payload, dict) else {}
    return Mark(ts=ts, kind=event_type, attrs=tuple((k, _scalar(data.get(k))) for k in keys))


def mark_attr(mark: Mark, key: str, default: Scalar = None) -> Scalar:
    for k, v in mark.attrs:
        if k == key:
            return v
    return default


def _carried_ends_early(e: _Ep, ts: datetime) -> bool:
    """Issue #1204: a carried thermostat episode ending more than 2 s before the later of its two grace ends."""
    return bool(e.carried and e.grace_end_ts is not None and (e.grace_end_ts - ts).total_seconds() > 2.0)


class _Ep:
    """Mutable episode builder."""

    __slots__ = (
        "id",
        "target",
        "kind",
        "start_ts",
        "value",
        "grace_end_ts",
        "end_ts",
        "end_reason",
        "setpoint_f",
        "carried",
    )

    def __init__(self, idx: int, target: str, kind: str, ts: datetime, value: Scalar) -> None:
        # Identity is the start time, never the position in the (prunable) mark list: pruning an
        # older episode's marks must not rename a newer one (it would re-report its hits).
        self.id = f"{target}:{kind}:{ts.isoformat()}"
        self.target = target
        self.kind = kind
        self.start_ts = ts
        self.value = value
        self.grace_end_ts: datetime | None = None
        self.end_ts: datetime | None = None
        self.end_reason: str | None = None
        self.setpoint_f: float | None = None
        # Issue #1204: a thermostat override whose grace a fan-override grace replaced while the engine kept the
        # setpoint protected (``continues``); it is protected until the later of the two grace ends.
        self.carried = False

    def freeze(self) -> Episode:
        return Episode(
            self.id,
            self.target,
            self.kind,
            self.start_ts,
            self.value,
            self.grace_end_ts,
            self.end_ts,
            self.end_reason,
            self.setpoint_f,
        )


def derive_episodes(
    marks: tuple[Mark, ...] | list[Mark], readings: tuple[Reading, ...] | list[Reading] = ()
) -> tuple[Episode, ...]:
    """Derive override / fan-off episodes from ordered marks (design section 2.4). Pure.

    ``readings`` is only used to read the occupant's setpoint at the start of a thermostat
    override (first reading at or after the start).

    Issue #1325 (cancel attribution): a ``grace_cancelled`` with ``reason=superseded`` (and not ``continues``) closes
    only an override episode (thermostat or fan) that was open when the cancelled grace started (the last
    occupant-override ``grace_started`` before the cancel). It never closes an episode opened after that grace began:
    the old rule attributed a cancel to an episode the cancelled grace never protected. The engine emits the supersede
    cancel at the NEW change's confirm delay, i.e. after the new ``override_detected``, so without this the newer
    change was closed ``superseded_unreplaced`` with no grace end and went unprotected. The fan mirror: a newer fan
    press (RF remote timer/speed change while the fan runs) emits ``fan_manual_override`` before the cancel of the old
    press's grace, and was closed ``superseded`` the instant it started, leaving a CA fan-off during it unchecked.
    """
    eps: list[_Ep] = []
    last_manual_grace_ts: datetime | None = None
    marks = sorted(marks, key=lambda m: m.ts)

    def open_eps(target: str | None = None, kind: str | None = None) -> list[_Ep]:
        return [
            e
            for e in eps
            if e.end_ts is None and (target is None or e.target == target) and (kind is None or e.kind == kind)
        ]

    def close(e: _Ep, ts: datetime, reason: str) -> None:
        e.end_ts = ts
        e.end_reason = reason

    def replaced_soon(i: int, target: str) -> bool:
        ts = marks[i].ts
        for later in marks[i + 1 :]:
            if (later.ts - ts).total_seconds() > SUPERSEDE_WINDOW_S:
                break
            if target == "thermostat" and later.kind == "override_detected":
                return True
            if target == "fan" and later.kind in ("fan_manual_override", "grace_started"):
                return True
        return False

    for i, m in enumerate(marks):
        k = m.kind
        if k == "override_detected":
            for e in open_eps("thermostat", "override"):
                close(e, m.ts, "superseded")
            e = _Ep(i, "thermostat", "override", m.ts, mark_attr(m, "detected_mode"))
            for r in readings:
                if r.ts >= m.ts and r.setpoint_f is not None:
                    e.setpoint_f = r.setpoint_f
                    break
            eps.append(e)
        elif k == "fan_manual_override":
            for e in open_eps("fan"):
                close(e, m.ts, "superseded")
            eps.append(_Ep(i, "fan", "override", m.ts, mark_attr(m, "fan_after")))
        elif k == "grace_started":
            trigger = str(mark_attr(m, "trigger") or "")
            duration = mark_attr(m, "duration_seconds")
            end = m.ts + timedelta(seconds=float(duration)) if isinstance(duration, (int, float)) else None
            if trigger == "fan_off":
                for e in open_eps("fan", "fan_off"):
                    close(e, m.ts, "superseded")
                e = _Ep(i, "fan", "fan_off", m.ts, "off")
                e.grace_end_ts = end
                eps.append(e)
            elif mark_attr(m, "source") == "manual":
                last_manual_grace_ts = m.ts
                # Only the occupant-override grace sets an override's protected window; door/window
                # resume, nat-vent exit etc. graces say nothing about it.
                target = "fan" if "fan" in trigger else "thermostat"
                for e in open_eps(target, "override"):
                    e.grace_end_ts = end
                if target == "fan" and end is not None:
                    # Issue #1204 (decision A2): a carried setpoint stays protected until max(own end, this end).
                    for e in open_eps("thermostat", "override"):
                        if e.carried:
                            e.grace_end_ts = max(e.grace_end_ts or end, end)
        elif k == "override_self_resolved":
            for e in open_eps("thermostat", "override"):
                close(e, m.ts, "self_resolved")
        elif k == "override_adopted":
            for e in open_eps("thermostat", "override"):
                close(e, m.ts, "adopted")
        elif k == "override_cleared":
            reason = str(mark_attr(m, "reason") or "unknown")
            if mark_attr(m, "was_mode") is None:
                cleared = open_eps("fan", "override")
            else:
                cleared = open_eps("thermostat", "override") + open_eps("fan", "override")
            # A clear immediately followed by a new occupant override on the same device is the
            # occupant replacing their own change (e.g. a second manual change during grace) -- a
            # legitimate ending, not CA ending it early.
            for e in cleared:
                if mark_attr(m, "continues") is True and e.target == "fan":
                    continue  # Issue #1205: the occupant's fan run goes on past the thermostat override's end
                if _carried_ends_early(e, m.ts) and reason == "grace_expired":
                    # Issue #1204: the replacing grace ended before the setpoint's own grace would have. Production
                    # emits this ``override_cleared`` BEFORE the ``grace_expired`` (``_on_grace_expired()`` clears the
                    # override first), so this is where a carried episode actually closes.
                    close(e, m.ts, "grace_expired_early")
                    continue
                close(e, m.ts, "superseded" if replaced_soon(i, e.target) else reason)
        elif k == "fan_override_cleared":
            reason = str(mark_attr(m, "reason") or "unknown")
            for e in open_eps("fan", "override"):
                close(e, m.ts, "superseded" if replaced_soon(i, e.target) else reason)
        elif k == "grace_expired":
            for e in open_eps():
                # Issue #1205: a fan request (the fan-off hold, an occupant's fan run) has its own deadline and
                # outlives a thermostat override's grace; that grace expiring is not its end.
                if e.target == "fan" and e.grace_end_ts is not None and (e.grace_end_ts - m.ts).total_seconds() > 2.0:
                    continue
                if _carried_ends_early(e, m.ts):
                    # Issue #1204: the replacing grace ended before the setpoint's own grace would have (reached only
                    # when no ``override_cleared`` closed the episode first, see that branch).
                    close(e, m.ts, "grace_expired_early")
                    continue
                close(
                    e,
                    e.grace_end_ts if e.target == "fan" and e.grace_end_ts and e.grace_end_ts < m.ts else m.ts,
                    "grace_expired",
                )
        elif k == "grace_cancelled":
            reason = str(mark_attr(m, "reason") or "grace_cancelled")
            protects = mark_attr(m, "protects_override") is True
            fan_off = str(mark_attr(m, "trigger") or "") == "fan_off"
            # Issue #1205: the engine says the request behind this grace goes on past it (the fan-off hold after a
            # thermostat override replaced the grace, or an occupant's fan run kept past a thermostat override's
            # grace): nothing ended, so the episode stays open until its own deadline. Issue #1204: also a thermostat
            # override on a ``superseded`` cancel (a blower press replaced its grace, the setpoint stays protected).
            continues = mark_attr(m, "continues") is True
            # A cancelled grace only ends an override episode when it was the one protecting it
            # (door/window resume, nat-vent exit ... graces are unrelated), and only ends a fan-off
            # episode when it was the fan-off grace.
            for e in open_eps():
                if not ((e.kind == "override" and protects) or (e.kind == "fan_off" and fan_off)):
                    continue
                if continues and e.target == "fan":
                    continue
                if continues and reason == "superseded" and e.target == "thermostat":
                    # Issue #1204 (decision A2): the occupant's fan press replaced the setpoint's grace, and the engine
                    # says the setpoint stays protected (hvac_fan blower press): it is protected until the later end.
                    e.carried = True
                    continue
                if (
                    reason == "superseded"
                    and not continues
                    and e.kind == "override"
                    and last_manual_grace_ts is not None
                    and e.start_ts > last_manual_grace_ts
                ):
                    # Issue #1325: the cancelled grace is the one that started at ``last_manual_grace_ts``. An episode
                    # opened AFTER it (the occupant's newer change, whose own grace has not started yet: the cancel
                    # lands at the confirm delay, after the new ``override_detected``) was never protected by that
                    # grace, so its cancel says nothing about it. It stays open; the next ``grace_started`` gives it
                    # its own grace end. The fan mirror: a newer fan press (an RF remote timer/speed change while the
                    # fan runs) emits ``fan_manual_override`` BEFORE the cancel of the old press's grace, so the same
                    # rule keeps the newer press open instead of closing it the instant it started.
                    continue
                close_reason = reason
                if reason == "superseded" and not replaced_soon(i, e.target):
                    close_reason = "superseded_unreplaced"
                close(e, m.ts, close_reason)
        elif k == "fan_off_hold_ended":
            # Issue #1205: the occupant ended the fan-off hold with no fan-off grace running to say so.
            for e in open_eps("fan", "fan_off"):
                close(e, m.ts, str(mark_attr(m, "reason") or "user_cancel"))
        elif k == "stuck_grace_recovered":
            for e in open_eps():
                close(e, m.ts, "stuck_grace_recovered")
        elif k == "system_restarted":
            for e in open_eps():
                close(e, m.ts, "restart")
    # Issue #1205: a fan episode (fan-off hold, occupant fan run) whose own deadline has passed ended AT that deadline
    # -- the hold can outlive the grace that carried it, so no grace event marks its end.
    if marks:
        last_ts = marks[-1].ts
        for e in eps:
            if e.end_ts is None and e.target == "fan" and e.grace_end_ts is not None and e.grace_end_ts <= last_ts:
                close(e, e.grace_end_ts, "grace_expired")
    return tuple(e.freeze() for e in eps[-(MAX_OPEN_EPISODES * 4) :])


class PromiseJournal:
    """Bounded in-memory evidence store. All ``record_*`` calls are O(1)."""

    def __init__(self, max_age: timedelta = JOURNAL_MAX_AGE) -> None:
        self._max_age = max_age
        self._readings: deque[Reading] = deque(maxlen=MAX_READINGS)
        self._commands: deque[Command] = deque(maxlen=MAX_COMMANDS)
        self._marks: deque[Mark] = deque(maxlen=MAX_MARKS)
        self._episode_marks: deque[Mark] = deque(maxlen=MAX_EPISODE_MARKS)
        self._prior_marks: deque[Mark] = deque(maxlen=MAX_MARKS)  # Issue #2000: marks that left the window lately
        # Issue #1412: per STATE_MARK_FAMILIES family, the newest of its marks that has left the window.
        self._state_before_window: dict[str, Mark] = {}
        self._latest: Reading | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._notices: deque[list] = deque(maxlen=MAX_NOTICES)  # [opened, closed|None]
        self._runs: dict[str, datetime] = {}  # run series -> end of the last reported span
        # Issues #1260/#1262: excused-time series -> (end of the open run, ``counted_until``: everything up to this
        # instant is already counted). Like the readings it is derived from, it is not persisted.
        self._excused_runs: dict[str, tuple[datetime, datetime]] = {}

    # ── recording ────────────────────────────────────────────────────────────
    def record_reading(self, reading: Reading) -> bool:
        """Record a reading; returns True when it was stored in the window (always updates latest)."""
        self._latest = reading
        # Issue #1144: an observe-only sealed-fan notice covers the episode until the fan stops or a window opens.
        if self._notices and self._notices[-1][1] is None and (reading.fan_on is False or reading.contacts_open):
            self._notices[-1][1] = reading.ts
        last = self._readings[-1] if self._readings else None
        if last is not None and not self._worth_storing(last, reading):
            return False
        self._readings.append(reading)
        return True

    @staticmethod
    def _worth_storing(last: Reading, new: Reading) -> bool:
        if (
            last.hvac_mode != new.hvac_mode
            or last.hvac_action != new.hvac_action
            or last.zone_hvac_action != new.zone_hvac_action
            or last.fan_on != new.fan_on
            or last.contacts_open != new.contacts_open
            or last.occupancy != new.occupancy
            or last.serves_heat != new.serves_heat
            or last.serves_cool != new.serves_cool
            or last.fireplace_hold != new.fireplace_hold
            or last.tou_peak_adjusted != new.tou_peak_adjusted
            or (last.indoor_f is None) != (new.indoor_f is None)
        ):
            return True
        for a, b in ((last.setpoint_low_f, new.setpoint_low_f), (last.setpoint_high_f, new.setpoint_high_f)):
            if a != b and (a is None or b is None or abs(a - b) >= 0.5):
                return True
        if last.setpoint_f != new.setpoint_f and (
            last.setpoint_f is None or new.setpoint_f is None or abs(last.setpoint_f - new.setpoint_f) >= 0.5
        ):
            return True
        if (
            last.indoor_f is not None
            and new.indoor_f is not None
            and abs(new.indoor_f - last.indoor_f) >= READING_STORE_DELTA_F
        ):
            return True
        return (new.ts - last.ts) >= READING_STORE_INTERVAL

    def record_command(self, command: Command) -> None:
        self._commands.append(command)

    def record_mark(self, mark: Mark) -> None:
        if self._marks.maxlen is not None and len(self._marks) == self._marks.maxlen:
            self._leaves_window(self._marks[0])  # the cap evicts the oldest mark on append
        self._marks.append(mark)
        if mark.kind in _EPISODE_KINDS:
            self._episode_marks.append(mark)

    def _leaves_window(self, mark: Mark) -> None:
        """Remember ``mark`` if it sets a lasting state and is its family's newest to leave the window (#1412)."""
        self._prior_marks.append(mark)
        family = _STATE_FAMILY_OF.get(mark.kind)
        if family is None:
            return
        kept = self._state_before_window.get(family)
        if kept is None or mark.ts >= kept.ts:
            self._state_before_window[family] = mark

    def on_event(self, ts: datetime, event_type: str, payload: dict[str, Any] | None = None) -> Mark | None:
        """Map and record one CA event; returns the mark or None when not read by any promise."""
        mark = mark_from_event(ts, event_type, payload)
        if mark is not None:
            self.record_mark(mark)
        if event_type == "whf_sealed_observe_notified" and not (self._notices and self._notices[-1][1] is None):
            self._notices.append([ts, None])
        return mark

    def reset(self) -> None:
        """Clean slate (restart): evidence is dropped, dedup memory is kept."""
        self._readings.clear()
        self._commands.clear()
        self._marks.clear()
        self._episode_marks.clear()
        self._prior_marks.clear()
        self._state_before_window.clear()
        self._notices.clear()
        self._latest = None

    # ── window ───────────────────────────────────────────────────────────────
    def window(self, now: datetime) -> PromiseInput:
        """Prune by age and return an immutable snapshot."""
        cutoff = now - self._max_age
        context_cutoff = cutoff - JOURNAL_CONTEXT
        self._prune(self._readings, context_cutoff)
        self._prune(self._commands, context_cutoff)
        while self._marks and self._marks[0].ts < cutoff:
            self._leaves_window(self._marks.popleft())
        self._prune(self._prior_marks, context_cutoff)
        readings = tuple(r for r in self._readings if r.ts >= cutoff)
        marks = tuple(self._marks)
        # Open episodes are never aged out: keep their marks until an end mark closes them. A closed one keeps its
        # marks while it still covers part of the window (Issue #2000): a 3 h hold lost its opening mark the moment it
        # ended, and the readings inside it then looked as if Climate Advisor had been in control.
        eps = derive_episodes(tuple(self._episode_marks), readings)
        kept_starts = [e.start_ts for e in eps if e.end_ts is None or e.end_ts >= cutoff]
        ep_cutoff = min([cutoff, *[s - timedelta(microseconds=1) for s in kept_starts]])
        self._prune(self._episode_marks, ep_cutoff)
        eps = derive_episodes(tuple(self._episode_marks), readings)
        eps = tuple(e for e in eps if e.end_ts is None or e.end_ts >= cutoff)
        return PromiseInput(
            now=now,
            latest=self._latest,
            readings=readings,
            commands=tuple(c for c in self._commands if c.ts >= cutoff),
            marks=marks,
            episodes=eps,
            observe_notices=tuple((o, c) for o, c in self._notices),
            # Older than every mark still in the window, so these followed by ``marks`` stay time-ordered.
            carried_state_marks=tuple(sorted(self._state_before_window.values(), key=lambda m: m.ts)),
            prior_readings=tuple(r for r in self._readings if r.ts < cutoff),
            prior_commands=tuple(c for c in self._commands if c.ts < cutoff),
            prior_marks=tuple(self._prior_marks),
        )

    @staticmethod
    def _prune(store: deque, cutoff: datetime) -> None:
        while store and store[0].ts < cutoff:
            store.popleft()

    # ── dedup ────────────────────────────────────────────────────────────────
    def is_new(self, key: str) -> bool:
        """True the first time ``key`` is seen (and remembers it); LRU-capped.

        A ``RunKey`` is new only when its span starts after the last reported span of the same
        series ended, i.e. the earlier run genuinely closed and a new one opened.
        """
        if isinstance(key, RunKey):
            prev_end = self._runs.get(key.series)
            if prev_end is not None and key.start <= prev_end:
                self._runs[key.series] = max(prev_end, key.end)
                return False
            self._runs[key.series] = key.end
            return True
        if key in self._seen:
            self._seen.move_to_end(key)
            return False
        self._seen[key] = None
        while len(self._seen) > MAX_SEEN_KEYS:
            self._seen.popitem(last=False)
        return True

    def excused_progress(self, key: RunKey, intervals: Sequence[tuple[datetime, datetime]]) -> tuple[bool, float]:
        """``(new_run, added_minutes)`` for an excused-time record (Issues #1260, #1262), counting each minute once.

        Same run semantics as ``is_new``: a span starting at or before the open run's end is the same, still-open
        run; otherwise a new run opens. Only the part of ``intervals`` after the series' ``counted_until`` is added,
        then ``counted_until`` advances, so a stretch longer than the sliding window is counted in full.
        """
        prev = self._excused_runs.get(key.series)
        new_run = prev is None or key.start > prev[0]
        counted_until = None if prev is None or new_run else prev[1]
        added = 0.0
        for start, end in intervals:
            lo = start if counted_until is None else max(start, counted_until)
            if end > lo:
                added += (end - lo).total_seconds() / 60.0
                counted_until = end
        run_end = key.end if prev is None or new_run else max(prev[0], key.end)
        self._excused_runs[key.series] = (run_end, counted_until if counted_until is not None else key.start)
        return new_run, added

    # ── introspection (tests, diagnostics) ───────────────────────────────────
    def sizes(self) -> dict[str, int]:
        return {
            "readings": len(self._readings),
            "commands": len(self._commands),
            "marks": len(self._marks),
            "episode_marks": len(self._episode_marks),
            "seen": len(self._seen),
        }


# ── persisted per-promise counters (Issue #1490: last 30 days, per local-date bucket) ─────────────
# Shape: {key: {"days": {"YYYY-MM-DD": count}, "hits": <30-day sum>, "last_ts": iso|None,
#               "misses": [{"ts": iso, "msg": {key, params}|None}, ...],
#               "excused": {by: {"days": {"YYYY-MM-DD": {"runs", "minutes"}}, "runs", "minutes", "last_ts"}}}}
# ``misses`` (the Analysis tab's list of every miss) holds the time and the occupant sentence of each miss, oldest
# first, at most MAX_PROMISE_MISSES per promise; the day buckets stay the count. A miss recorded before the list
# existed has a day bucket and no record: the tab shows its date and count. Older releases drop the field on load.
# ``hits``/``runs``/``minutes`` are derived from the buckets every time the stats are pruned (bump, load,
# summary) and never trusted from disk. A bucket counts while (today - its date) <= PROMISE_STATS_WINDOW_DAYS,
# so a miss counts for 30 full days after the day it happened. Pre-#1490 lifetime totals (no ``days``) are
# discarded on load, by owner decision.
def _local_date(ts: datetime, now: datetime) -> date:
    """The date of ``ts`` in ``now``'s timezone (the household's local date when ``now`` is local)."""
    if ts.tzinfo is not None and now.tzinfo is not None:
        ts = ts.astimezone(now.tzinfo)
    return ts.date()


def _bucket_in_window(key: Any, today: date) -> bool:
    """True for an ISO date string inside the window (a day of clock skew ahead is tolerated)."""
    if not isinstance(key, str) or len(key) != 10:
        return False
    try:
        d = date.fromisoformat(key)
    except ValueError:
        return False
    return -1 <= (today - d).days <= PROMISE_STATS_WINDOW_DAYS


def _ts_in_window(raw: Any, now: datetime) -> str | None:
    """``raw`` when it is an ISO timestamp whose local date is inside the window, else None."""
    if not isinstance(raw, str):
        return None
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return raw if _bucket_in_window(_local_date(ts, now).isoformat(), now.date()) else None


def _is_count(v: Any, *, allow_zero: bool = False) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and (0 if allow_zero else 1) <= v < 1_000_000


def _is_minutes(v: Any) -> TypeGuard[float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e9


def sanitize_promise_stats(
    raw: Any, allowed_keys: frozenset[str] | set[str], now: datetime
) -> dict[str, dict[str, Any]]:
    """Type-validate persisted ``promise_stats`` and keep only the last 30 days (Issue #1490).

    An entry with nothing left in the window (no hit day, no excused row) is dropped, so an empty window
    reads as ``{}``. Old lifetime-format entries carry no ``days`` and are dropped.
    """
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    today = now.date()
    for key, val in raw.items():
        if key not in allowed_keys or not isinstance(val, dict) or len(out) >= len(allowed_keys):
            continue
        days_raw = val.get("days")
        if not isinstance(days_raw, dict):
            continue  # pre-#1490 lifetime totals: discarded
        days = {d: n for d, n in days_raw.items() if _bucket_in_window(d, today) and _is_count(n)}
        days = dict(sorted(days.items())[-(PROMISE_STATS_WINDOW_DAYS + 2) :])
        entry: dict[str, Any] = {
            "days": days,
            "hits": sum(days.values()),
            "last_ts": _ts_in_window(val.get("last_ts"), now) if days else None,
        }
        misses = _sanitize_misses(val.get("misses"), now, days)
        if misses:
            entry["misses"] = misses
        excused = _sanitize_excused(val.get("excused"), now)
        if excused:
            entry["excused"] = excused
        if days or excused:
            out[key] = entry
    return out


# The occupant sentence of a miss is a ``notify.promise_*`` catalog message (``Hit.msg``). Its parameters are numbers,
# select words and temperature differences or durations; anything else (an entity id, a free text) is refused, so a
# stored record can only ever say what the catalog sentence says.
_MISS_MSG_PREFIX = "notify.promise_"
_MISS_PARAM_TYPES = frozenset({"tdelta", "temp", "dur"})


def _is_word(v: Any, limit: int = 40) -> bool:
    return isinstance(v, str) and 0 < len(v) <= limit and all(c.isalnum() or c == "_" for c in v)


def _is_finite_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e9  # noqa: PLR0124 - NaN


def _safe_miss_msg(raw: Any) -> dict[str, Any] | None:
    """``raw`` when it is a ``notify.promise_*`` message wire with only safe parameters, else None."""
    if not isinstance(raw, dict):
        return None
    key, params = raw.get("key"), raw.get("params", {})
    if not isinstance(key, str) or not key.startswith(_MISS_MSG_PREFIX) or not _is_word(key[len(_MISS_MSG_PREFIX) :]):
        return None
    if not isinstance(params, dict) or len(params) > 8:
        return None
    out: dict[str, Any] = {}
    for name, value in params.items():
        if not _is_word(name, 24):
            return None
        if _is_finite_number(value) or _is_word(value, 24):
            out[name] = value
        elif (
            isinstance(value, dict)
            and value.get("$t") in _MISS_PARAM_TYPES
            and all(_is_finite_number(v) or _is_word(v, 12) for k, v in value.items() if k != "$t")
            and set(value) <= {"$t", "f", "unit", "d", "s"}
        ):
            out[name] = dict(value)
        else:
            return None
    return {"key": key, "params": out}


def _sanitize_misses(raw: Any, now: datetime, days: dict[str, int]) -> list[dict[str, Any]]:
    """Type-validate the per-miss records: inside the window, on a day that still counts, oldest first, capped."""
    if not isinstance(raw, list) or not days:
        return []
    rows: list[tuple[datetime, dict[str, Any]]] = []
    for item in raw[-(MAX_PROMISE_MISSES * 2) :]:
        if not isinstance(item, dict) or _ts_in_window(item.get("ts"), now) is None:
            continue
        ts = datetime.fromisoformat(item["ts"])
        if _local_date(ts, now).isoformat() not in days:
            continue
        rows.append((ts, {"ts": item["ts"], "msg": _safe_miss_msg(item.get("msg"))}))
    with contextlib.suppress(TypeError):  # an aware and a naive time cannot be compared: keep the stored order
        rows.sort(key=lambda r: r[0])
    return [r for _ts, r in rows[-MAX_PROMISE_MISSES:]]


def _sanitize_excused(raw: Any, now: datetime) -> dict[str, dict[str, Any]]:
    """Type-validate ``{excused_by: {days: {date: {runs, minutes}}, last_ts}}`` (Issues #1260, #1490)."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    today = now.date()
    for by, row in raw.items():
        if not isinstance(by, str) or not isinstance(row, dict) or len(out) >= MAX_EXCUSED_REASONS:
            continue
        days_raw = row.get("days")
        if not isinstance(days_raw, dict):
            continue  # pre-#1490 lifetime totals: discarded
        days: dict[str, dict[str, Any]] = {}
        for d, b in sorted(days_raw.items(), key=lambda kv: str(kv[0])):
            if not _bucket_in_window(d, today) or not isinstance(b, dict):
                continue
            runs, minutes = b.get("runs"), b.get("minutes")
            if not _is_count(runs, allow_zero=True) or not _is_minutes(minutes):
                continue
            if runs or minutes:
                days[d] = {"runs": runs, "minutes": round(float(minutes), 1)}
        days = dict(list(days.items())[-(PROMISE_STATS_WINDOW_DAYS + 2) :])
        if not days:
            continue
        out[by] = {
            "days": days,
            "runs": sum(b["runs"] for b in days.values()),
            "minutes": round(sum(b["minutes"] for b in days.values()), 1),
            "last_ts": _ts_in_window(row.get("last_ts"), now),
        }
    return out


def prune_promise_stats(stats: dict[str, dict[str, Any]], now: datetime) -> dict[str, dict[str, Any]]:
    """Drop days older than the window and re-derive the sums, in place; returns ``stats``."""
    fresh = sanitize_promise_stats(stats, set(stats), now)
    stats.clear()
    stats.update(fresh)
    return stats


def bump_promise_stats(
    stats: dict[str, dict[str, Any]],
    key: str,
    ts: datetime,
    now: datetime,
    msg: dict[str, Any] | None = None,
) -> None:
    """Count one hit for ``key`` on ``ts``'s local date (in place), then prune to the window.

    ``msg`` is the miss's occupant sentence as a message wire (``Hit.msg.to_wire()``); the time and the sentence are
    kept as one record of the ``misses`` list (the Analysis tab lists every miss).
    """
    entry = stats.setdefault(key, {"days": {}, "hits": 0, "last_ts": None})
    days = entry.setdefault("days", {})
    day = _local_date(ts, now).isoformat()
    days[day] = int(days.get(day, 0)) + 1
    entry["last_ts"] = ts.isoformat()
    misses = entry.get("misses")
    if not isinstance(misses, list):
        misses = entry["misses"] = []
    misses.append({"ts": ts.isoformat(), "msg": _safe_miss_msg(msg)})
    prune_promise_stats(stats, now)


def bump_promise_excused(
    stats: dict[str, dict[str, Any]],
    key: str,
    excused_by: str,
    ts: datetime,
    minutes: float,
    *,
    new_run: bool,
    now: datetime,
) -> None:
    """Count excused time for ``key`` under ``excused_by`` (in place), apart from hits (Issues #1260, #1490).

    Never adds a hit: an entry that was only ever excused has ``hits == 0``. The run and the minutes land
    on ``ts``'s local date; the growth of a run that spans midnight lands on the day it was counted.
    """
    entry = stats.setdefault(key, {"days": {}, "hits": 0, "last_ts": None})
    entry.setdefault("days", {})
    row = entry.setdefault("excused", {}).setdefault(excused_by, {"days": {}, "runs": 0, "minutes": 0.0})
    bucket = row.setdefault("days", {}).setdefault(_local_date(ts, now).isoformat(), {"runs": 0, "minutes": 0.0})
    if new_run:
        bucket["runs"] = int(bucket.get("runs", 0)) + 1
    bucket["minutes"] = round(float(bucket.get("minutes", 0.0)) + max(0.0, minutes), 1)
    row["last_ts"] = ts.isoformat()
    prune_promise_stats(stats, now)


def engine_comfort_target_f(engine: Any) -> float | None:
    """The comfort target behind the thermostat's setpoint while the remote loop holds an offset (Issue #1678).

    The ONE reader production's promise reading and the simulation adapter share (``Reading.comfort_target_f``):
    ``SetpointSteering.remote_comfort_target_f()``; None when there is no engine, no offset or the read fails.
    """
    getter = getattr(getattr(engine, "steering", None), "remote_comfort_target_f", None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except Exception:  # noqa: BLE001 - a promise reading must never break a listener or a cycle
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
