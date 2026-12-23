"""The source router: which thermostat of a two-source zone carries each command (Issue #1546, part 1).

Occupant view: a zone can have a second thermostat (for example a heat-pump split next to a pellet boiler on its own
thermostat). The heat source selector (``select.<zone>_heat_source``: Main / Second / Both) says which one the user
wants; the user's own automations set it. Climate Advisor still decides whether the zone needs heating or cooling,
and this module decides which thermostat does the job:

* heating goes to the selected source if it can heat, else to the other one; cooling the same with cool;
* **Both** runs every source that can do the job;
* every source not in use for the current job is turned off, **once** per job (``off_targets``);
* a change the user makes by hand on a source gets the zone's manual-change grace (``start_grace``): Climate Advisor
  leaves that source alone (no Off, no copy of a Both command) until the grace ends, then takes it back
  (``revisit_targets``), exactly as it does with a one-thermostat zone;
* a source that is unavailable is never chosen, so the other one takes over.

What each source can do comes from the modes its thermostat reports (``hvac_modes``); a thermostat that reports none
counts as able to do everything, the same "unknown is not nothing" rule as the zone capability (#1699).

The engine keeps driving ONE thermostat, the *lead* (the first source in use, the selected one first). Every engine
read and write of "the thermostat" follows the lead (``AutomationEngine.climate_entity``), and the engine's single
climate sender fans each command out to the other sources (``extra_calls``). A zone with one thermostat has no router
and behaves exactly as before.

Restart and reload: the router rebuilds its job and lead from the thermostats' live states (``initialize``). A source
not in use that is already off counts as handled (nothing is re-sent); one that is still running (a restart or reload
in the middle of a switch) is turned off once by the startup re-route, unless its manual-change grace is still
running. The grace deadlines live in a store the coordinator keeps across a reload (``adopt_grace_store``); a full
restart forgets them, so a source left running is taken back at start. A failover after the source in use went
unavailable is handled by the next re-route (``AutomationEngine.reroute_heat_sources``).

Source holds (Issue #1983): any feature can say "this source may not run now" with a ``SourceHold``; every plan the
router makes (``initialize`` / ``plan`` / ``note_job`` / ``refresh``) plans around the holds in force. The backup
takeover uses ``HOLD_TAKEOVER``: when the source in use stops responding, the other one is held until the source has
been unavailable for the zone's whole takeover delay (the strict wait, also after a restart), so a command sent during
a short Wi-Fi drop lands on the silent thermostat (which drops it, exactly as a one-thermostat zone's would) instead of
starting the backup. A takeover hold counts only while the held source would stand in for the missing one (it comes
second in the selection's order, the selection is not Both, and the missing source can do the job by the modes it
last reported). A held source can be let through (``lift``) until a named source is available again; the holds and
lifts live in memory only and are rebuilt from the live thermostats at start. With no hold, every plan is exactly the
plan without holds.

When a held source may run anyway is the release-limit table (``RELEASE_LIMITS``, one row per hold reason, read by
``release_limit``): the takeover row follows the zone's Backup takeover choice (Right away / Only if too cold or hot:
past the threshold in force by the margin / Never: past the lowest or highest safe temperature); a reason with no row
of its own uses the safe temperatures. An Off job never releases. The coordinator runs the one check for every reason.

Issue #1985: a hold can be limited to some job modes (``SourceHold.modes``): a thermostat set to Off while nobody is
home is held only for the families another thermostat can do (``HOLD_AWAY_OFF``). Its release-limit row is the safety
limits whatever the Backup takeover choice: a thermostat set to Off starts only once the room passes the lowest (or
highest) safe temperature.

Pure: no Home Assistant state or service access, no clock (callers pass ``now``; elapsed time is real seconds via
``time_utils.seconds_since``, Issue #1244), no logging.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .time_utils import seconds_since

HEAT_SOURCE_MAIN = "main"
HEAT_SOURCE_SECOND = "second"
HEAT_SOURCE_BOTH = "both"
HEAT_SOURCE_OPTIONS: tuple[str, str, str] = (HEAT_SOURCE_MAIN, HEAT_SOURCE_SECOND, HEAT_SOURCE_BOTH)
DEFAULT_HEAT_SOURCE = HEAT_SOURCE_MAIN

MODE_OFF = "off"
#: Climate services the router fans out to the other sources in use.
FANNED_SERVICES: frozenset[str] = frozenset({"set_hvac_mode", "set_temperature", "set_fan_mode"})
#: How long a mode write the router sent a source counts as its own when the change comes back (cloud lag).
OWN_ECHO_WINDOW_S = 120.0
#: How long the source in use must stay unavailable before the other one takes over (a short cloud blip is not a
#: failure); a source coming back is routed to again at once. The default of the zone's
#: ``backup_takeover_delay_seconds`` setting (Issue #1983; ``const.DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS``, the same
#: number).
SOURCE_FAILOVER_CONFIRM_S = 120.0
#: Issue #1983: the hold reason of the backup takeover (the source may not stand in for one that stopped responding).
HOLD_TAKEOVER = "takeover"
#: Issue #1985: the hold reason of a thermostat set to Off while nobody is home ("When away": Off on vacation / Off
#: when away or on vacation; ``safety_hold.py``).
HOLD_AWAY_OFF = "away_off"
#: The hold reason of a thermostat set to completely off while nobody is home: held out of every job and never released
#: or lifted, whatever the room temperature or the Backup takeover choice.
HOLD_FULL_OFF = "full_off"
#: Issue #1983: the hold reason of a thermostat that is responding again while the backup that took over still has the
#: job (the wait before switching back; ``source_switch_back.py``).
HOLD_SWITCH_BACK = "switch_back"
#: Issue #1983: the zone's Backup takeover choice -- what happens once the wait is over and the source in use is still
#: out: the other one takes over (Right away, the default), only past the margin or a safety limit (Only if too cold or
#: hot), or only past a safety limit (Never, just notify).
BACKUP_TAKEOVER_IMMEDIATE = "immediate"
BACKUP_TAKEOVER_IF_NEEDED = "if_needed"
BACKUP_TAKEOVER_NEVER = "never"
BACKUP_TAKEOVER_OPTIONS: tuple[str, str, str] = (
    BACKUP_TAKEOVER_IMMEDIATE,
    BACKUP_TAKEOVER_IF_NEEDED,
    BACKUP_TAKEOVER_NEVER,
)
DEFAULT_BACKUP_TAKEOVER = BACKUP_TAKEOVER_IMMEDIATE
_UNAVAILABLE = frozenset({"unavailable", "unknown"})
#: hvac_action values that say the equipment is not running (the mirror of hvac_action.HVAC_ACTION_REPORTS_NOT_RUNNING).
_ACTION_NOT_RUNNING = frozenset({"idle", "off"})
_ACTION_RUNNING = frozenset({"heating", "cooling"})


def normalize_heat_source(value: object) -> str:
    """The stored selector as one of ``HEAT_SOURCE_OPTIONS`` (anything else, or unset, is Main)."""
    return value if isinstance(value, str) and value in HEAT_SOURCE_OPTIONS else DEFAULT_HEAT_SOURCE


def normalize_backup_takeover(value: object) -> str:
    """The stored Backup takeover choice as one of ``BACKUP_TAKEOVER_OPTIONS`` (anything else, or unset, is Right
    away, Issue #1983)."""
    return value if isinstance(value, str) and value in BACKUP_TAKEOVER_OPTIONS else DEFAULT_BACKUP_TAKEOVER


def second_source_of(config: Mapping[str, Any], main: str, key: str) -> str | None:
    """The configured second thermostat (``config[key]``), or None when unset, malformed or the main one itself."""
    raw = config.get(key)
    if not isinstance(raw, str) or not raw or raw == main:
        return None
    return raw


@dataclass(frozen=True)
class SourceView:
    """A snapshot of one thermostat: the facts the router decides on."""

    entity_id: str
    available: bool
    mode: str | None
    hvac_modes: frozenset[str]

    @classmethod
    def from_state(cls, entity_id: str, state: Any) -> SourceView:
        """Build from a Home Assistant ``State`` (or None). Missing or ``unavailable``/``unknown`` is unavailable."""
        raw_state = getattr(state, "state", None) if state is not None else None
        available = isinstance(raw_state, str) and raw_state not in _UNAVAILABLE and bool(raw_state)
        attrs = getattr(state, "attributes", None) or {}
        modes = attrs.get("hvac_modes") if isinstance(attrs, Mapping) else None
        parsed = frozenset(str(m) for m in modes) if isinstance(modes, (list, tuple)) else frozenset()
        return cls(entity_id, available, raw_state if available else None, parsed)

    def can_do(self, mode: str) -> bool:
        """True when this thermostat reports ``mode`` (heat / cool / any other), or reports no modes at all."""
        if mode == MODE_OFF:
            return True
        if not self.hvac_modes:
            return True
        return mode in self.hvac_modes

    @property
    def is_off(self) -> bool:
        """True when the thermostat reports Off."""
        return self.mode == MODE_OFF


@dataclass(frozen=True)
class SourcePlan:
    """Which sources carry a job: ``active`` (selected first) and the ``lead`` the engine drives."""

    mode: str
    active: tuple[str, ...]
    lead: str


def order_for(selection: str, main: str, second: str) -> tuple[str, str]:
    """The two sources, preferred first: Second puts the second one first; Main and Both put the main one first."""
    return (second, main) if selection == HEAT_SOURCE_SECOND else (main, second)


def is_first_choice(selection: str, entity: str, main: str, second: str) -> bool:
    """True when ``entity`` comes first in ``selection``."""
    return order_for(selection, main, second)[0] == entity


@dataclass(frozen=True)
class SourceHold:
    """ "This source may not run now" (Issue #1983): ``entity`` is held for ``reason`` (a ``HOLD_*`` code).

    ``stands_in_for``: the hold counts only while ``entity`` would run in place of that source (the takeover hold).
    ``since``: when the hold started (the caller's clock; the router keeps no clock).
    ``modes`` (Issue #1985): the hold counts only for a job in these modes; None (the default) counts for every job."""

    entity: str
    reason: str
    stands_in_for: str | None = None
    since: datetime | None = None
    modes: frozenset[str] | None = None


def holds_in_force(
    selection: str,
    holds: Iterable[SourceHold],
    main: str,
    second: str,
    mode: str,
    known_modes: Mapping[str, frozenset[str]],
    lifted: Collection[str] = (),
) -> frozenset[str]:
    """The sources that may not run ``mode`` now (Issue #1983).

    A hold counts unless its entity is ``lifted``. One with ``stands_in_for`` counts only when the selection is not
    Both, that source comes first in ``order_for(selection)`` and it can do ``mode`` by ``known_modes`` (its last-known
    hvac_modes; unknown or empty = can do everything; Off always). One with ``modes`` counts only for a job in them
    (Issue #1985). A completely-off thermostat (``HOLD_FULL_OFF``) is never lifted, and a switch-back wait does not
    count while the other one is completely off."""
    first = order_for(selection, main, second)[0]
    blocked: set[str] = set()
    holds = tuple(holds)
    never = {hold.entity for hold in holds if hold.reason == HOLD_FULL_OFF}
    for hold in holds:
        if hold.entity in lifted and hold.reason != HOLD_FULL_OFF:
            continue
        if hold.reason == HOLD_SWITCH_BACK and never - {hold.entity}:
            continue  # the backup it waits for is completely off now: nothing keeps the job meanwhile
        if hold.modes is not None and mode not in hold.modes:
            continue
        missing = hold.stands_in_for
        if missing is not None:
            if selection == HEAT_SOURCE_BOTH or missing != first or missing == hold.entity:
                continue
            modes = known_modes.get(missing) or frozenset()
            if mode != MODE_OFF and modes and mode not in modes:
                continue
        blocked.add(hold.entity)
    return frozenset(blocked)


def plan_for(
    selection: str,
    views: Mapping[str, SourceView],
    main: str,
    second: str,
    mode: str,
    holds: Iterable[SourceHold] = (),
    known_modes: Mapping[str, frozenset[str]] | None = None,
    lifted: Collection[str] = (),
) -> SourcePlan:
    """Which sources run ``mode`` (the routing table of Issue #1546).

    Off: none are active and the lead is the preferred available source. Otherwise the capable available sources
    in preference order: all of them with Both, the first one otherwise. When no available source can do the job the
    preferred available one is the lead anyway, exactly as a one-thermostat zone would command it (the engine's zone
    capability normally prevents that, a zone can cool only if one of its sources can).

    Issue #1983: a source held now (``holds_in_force``) is never chosen. When every source still allowed is
    unavailable, the first allowed one is the lead (commands go to it and an offline thermostat drops them, exactly as
    a one-thermostat zone's would); the plan is never empty. No hold in force: exactly the plan without holds.
    """
    order = order_for(selection, main, second)
    held = tuple(holds)
    blocked = holds_in_force(selection, held, main, second, mode, known_modes or {}, lifted) if held else frozenset()
    allowed = [e for e in order if e not in blocked]
    usable = [e for e in allowed if views.get(e) is not None and views[e].available]
    preferred = usable[0] if usable else (allowed[0] if allowed else order[0])
    if mode == MODE_OFF:
        return SourcePlan(mode, (), preferred)
    capable = [e for e in usable if views[e].can_do(mode)]
    active = tuple(capable) if selection == HEAT_SOURCE_BOTH else tuple(capable[:1])
    if not active:
        return SourcePlan(mode, (preferred,), preferred)
    return SourcePlan(mode, active, active[0])


# ---- Issue #1983: when a held source may run anyway (the release-limit table) ---------------------------------------


@dataclass(frozen=True)
class ReleaseLimit:
    """How far the room may go before a held source is let run: below ``low_f`` (a heating job) or above ``high_f``
    (a cooling job), °F; None for a side that does not apply. ``basis``: ``"margin"`` (the Only if too cold or hot
    margin decided it) or ``"safety"`` (the lowest / highest safe temperature)."""

    low_f: float | None
    high_f: float | None
    basis: str

    def crossed(self, room_f: float) -> str | None:
        """``"low"`` / ``"high"`` when ``room_f`` is past that limit, else None."""
        if self.low_f is not None and room_f < self.low_f:
            return "low"
        if self.high_f is not None and room_f > self.high_f:
            return "high"
        return None


@dataclass(frozen=True)
class LimitInputs:
    """What every release-limit row reads, °F: the heating / cooling thresholds in force, the safety limits in force
    (``setpoint_combinations.safety_limits``) and the Only if too cold or hot margin."""

    heat_threshold_f: float | None
    cool_threshold_f: float | None
    safety_low_f: float
    safety_high_f: float
    margin_f: float


#: The job families a held source can be let run for; Off (a door/window pause, the whole-house fan, an Off day) and
#: the fan-only / dry jobs never release: nothing would run on a healthy zone either.
_HEAT_JOBS = frozenset({"heat", "heat_cool", "auto"})
_COOL_JOBS = frozenset({"cool", "heat_cool", "auto"})


def _safety_row(_policy: str, job: str, t: LimitInputs) -> ReleaseLimit | None:
    """The default row: the safety limits in force."""
    low = t.safety_low_f if job in _HEAT_JOBS else None
    high = t.safety_high_f if job in _COOL_JOBS else None
    return ReleaseLimit(low, high, "safety") if low is not None or high is not None else None


def _takeover_row(policy: str, job: str, t: LimitInputs) -> ReleaseLimit | None:
    """The backup takeover (``HOLD_TAKEOVER``): Only if too cold or hot releases past the threshold in force by the
    margin, never colder / warmer than the safety limit; Never (and Right away, whose hold the wait ends anyway) past
    the safety limit only."""
    if policy != BACKUP_TAKEOVER_IF_NEEDED:
        return _safety_row(policy, job, t)
    low: float | None = None
    high: float | None = None
    by_margin = False
    if job in _HEAT_JOBS:
        low = t.safety_low_f
        if t.heat_threshold_f is not None and t.heat_threshold_f - t.margin_f > t.safety_low_f:
            low, by_margin = t.heat_threshold_f - t.margin_f, True
    if job in _COOL_JOBS:
        high = t.safety_high_f
        if t.cool_threshold_f is not None and t.cool_threshold_f + t.margin_f < t.safety_high_f:
            high, by_margin = t.cool_threshold_f + t.margin_f, True
    if low is None and high is None:
        return None
    return ReleaseLimit(low, high, "margin" if by_margin else "safety")


#: One row per hold reason (Issue #1983): ``(policy, job, inputs) -> ReleaseLimit | None``. A reason with no row of its
#: own uses the safety limits (``_safety_row``); a feature adding a hold reason adds its row here, never a second check.
def _away_off_row(_policy: str, job: str, t: LimitInputs) -> ReleaseLimit | None:
    """A thermostat set to Off while nobody is home (``HOLD_AWAY_OFF``, Issue #1985): only past the lowest (heating)
    or highest (cooling) safe temperature, whatever the zone's Backup takeover choice."""
    return _safety_row(BACKUP_TAKEOVER_NEVER, job, t)


def _full_off_row(_policy: str, _job: str, _t: LimitInputs) -> ReleaseLimit | None:
    """A thermostat set to completely off while nobody is home (``HOLD_FULL_OFF``): never, whatever the room does."""
    return None


RELEASE_LIMITS: dict[str, Callable[[str, str, LimitInputs], ReleaseLimit | None]] = {
    HOLD_TAKEOVER: _takeover_row,
    HOLD_AWAY_OFF: _away_off_row,
    HOLD_FULL_OFF: _full_off_row,
}


def release_limit(reason: str, policy: str, job: str, inputs: LimitInputs) -> ReleaseLimit | None:
    """When a source held for ``reason`` may run ``job`` anyway (the release-limit table); None: never for this job."""
    row = RELEASE_LIMITS.get(reason, _safety_row)
    return row(normalize_backup_takeover(policy), job, inputs)


def job_from_live(selection: str, views: Mapping[str, SourceView], main: str, second: str) -> str:
    """The job the thermostats show now (after a restart, nothing remembered): the mode of the preferred source that
    is on, else of the other one, else Off."""
    for entity in order_for(selection, main, second):
        view = views.get(entity)
        if view is not None and view.available and view.mode and view.mode != MODE_OFF:
            return view.mode
    return MODE_OFF


def source_running(state_action: object, *, auto_credit: bool) -> bool:
    """Whether a source is running for learning purposes (the second-source learning mask, Issue #1546).

    Its own ``hvac_action`` decides: heating / cooling runs, idle / off does not. A thermostat that reports neither
    (missing, or ``auto`` like some radiator thermostats, #1756) is credited by ``auto_credit``: the selector uses it
    and the last command Climate Advisor sent it was not Off.
    """
    action = str(state_action).lower() if isinstance(state_action, str) else ""
    if action in _ACTION_RUNNING:
        return True
    if action in _ACTION_NOT_RUNNING:
        return False
    return auto_credit


@dataclass
class SourceRouter:
    """The routing state of one two-source zone (in memory only; see the module docstring for restart)."""

    main: str
    second: str
    job: str | None = None
    lead: str | None = None
    active: tuple[str, ...] = ()
    _epoch: tuple[str, str, tuple[str, ...]] | None = None
    _handled: set[str] = field(default_factory=set)
    _grace_until: dict[str, datetime] = field(default_factory=dict)
    _sent: dict[str, tuple[str, datetime]] = field(default_factory=dict)
    _wrote: dict[str, datetime] = field(default_factory=dict)
    _hand_mode: dict[str, str] = field(default_factory=dict)
    #: Issue #1862: the last mode sent to each source that it has not reported a mode change since (no window).
    _unanswered_mode: dict[str, str] = field(default_factory=dict)
    #: Issue #1983: the holds, keyed ``(entity, reason)``; the modes each source reported the last time it was
    #: available (a held takeover counts only for a job the missing source can do); and the lifted sources, each
    #: mapped to the sources whose return ends the lift.
    _holds: dict[tuple[str, str], SourceHold] = field(default_factory=dict)
    _known_modes: dict[str, frozenset[str]] = field(default_factory=dict)
    _lifted: dict[str, frozenset[str]] = field(default_factory=dict)

    @property
    def sources(self) -> tuple[str, str]:
        """Both thermostats, main first."""
        return (self.main, self.second)

    @property
    def initialized(self) -> bool:
        """True once the job and lead are known (``initialize`` or a first command)."""
        return self.lead is not None

    def initialize(self, selection: str, views: Mapping[str, SourceView]) -> SourcePlan:
        """Rebuild the job and lead from the live thermostats (start, restart, reload).

        A source not in use that is off or unavailable counts as handled (nothing is re-sent). One that is running is
        left unhandled, so the startup re-route (or the first command) turns it off once, unless it is in grace.
        """
        mode = job_from_live(selection, views, self.main, self.second)
        plan = self._plan_for(selection, views, mode)
        self.job = mode
        self.lead = plan.lead
        self.active = plan.active
        self._epoch = (mode, selection, plan.active)
        self._handled = {
            e
            for e in self.sources
            if e not in plan.active and (views.get(e) is None or not views[e].available or views[e].is_off)
        }
        return plan

    def plan(self, selection: str, views: Mapping[str, SourceView], mode: str | None = None) -> SourcePlan:
        """The plan for ``mode`` (default: the current job), without changing anything."""
        return self._plan_for(selection, views, mode or self.job or MODE_OFF)

    def note_job(self, selection: str, views: Mapping[str, SourceView], mode: str) -> SourcePlan:
        """A mode is about to be commanded: it becomes the job, and the lead follows it."""
        plan = self._plan_for(selection, views, mode)
        self.job = mode
        self.lead = plan.lead
        self._touch_epoch(selection, plan)
        return plan

    def refresh(self, selection: str, views: Mapping[str, SourceView]) -> SourcePlan:
        """Re-plan the current job (a selection change, a source going unavailable or coming back)."""
        plan = self._plan_for(selection, views, self.job or MODE_OFF)
        self.lead = plan.lead
        self._touch_epoch(selection, plan)
        return plan

    def _plan_for(self, selection: str, views: Mapping[str, SourceView], mode: str) -> SourcePlan:
        """``plan_for`` with this router's holds, known modes and lifts (Issue #1983)."""
        self.note_views(views)
        return plan_for(
            selection,
            views,
            self.main,
            self.second,
            mode,
            tuple(self._holds.values()),
            self._known_modes,
            frozenset(self._lifted),
        )

    def note_views(self, views: Mapping[str, SourceView]) -> None:
        """Remember the modes each available source reports, and end each lift once a source it waits for is back."""
        for entity in self.sources:
            view = views.get(entity)
            if view is not None and view.available:
                self._known_modes[entity] = view.hvac_modes
        for entity, until_back in list(self._lifted.items()):
            if any(views.get(e) is not None and views[e].available for e in until_back):
                self._lifted.pop(entity, None)

    # ---- Issue #1983: source holds ("this source may not run now") ------------------------------------------------

    def set_hold(self, hold: SourceHold) -> bool:
        """Hold ``hold.entity`` for ``hold.reason`` (replaces a hold of the same entity and reason). True when the
        hold is new or its source changed (re-setting the same hold keeps its ``since``)."""
        key = (hold.entity, hold.reason)
        old = self._holds.get(key)
        if old is not None and old.stands_in_for == hold.stands_in_for and old.modes == hold.modes:
            return False
        self._holds[key] = hold
        return True

    def clear_hold(self, entity: str, reason: str) -> bool:
        """End the hold of ``entity`` for ``reason``. True when there was one."""
        return self._holds.pop((entity, reason), None) is not None

    def clear_holds_for(self, stands_in_for: str) -> list[SourceHold]:
        """The source ``stands_in_for`` is back: end every hold that waited for it, and every lift that waited for it.
        Returns the holds ended."""
        ended = [h for h in self._holds.values() if h.stands_in_for == stands_in_for]
        for hold in ended:
            self._holds.pop((hold.entity, hold.reason), None)
        for entity, until_back in list(self._lifted.items()):
            if stands_in_for in until_back:
                self._lifted.pop(entity, None)
        return ended

    def holds(self) -> tuple[SourceHold, ...]:
        """Every hold set now (in force or not), oldest first."""
        return tuple(self._holds.values())

    def hold(self, entity: str, reason: str) -> SourceHold | None:
        """The hold of ``entity`` for ``reason``, or None."""
        return self._holds.get((entity, reason))

    def held_out(self, selection: str, mode: str) -> frozenset[str]:
        """The sources a plan for ``mode`` may not choose now (the holds in force, lifts applied)."""
        return holds_in_force(
            selection, self._holds.values(), self.main, self.second, mode, self._known_modes, frozenset(self._lifted)
        )

    def lift(self, entity: str, until_back: frozenset[str]) -> bool:
        """Let ``entity`` run despite its holds until one of ``until_back`` is available again. True when changed."""
        if self._lifted.get(entity) == until_back:
            return False
        self._lifted[entity] = frozenset(until_back)
        return True

    def lifted(self) -> frozenset[str]:
        """The sources let through despite their holds."""
        return frozenset(self._lifted)

    def known_modes(self) -> dict[str, frozenset[str]]:
        """The modes each source reported the last time it was available (a copy; Issue #1985)."""
        return dict(self._known_modes)

    def _touch_epoch(self, selection: str, plan: SourcePlan) -> None:
        """A new job family, selection or set of sources in use starts a new epoch: each source not in use may be
        turned off once again."""
        self.active = plan.active
        epoch = (plan.mode, selection, plan.active)
        if epoch != self._epoch:
            self._epoch = epoch
            self._handled = set()

    def off_targets(self, plan: SourcePlan, views: Mapping[str, SourceView], now: datetime) -> list[str]:
        """The sources to turn off now for ``plan``: not in use, not the lead (it gets the command itself), on,
        available, not already turned off in this epoch and not in a manual-change grace. Each is marked handled."""
        out: list[str] = []
        for entity in self.sources:
            if entity in plan.active or entity == plan.lead or entity in self._handled:
                continue
            view = views.get(entity)
            if view is None or not view.available:
                continue
            if view.is_off:
                self._handled.add(entity)
                continue
            if self.in_grace(entity, now):
                continue
            self._handled.add(entity)
            out.append(entity)
        return out

    def forget_off(self, entity: str) -> None:
        """``entity`` may have been switched on out of sight (it was not responding): it may be turned off once more."""
        self._handled.discard(entity)

    def adopt_grace_store(self, store: dict[str, datetime]) -> None:
        """Keep the grace deadlines in ``store`` (the coordinator's, kept across a reload of the zone)."""
        store.update(self._grace_until)
        self._grace_until = store

    def start_grace(self, entity: str, now: datetime, seconds: float, *, mode: str | None = None) -> datetime:
        """A manual change on ``entity``: leave it alone for ``seconds`` (the zone's manual-change grace). ``mode`` is
        the mode the user left it in (the learning mask credits a running mode). Returns when the grace ends."""
        start = now.astimezone(UTC) if now.tzinfo is not None else now  # real seconds across a DST change
        until = start + timedelta(seconds=max(0.0, seconds))
        self._grace_until[entity] = until
        self._handled.add(entity)
        if mode is not None:
            self._hand_mode[entity] = mode
        return until

    def hand_mode(self, entity: str) -> str | None:
        """The mode the user last left ``entity`` in by hand (None: no hand change since start, or taken back since)."""
        return self._hand_mode.get(entity)

    def revisit_targets(
        self, plan: SourcePlan, views: Mapping[str, SourceView], now: datetime
    ) -> tuple[list[str], list[str]]:
        """Take the sources back once their grace is over: ``(offs, rejoin)``.

        ``offs``: sources not in use that are on, available and not in grace, whatever was sent before (the grace is
        what kept them on). ``rejoin``: sources in use, other than the lead, that do not show the job's mode and are
        not in grace (a Both source the user had changed). Each source taken back loses its hand-change memory.
        """
        offs: list[str] = []
        rejoin: list[str] = []
        for entity in self.sources:
            view = views.get(entity)
            if view is None or not view.available or self.in_grace(entity, now):
                continue
            if entity not in plan.active and entity != plan.lead:
                if not view.is_off:
                    offs.append(entity)
                self._handled.add(entity)
                self._hand_mode.pop(entity, None)
            elif entity != plan.lead and plan.mode != MODE_OFF and view.mode != plan.mode:
                rejoin.append(entity)
                self._hand_mode.pop(entity, None)
        return offs, rejoin

    def in_grace(self, entity: str, now: datetime) -> bool:
        """True while a manual change on ``entity`` is in its grace."""
        until = self._grace_until.get(entity)
        if until is None:
            return False
        try:
            if now < until:
                return True
        except TypeError:  # naive / aware mix: a grace never holds a source forever
            pass
        self._grace_until.pop(entity, None)
        return False

    def note_sent(self, entity: str, mode: str, now: datetime) -> None:
        """Remember the last mode Climate Advisor sent ``entity`` (own-echo check and the ``auto`` learning credit)."""
        self._sent[entity] = (mode, now)
        self._wrote[entity] = now
        self._unanswered_mode[entity] = mode

    def note_write(self, entity: str, now: datetime) -> None:
        """Remember that Climate Advisor wrote to ``entity`` (any climate service)."""
        self._wrote[entity] = now

    def wrote_recently(self, entity: str, now: datetime) -> bool:
        """True when Climate Advisor wrote to ``entity`` less than ``OWN_ECHO_WINDOW_S`` ago (its echo is its own)."""
        when = self._wrote.get(entity)
        if when is None:
            return False
        try:
            return seconds_since(when, now=now) < OWN_ECHO_WINDOW_S
        except TypeError:
            return False

    def credited_mode(self, entity: str, shown: str | None) -> str | None:
        """The mode ``entity`` was left in, for crediting a run it reports only as ``auto``: the user's hand mode,
        else the last mode Climate Advisor sent it, else the mode it shows (``shown``)."""
        return self.hand_mode(entity) or self.last_sent_mode(entity) or shown

    def last_sent_mode(self, entity: str) -> str | None:
        """The last mode Climate Advisor sent ``entity`` since start (None: none)."""
        sent = self._sent.get(entity)
        return sent[0] if sent else None

    def is_late_own_echo(self, entity: str, mode: str | None) -> bool:
        """True when ``mode`` is the last mode Climate Advisor sent ``entity`` and it is the first mode change the
        source reports since (Issue #1862): a throttled cloud thermostat shows a write after ``OWN_ECHO_WINDOW_S``."""
        return mode is not None and self._unanswered_mode.get(entity) == mode

    def note_shown_mode(self, entity: str) -> None:
        """``entity`` reported a mode change: the last mode sent to it is answered, or contradicted (Issue #1862)."""
        self._unanswered_mode.pop(entity, None)

    def is_own_echo(self, entity: str, mode: str | None, now: datetime) -> bool:
        """True when ``entity`` now reporting ``mode`` is a mode write the router sent it moments ago."""
        sent = self._sent.get(entity)
        if sent is None or mode is None or sent[0] != mode:
            return False
        try:
            return seconds_since(sent[1], now=now) < OWN_ECHO_WINDOW_S
        except TypeError:
            return False


def views_of(entities: Iterable[str], get_state: Any) -> dict[str, SourceView]:
    """``SourceView`` of each entity, read with ``get_state(entity_id)`` (``hass.states.get``)."""
    return {e: SourceView.from_state(e, get_state(e)) for e in entities}
