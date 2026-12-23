"""Linked zones: a main zone and the zones of rooms that have their own heating or cooling (Issue #1986).

Occupant view: a home with one main system and, say, a heat pump in two rooms has a zone for each. Linking a room's zone
to the main zone makes them work as one home: they never heat and cool against each other, one of them can be told to
go first (heating and cooling chosen separately; the other then waits a little below its own target and steps in when
the first cannot keep up), and, to learn each device on its own, they can take turns at heat or cooling that is needed
anyway. Each zone keeps its own temperatures, schedule and learning. A zone without a link is never touched by this
module.

What this module holds (pure: no Home Assistant, no clock, no logging):

* :class:`ZoneView`: what one zone looks like now; built by the coordinator, one per linked zone.
* :class:`LinkedGroup`: the group's memory (which direction leads, who stepped in, whose turn it is) and
  :meth:`LinkedGroup.decide`, which answers for every zone: is one family blocked, and how far does it stand back.

Rules, in this order:

0. **What heats the house** (``house``, set on the main zone; heating only). ``HOUSE_EACH``: every zone by its own
   order. ``HOUSE_MAIN``: the main zone heats, the rooms' heating is blocked. ``HOUSE_ROOMS``: each room heats itself,
   the main zone's heating is blocked. A blocked zone still heats at its lowest safe temperature. When a device that
   should heat is unavailable, :class:`HouseTakeover` says who may stand in, by the main zone's Backup takeover choice.
   The heating orders do not apply meanwhile; cooling always follows rules 1 to 3.
1. **Never against each other.** When one zone needs heat while another needs cooling, the zone furthest from its
   target goes first and the opposite family is blocked in the others. The direction changes only when the other side is
   clearly worse off (``SWITCH_MARGIN_F``) and the present one has had ``DIRECTION_MIN_S``.
2. **Who goes first** (``Link.heating`` / ``Link.cooling``). The zone that waits holds ``STAND_BACK_F`` short of its
   target. After ``STEP_IN_AFTER_S`` still more than ``STEP_IN_BELOW_F`` short of it, it steps in and runs to its own
   target. It never waits for a zone that cannot do the job now.
3. **Taking turns** (for the user: testing each device on its own). One zone runs alone for a bounded time while the
   others hold back, only when that zone needs to run anyway and the others are close to their targets. It ends at once
   when another zone gets too far from its target. Only the zones the caller names take part (``turns``): away by
   default, at home when the room allows it.

Temperatures are internal degrees F.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from .source_router import BACKUP_TAKEOVER_IMMEDIATE, HOLD_TAKEOVER, LimitInputs, release_limit
from .time_utils import seconds_since

FAMILY_HEAT = "heat"
FAMILY_COOL = "cool"
FAMILIES: tuple[str, str] = (FAMILY_HEAT, FAMILY_COOL)

ORDER_TOGETHER = "together"
ORDER_ROOM_FIRST = "room_first"
ORDER_MAIN_FIRST = "main_first"
ORDERS: tuple[str, ...] = (ORDER_TOGETHER, ORDER_ROOM_FIRST, ORDER_MAIN_FIRST)

HOUSE_EACH = "each_zone"  # every zone by its own heating order (the default)
HOUSE_MAIN = "main_zone"  # the main zone heats the house
HOUSE_ROOMS = "rooms"  # each room heats itself
HOUSE_OPTIONS: tuple[str, ...] = (HOUSE_EACH, HOUSE_MAIN, HOUSE_ROOMS)

WHY_HOUSE = "house"  # the house-wide heating choice says another system heats
WHY_OPPOSITE = "opposite"  # another linked zone needs the opposite and is further from its target
WHY_ORDER = "order"  # the other zone goes first
WHY_TURN = "turn"  # another zone has its turn to run alone

# Two-way tunables, chosen from simulated homes (Issue #1986)
SWITCH_MARGIN_F = 1.0
DIRECTION_MIN_S = 1800.0
STAND_BACK_F = 1.0
STEP_IN_BELOW_F = 0.5
STEP_IN_AFTER_S = 3600.0
TURN_HOLD_BACK_F = 3.0
TURN_LENGTH_S = 3600.0
TURN_LENGTH_SLOW_S = 5400.0  # radiators and underfloor need longer to show what they do
TURN_GAP_S = 3600.0
TURN_MAX_AWAY_PER_DAY = 6
TURN_MAX_HOME_PER_DAY = 4
TURN_OTHERS_CLOSE_F = 0.6
TURN_CUT_AWAY_F = 1.5
TURN_CUT_HOME_F = 1.0


@dataclass(frozen=True)
class Link:
    """A room zone's link to its main zone."""

    main: str  # the main zone's config entry id
    heating: str = ORDER_TOGETHER
    cooling: str = ORDER_TOGETHER

    def order(self, family: str) -> str:
        """The choice for heating or cooling."""
        return self.heating if family == FAMILY_HEAT else self.cooling


@dataclass(frozen=True)
class ZoneView:
    """One zone now. ``can`` holds the families its device may run now (equipment, season, lockouts, an open door);
    empty for a zone Climate Advisor is not running (automation off, unavailable, held by hand)."""

    zone: str
    reading_f: float | None
    floor_f: float | None
    ceiling_f: float | None
    can: frozenset[str] = frozenset()
    slow: bool = False  # radiators or underfloor heating
    running: str | None = None  # the family its device runs now (a run goes on a little past the target)
    safe_low_f: float | None = None
    safe_high_f: float | None = None
    equipment: frozenset[str] = frozenset(FAMILIES)  # the families its device has at all
    available: bool = True  # its device answers

    def need_f(self, family: str) -> float | None:
        """How far past its own target edge the zone is (negative: comfortable); None when not known."""
        edge = self.floor_f if family == FAMILY_HEAT else self.ceiling_f
        if self.reading_f is None or edge is None:
            return None
        return edge - self.reading_f if family == FAMILY_HEAT else self.reading_f - edge

    def unsafe(self, family: str) -> bool:
        """Past the zone's lowest (heat) or highest (cool) safe temperature: it waits for nobody then."""
        limit = self.safe_low_f if family == FAMILY_HEAT else self.safe_high_f
        if self.reading_f is None or limit is None:
            return False
        return self.reading_f <= limit if family == FAMILY_HEAT else self.reading_f >= limit


@dataclass(frozen=True)
class Share:
    """What one zone does for the others now; the default changes nothing."""

    blocked: frozenset[str] = frozenset()  # the families it may use only past its lowest / highest safe temperature
    back_heat_f: float = 0.0  # how far below its target it holds
    back_cool_f: float = 0.0  # how far above its target it holds
    why: str | None = None
    other: str | None = None  # the zone it does this for
    house: bool = False  # heating is blocked by the house-wide choice (it lasts until the choice or a device changes)

    @property
    def any(self) -> bool:
        """Whether this changes anything."""
        return bool(self.blocked) or self.back_heat_f > 0 or self.back_cool_f > 0


NO_SHARE = Share()


@dataclass
class Turn:
    """One zone running alone."""

    zone: str
    family: str
    since: datetime
    length_s: float


@dataclass
class LinkedGroup:
    """The memory of one main zone and its room zones. In memory only: after a restart every zone starts afresh."""

    direction: str | None = None
    direction_since: datetime | None = None
    leader: str | None = None
    behind_since: dict[tuple[str, str], datetime] = field(default_factory=dict)
    stepped_in: set[tuple[str, str]] = field(default_factory=set)
    turn: Turn | None = None
    turn_ended: datetime | None = None
    turns_day: str | None = None
    turns_today: int = 0
    last_turn: dict[str, datetime] = field(default_factory=dict)

    def decide(
        self,
        views: Sequence[ZoneView],
        links: Mapping[str, Link],
        *,
        now: datetime,
        home: bool,
        turns: Mapping[str, frozenset[str]] | None = None,
        turn_wants: Mapping[str, frozenset[str]] | None = None,
        house: str = HOUSE_EACH,
        standing_in: frozenset[str] = frozenset(),
    ) -> dict[str, Share]:
        """Each zone's share now. ``views``: the main zone and its room zones; ``links``: the room zones' links.

        ``home``: whether anyone is home. ``turns``: for heating and cooling, the zones that may take turns now
        (:func:`turn_members`);
        ``turn_wants``: those of them whose own device still needs time alone (None: all).
        ``house`` / ``standing_in``: the house-wide heating choice and the zones that heat anyway for an
        unavailable one (``HouseTakeover``).
        """
        shares = {v.zone: NO_SHARE for v in views}
        if len(views) < 2 or not links:
            self._reset()
            return shares
        heats = house_heaters(views, links, house)
        for view in views:
            if heats is not None and view.zone not in heats and view.zone not in standing_in:
                shares[view.zone] = Share(
                    blocked=frozenset({FAMILY_HEAT}),
                    why=WHY_HOUSE,
                    other=min(heats) if len(heats) == 1 else None,
                    house=True,
                )
        # What a zone may not do is nothing it needs; past its safe temperature it may.
        views = [
            replace(v, can=v.can - shares[v.zone].blocked)
            if shares[v.zone].blocked and not v.unsafe(FAMILY_HEAT)
            else v
            for v in views
        ]
        self._pick_direction(views, now)
        for view in views:
            if self.direction and self.leader != view.zone:
                other_family = FAMILY_COOL if self.direction == FAMILY_HEAT else FAMILY_HEAT
                if other_family in view.can and not view.unsafe(other_family):
                    shares[view.zone] = Share(
                        blocked=shares[view.zone].blocked | {other_family},
                        why=WHY_OPPOSITE,
                        other=self.leader,
                        house=shares[view.zone].house,
                    )
        if heats is not None:  # one system heats: no heating order and no heating turn, cooling as always
            views = [replace(v, can=v.can - {FAMILY_HEAT}) for v in views]
        by_zone = {v.zone: v for v in views}
        turns = turns if turns is not None and self.direction is None else {}
        self._take_turns(views, now=now, home=home, turns=turns, wants=turn_wants)
        for view in views:
            mine = shares[view.zone]
            if mine.why == WHY_OPPOSITE:
                continue
            if self.turn is not None and view.zone in turns.get(self.turn.family, ()):
                if view.zone == self.turn.zone or self.turn.family not in view.can:
                    continue
                more = _back(self.turn.family, TURN_HOLD_BACK_F, WHY_TURN, self.turn.zone)
            else:
                more = self._wait(view, by_zone, links, now)
            if more.any:
                shares[view.zone] = replace(more, blocked=mine.blocked, house=mine.house)
        return shares

    def _reset(self) -> None:
        self.direction = self.direction_since = self.leader = self.turn = None
        self.behind_since.clear()
        self.stepped_in.clear()

    def _pick_direction(self, views: Sequence[ZoneView], now: datetime) -> None:
        """Rule 1: a direction exists only while different zones need opposite things."""
        worst: dict[str, tuple[float, str]] = {}
        for family in FAMILIES:
            needs = [
                (max(n, 0.0), v.zone)
                for v in views
                if family in v.can and (n := v.need_f(family)) is not None and (n > 0 or v.running == family)
            ]
            if needs:
                worst[family] = max(needs)
        if len(worst) < 2:
            self.direction = self.direction_since = self.leader = None
            return
        heat, cool = worst[FAMILY_HEAT][0], worst[FAMILY_COOL][0]
        if self.direction is None or self.direction_since is None:
            chosen = FAMILY_HEAT if heat >= cool else FAMILY_COOL
        else:
            mine, theirs = (heat, cool) if self.direction == FAMILY_HEAT else (cool, heat)
            other = FAMILY_COOL if self.direction == FAMILY_HEAT else FAMILY_HEAT
            held = seconds_since(self.direction_since, now=now)
            chosen = other if theirs > mine + SWITCH_MARGIN_F and held >= DIRECTION_MIN_S else self.direction
        # A zone past its safe temperature goes first at once, whatever the others need.
        unsafe = [f for f in FAMILIES if any(v.unsafe(f) and f in v.can for v in views)]
        if len(unsafe) == 1:
            chosen = unsafe[0]
        if chosen != self.direction:
            self.direction, self.direction_since = chosen, now
        self.leader = worst[chosen][1]

    def _wait(self, view: ZoneView, by_zone: Mapping[str, ZoneView], links: Mapping[str, Link], now: datetime) -> Share:
        """Rule 2: the share of a zone that lets another go first."""
        heat = self._wait_family(view, FAMILY_HEAT, by_zone, links, now)
        cool = self._wait_family(view, FAMILY_COOL, by_zone, links, now)
        if heat is None and cool is None:
            return NO_SHARE
        return Share(
            back_heat_f=STAND_BACK_F if heat else 0.0,
            back_cool_f=STAND_BACK_F if cool else 0.0,
            why=WHY_ORDER,
            other=heat or cool,
        )

    def _wait_family(
        self, view: ZoneView, family: str, by_zone: Mapping[str, ZoneView], links: Mapping[str, Link], now: datetime
    ) -> str | None:
        """The zone ``view`` waits for in ``family``, or None. Keeps the step-in state."""
        key = (view.zone, family)
        first = next((z for z in _goes_first(view.zone, family, links) if family in _can(by_zone.get(z))), None)
        need = view.need_f(family)
        if first is None or family not in view.can or need is None:
            self.behind_since.pop(key, None)
            self.stepped_in.discard(key)
            return None
        if key in self.stepped_in:
            if need > 0:
                return None
            self.stepped_in.discard(key)
        if need <= STEP_IN_BELOW_F:
            self.behind_since.pop(key, None)
        elif seconds_since(self.behind_since.setdefault(key, now), now=now) >= STEP_IN_AFTER_S:
            self.behind_since.pop(key, None)
            self.stepped_in.add(key)
            return None
        return first

    def _take_turns(
        self,
        views: Sequence[ZoneView],
        *,
        now: datetime,
        home: bool,
        turns: Mapping[str, frozenset[str]],
        wants: Mapping[str, frozenset[str]] | None,
    ) -> None:
        """Rule 3: end the running turn when it is over, else start one when it costs nobody comfort."""
        day = now.date().isoformat()
        if day != self.turns_day:
            self.turns_day, self.turns_today = day, 0
        if self.turn is not None:
            limit = TURN_CUT_HOME_F if home else TURN_CUT_AWAY_F
            family = self.turn.family
            members = turns.get(family, frozenset())
            allowed = self.turn.zone in members and len(members) > 1
            others_far = any(
                (n := v.need_f(family)) is not None and n > limit
                for v in views
                if v.zone != self.turn.zone and v.zone in members and family in v.can
            )
            alone = next((v for v in views if v.zone == self.turn.zone), None)
            over = seconds_since(self.turn.since, now=now) >= self.turn.length_s
            if not allowed or others_far or over or family not in _can(alone):
                self.turn, self.turn_ended = None, now
            return
        most = TURN_MAX_HOME_PER_DAY if home else TURN_MAX_AWAY_PER_DAY
        if not any(turns.values()) or self.turns_today >= most:
            return
        if self.turn_ended is not None and seconds_since(self.turn_ended, now=now) < TURN_GAP_S:
            return
        for view in sorted(views, key=lambda v: self.last_turn.get(v.zone, now - timedelta(days=3650))):
            for family in FAMILIES:
                need = view.need_f(family)
                members = turns.get(family, frozenset())
                if view.zone not in members or family not in view.can or need is None or need <= 0:
                    continue
                if wants is not None and view.zone not in wants.get(family, ()):
                    continue
                others = [v for v in views if v.zone != view.zone and v.zone in members and family in v.can]
                close = all((n := v.need_f(family)) is not None and n <= TURN_OTHERS_CLOSE_F for v in others)
                if others and close:
                    length = TURN_LENGTH_SLOW_S if view.slow else TURN_LENGTH_S
                    self.turn = Turn(view.zone, family, now, length)
                    self.last_turn[view.zone] = now
                    self.turns_today += 1
                    return


def turn_members(main: str, rooms: Mapping[str, Iterable[str]]) -> dict[str, frozenset[str]]:
    """The zones that may take turns, for heating and for cooling. ``rooms``: the rooms that take part now, with the
    jobs each still has to learn. The main zone takes part whenever a room does."""
    out = {f: frozenset(room for room, families in rooms.items() if f in families) for f in FAMILIES}
    return {f: zones | {main} if zones else zones for f, zones in out.items()}


def house_heaters(views: Sequence[ZoneView], links: Mapping[str, Link], house: str) -> frozenset[str] | None:
    """The zones the house-wide choice lets heat, or None when it does not apply: each zone by its own order, or no
    chosen zone has a device that can heat (nobody waits for a system that cannot do the job)."""
    if house == HOUSE_MAIN:
        chosen = [v for v in views if v.zone not in links]
    elif house == HOUSE_ROOMS:
        chosen = [v for v in views if v.zone in links]
    else:
        return None
    heats = frozenset(v.zone for v in chosen if FAMILY_HEAT in v.equipment)
    return heats or None


@dataclass
class HouseTakeover:
    """Who heats when a device the house-wide choice relies on is unavailable (the rules of #1983).

    One room's device is enough: the main zone then heats the whole house. When the main zone's device is out, each
    room heats itself. Nothing changes before the device has been out for the whole wait, also after a restart. Once a
    stand-in has started, the device must answer without a break for the wait before switching back."""

    out_since: dict[str, datetime] = field(default_factory=dict)
    back_since: dict[str, datetime] = field(default_factory=dict)
    started: set[str] = field(default_factory=set)
    missing: str | None = None  # the zone whose device is out, while another stands in
    _next_s: float | None = None

    def next_change_s(self) -> float | None:
        """Seconds until a running wait ends (as of the last ``decide``), or None."""
        return self._next_s

    def decide(
        self,
        views: Sequence[ZoneView],
        links: Mapping[str, Link],
        *,
        house: str,
        policy: str,
        delay_s: float,
        margin_f: float,
        now: datetime,
        back_s: float = 0.0,
    ) -> frozenset[str]:
        """The zones that may heat although the choice says another system does."""
        heats = house_heaters(views, links, house) or frozenset()
        chosen = [v for v in views if v.zone in heats]
        failed: list[ZoneView] = []
        waits: list[float] = []
        for view in chosen:
            zone = view.zone
            if not view.available:
                self.back_since.pop(zone, None)
                left = delay_s - seconds_since(self.out_since.setdefault(zone, now), now=now)
                if left > 0 and self.missing != zone:
                    waits.append(left)
                else:
                    failed.append(view)
            elif zone in self.out_since and self.missing is not None:
                left = back_s - seconds_since(self.back_since.setdefault(zone, now), now=now)
                if left > 0:
                    waits.append(left)
                    failed.append(view)
                else:
                    self._forget(zone)
            else:
                self._forget(zone)
        for zone in set(self.out_since) - heats:
            self._forget(zone)
        self._next_s = min(waits) if waits else None
        others = [v for v in views if v.zone not in heats and FAMILY_HEAT in v.equipment]
        if not failed or not others:
            self.started, self.missing = set(), None
            return frozenset()
        self.started &= {v.zone for v in others}
        for view in others:
            # the main zone steps in for a cold room; a room steps in when it is cold itself
            judged = failed if house == HOUSE_ROOMS else [view]
            if view.zone not in self.started and any(_steps_in(j, policy, margin_f) for j in judged):
                self.started.add(view.zone)
        self.missing = failed[0].zone if self.started else None
        return frozenset(self.started)

    def _forget(self, zone: str) -> None:
        self.out_since.pop(zone, None)
        self.back_since.pop(zone, None)


def _steps_in(view: ZoneView, policy: str, margin_f: float) -> bool:
    """Whether the zone ``view`` is cold enough for a stand-in, by the Backup takeover choice."""
    if policy == BACKUP_TAKEOVER_IMMEDIATE:
        return True
    if view.reading_f is None or view.safe_low_f is None:
        return False
    limits = LimitInputs(view.floor_f, None, view.safe_low_f, math.inf, margin_f)
    limit = release_limit(HOLD_TAKEOVER, policy, FAMILY_HEAT, limits)
    return limit is not None and limit.crossed(view.reading_f) is not None


def _back(family: str, by_f: float, why: str, other: str) -> Share:
    heat = family == FAMILY_HEAT
    return Share(back_heat_f=by_f if heat else 0.0, back_cool_f=0.0 if heat else by_f, why=why, other=other)


def _can(view: ZoneView | None) -> frozenset[str]:
    return view.can if view is not None else frozenset()


def _goes_first(zone: str, family: str, links: Mapping[str, Link]) -> Iterable[str]:
    """The zones ``zone`` lets go first: a room its main zone, the main zone each room that goes first."""
    own = links.get(zone)
    if own is not None:
        return (own.main,) if own.order(family) == ORDER_MAIN_FIRST else ()
    return tuple(z for z, link in links.items() if link.main == zone and link.order(family) == ORDER_ROOM_FIRST)


def normalize_order(value: Any) -> str:
    """A stored heating or cooling choice; anything unknown reads as Together."""
    return value if isinstance(value, str) and value in ORDERS else ORDER_TOGETHER


def normalize_house(value: Any) -> str:
    """A stored house-wide heating choice; anything unknown reads as each zone by its own order."""
    return value if isinstance(value, str) and value in HOUSE_OPTIONS else HOUSE_EACH
