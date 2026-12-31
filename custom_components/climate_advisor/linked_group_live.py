"""The linked zones' shared decision in the running home (Issue #1986).

Occupant view: a main zone and its rooms act as one home. What heats the house (a choice on the main zone), who goes
first in a room, and never heating one against cooling another are decided here, once for all of them, and each zone is
told how far to hold back. Each zone's own engine still commands its own thermostat.

The main zone's coordinator owns one :class:`LinkedGroupRunner`. It runs on the main zone's 5-minute check, when a
linked zone's thermostat starts, stops or drops out, when a choice changes and when a linked zone loads. The rules are
in ``linked_group.py`` (pure); the result reaches a zone's band through ``AutomationEngine.set_linked_hold``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from . import i18n, linked_zones, linked_zones_live, zone_registry
from . import linked_group as lg
from .comfort_periods import active_period
from .const import (
    CONF_HEATING_SYSTEM,
    CONF_LINKED_COOLING_ORDER,
    CONF_LINKED_HEATING_ORDER,
    CONF_LINKED_HOUSE_HEATING,
    CONF_LINKED_TURNS_WHEN_HOME,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
    is_unavailable_state,
)
from .engine_inputs import decide_sync
from .safety_hold import HOLD_LINKED, SafetyHold
from .schedule_times import _in_sleep_window
from .setpoint_combinations import safety_limits
from .shutdown_guard import _call_later
from .source_switch_back import switch_back_delay_s
from .time_utils import seconds_since

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

_ACTIONS = {"heating": lg.FAMILY_HEAT, "preheating": lg.FAMILY_HEAT, "cooling": lg.FAMILY_COOL}
_LEARNED_EVERY_S = 3600.0
_SLOW_HEATING = frozenset({"radiators", "underfloor"})


def link_of(config: Mapping[str, Any]) -> lg.Link | None:
    """A room zone's link with its choices; None for any other zone."""
    main = linked_zones.main_zone_id(config)
    if main is None:
        return None
    return lg.Link(
        main,
        heating=lg.normalize_order(config.get(CONF_LINKED_HEATING_ORDER)),
        cooling=lg.normalize_order(config.get(CONF_LINKED_COOLING_ORDER)),
    )


def nobody_home(coordinator: ClimateAdvisorCoordinator) -> bool:
    """Whether the zone is on Away or Vacation."""
    return coordinator._occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)


def _undisturbed(coordinator: ClimateAdvisorCoordinator, now: datetime) -> bool:
    """Whether a zone may take turns at all now: not asleep, no high-cost period or pre-heat, no early start,
    no comfort period, no house being kept ready for an arrival."""
    if not nobody_home(coordinator) and _in_sleep_window(now, coordinator.config):
        return False
    if coordinator.tou.bank_owns_setpoint() or coordinator.tou.peak_at().adjusts:
        return False
    if active_period(coordinator.config, now) is not None:
        return False
    if coordinator.arrival is not None and coordinator.arrival.preparing:
        return False
    return coordinator.early is None or coordinator.early.running is None


def holds_for(share: lg.Share) -> tuple[SafetyHold | None, SafetyHold | None]:
    """``(now, the hours ahead)`` for a zone's band. Only the house-wide choice is sure to last."""
    if not share.any:
        return None, None
    now = SafetyHold(
        heat=lg.FAMILY_HEAT in share.blocked,
        cool=lg.FAMILY_COOL in share.blocked,
        reasons=(HOLD_LINKED,),
        back_heat_f=share.back_heat_f,
        back_cool_f=share.back_cool_f,
    )
    return now, SafetyHold(heat=True, reasons=(HOLD_LINKED,)) if share.house else None


def thermostats_answer(coordinator: ClimateAdvisorCoordinator) -> bool:
    """Whether at least one thermostat of the zone responds."""
    router = coordinator.sources.router
    entities = router.sources if router is not None else (coordinator.config.get("climate_entity"),)
    states = [coordinator.hass.states.get(e) for e in entities if e]
    return any(s is not None and not is_unavailable_state(s.state) for s in states)


class LinkedGroupRunner:
    """The decision for one main zone and its rooms. In memory only: a restart decides afresh."""

    def __init__(self, main: ClimateAdvisorCoordinator) -> None:
        """Nothing is decided yet."""
        self._main = main
        self.group = lg.LinkedGroup()
        self.takeover = lg.HouseTakeover()
        self.standing_in: frozenset[str] = frozenset()
        self.shares: dict[str, lg.Share] = {}
        self._rooms: list[str] = []
        self._equipment: dict[str, frozenset[str]] = {}
        self._told: str | None = None
        self._to_learn: dict[str, tuple[datetime, tuple[frozenset[str], frozenset[str]]]] = {}
        self._cancel_timer: Callable[[], None] | None = None

    # ---- what the zones ask ----

    @property
    def house(self) -> str:
        """The house-wide heating choice."""
        return lg.normalize_house(self._main.config.get(CONF_LINKED_HOUSE_HEATING))

    def room_ids(self) -> list[str]:
        """The rooms linked to this main zone, without disabled ones."""
        hass, main_id = self._main.hass, self._main._entry_id
        if main_id is None or linked_zones.main_zone_id(self._main.config) is not None:
            return []
        entries = {e: hass.config_entries.async_get_entry(e) for e in linked_zones_live.room_ids(hass, main_id)}
        return [e for e, entry in entries.items() if entry is not None and entry.disabled_by is None]

    def families(self, coordinator: ClimateAdvisorCoordinator) -> frozenset[str]:
        """The jobs a zone's equipment can do; what it could do when it last answered while it is out."""
        zone = str(coordinator._entry_id)
        if thermostats_answer(coordinator) or zone not in self._equipment:
            heat, cool, _caps = coordinator.automation_engine._equipment_families()
            found = {f for f, has in ((lg.FAMILY_HEAT, heat), (lg.FAMILY_COOL, cool)) if has}
            if not thermostats_answer(coordinator):
                return frozenset(found)
            self._equipment[zone] = frozenset(found)
        return self._equipment[zone]

    def name(self, zone_id: str) -> str:
        """The zone's name as shown to the user."""
        return zone_registry.resolve_zone_display_name(self._main.hass, zone_id) or zone_id

    def note(self, coordinator: ClimateAdvisorCoordinator) -> tuple[str, dict[str, Any]] | None:
        """What a zone does for the others now, as ``(message key, parameters)``; None when nothing."""
        if not self.shares:
            return None

        name = self.name
        zone = str(coordinator._entry_id)
        if zone in self.standing_in and self.takeover.missing:
            key = (
                "status.hold.linked_standing_in_main"
                if zone == self._main._entry_id
                else "status.hold.linked_standing_in_room"
            )
            return key, {"zone": name(self.takeover.missing)}
        share = self.shares.get(zone, lg.NO_SHARE)
        if share.why == lg.WHY_HOUSE:
            unit = coordinator._zone_unit()
            temp = i18n.Temp(safety_limits(coordinator.config).low_f, unit)
            if zone == self._main._entry_id:
                return "status.hold.linked_rooms_heat", {"temp": temp}
            return "status.hold.linked_main_heats", {"zone": name(str(self._main._entry_id)), "temp": temp}
        if share.other is None or not share.any:
            return None
        if share.why == lg.WHY_OPPOSITE:
            family = self.group.direction or lg.FAMILY_HEAT
            return "status.hold.linked_opposite", {"zone": name(share.other), "family": family}
        family = lg.FAMILY_HEAT if share.back_heat_f > 0 else lg.FAMILY_COOL
        if share.why == lg.WHY_TURN:
            return "status.hold.linked_turn", {"zone": name(share.other), "family": family}
        return "status.hold.linked_first", {"zone": name(share.other), "family": family}

    # ---- testing each device on its own ----

    def to_learn(
        self, zone: str, coordinator: ClimateAdvisorCoordinator, now: datetime
    ) -> tuple[frozenset[str], frozenset[str]]:
        """``(the room's device, the main zone's)``: the jobs both can do that each has not been seen doing alone for
        long enough, by the room's records. Read once an hour."""
        known = self._to_learn.get(zone)
        if known is None or seconds_since(known[0], now=now) >= _LEARNED_EVERY_S:
            known = now, linked_zones.still_to_learn(coordinator.chart.history.raw_entries(), now)
            self._to_learn[zone] = known
        both = self.families(coordinator) & self.families(self._main)
        return known[1][0] & both, known[1][1] & both

    def turns(
        self, zones: Mapping[str, ClimateAdvisorCoordinator | None], now: datetime
    ) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
        """``(who takes part, whose device needs time alone)`` per job: rooms still learning, while nobody is home or
        where the room allows it."""
        main_id, main = str(self._main._entry_id), self._main
        if not _undisturbed(main, now):
            return {}, {}
        rooms = {
            zone: self.to_learn(zone, room, now)
            for zone, room in zones.items()
            if zone != main_id
            and room is not None
            and (room.config.get(CONF_LINKED_TURNS_WHEN_HOME) is True or (nobody_home(main) and nobody_home(room)))
            and _undisturbed(room, now)
        }
        wants = {
            f: frozenset({z for z, (own, _near) in rooms.items() if f in own})
            | ({main_id} if any(f in near for _own, near in rooms.values()) else frozenset())
            for f in lg.FAMILIES
        }
        return lg.turn_members(main_id, {z: own | near for z, (own, near) in rooms.items()}), wants

    def learning_hint(self, coordinator: ClimateAdvisorCoordinator) -> bool:
        """Whether to say that tests while home are possible: on a heating day, heating not yet learned, and only in a
        home where simulations saw a gain (no radiators or underfloor heating, every zone heats for itself)."""
        c = coordinator.current_classification
        if c is None or c.hvac_mode != lg.FAMILY_HEAT or coordinator.config.get(CONF_LINKED_TURNS_WHEN_HOME) is True:
            return False
        if self.house != lg.HOUSE_EACH or any(
            z.config.get(CONF_HEATING_SYSTEM) in _SLOW_HEATING for z in (coordinator, self._main)
        ):
            return False
        own, near = self.to_learn(str(coordinator._entry_id), coordinator, dt_util.now())
        return lg.FAMILY_HEAT in own | near

    # ---- the decision ----

    def view(self, zone: str, coordinator: ClimateAdvisorCoordinator | None) -> lg.ZoneView:
        """One zone now. A zone that is set up but not running counts as not responding."""
        if coordinator is None:
            known = self._equipment.get(zone, frozenset(lg.FAMILIES))
            return lg.ZoneView(zone, None, None, None, equipment=known, available=False)
        engine = coordinator.automation_engine
        answers = thermostats_answer(coordinator)
        floor = ceiling = None
        c = coordinator.current_classification
        if c is not None:
            band = decide_sync(coordinator, engine._resolved_comfort_band, c, own=True)
            floor, ceiling = band.floor, band.ceiling
        runs = coordinator.automation_enabled and not engine._manual_override_active and not engine.is_paused_by_door
        can: frozenset[str] = frozenset()
        if answers and runs and c is not None:
            capability = decide_sync(coordinator, engine._zone_capability)
            can = frozenset(
                f
                for f, side in ((lg.FAMILY_HEAT, capability.heat), (lg.FAMILY_COOL, capability.cool))
                if side.available
            )
        limits = safety_limits(coordinator.config)
        return lg.ZoneView(
            zone,
            coordinator.readings.indoor_reading().primary_value,
            floor,
            ceiling,
            can,
            slow=coordinator.config.get(CONF_HEATING_SYSTEM) in _SLOW_HEATING,
            running=_ACTIONS.get(str(coordinator.chart.hvac_action())),
            safe_low_f=limits.low_f,
            safe_high_f=limits.high_f,
            equipment=self.families(coordinator) - engine.full_off_families(),
            available=answers,
        )

    def check(self, why: str) -> None:
        """Decide anew and tell every zone what changed. Never raises: a zone keeps its last share."""
        try:
            self._check(why)
        except Exception:  # noqa: BLE001 - the linked zones must never break a zone's own cycle
            _LOGGER.warning("Linked zones: decision failed (%s)", why, exc_info=True)

    def _check(self, why: str) -> None:
        rooms = self.room_ids()
        zones: dict[str, ClimateAdvisorCoordinator | None] = {
            str(self._main._entry_id): self._main,
            **{r: zone_registry.get_coordinator(self._main.hass, r) for r in rooms},
        }
        if rooms != self._rooms:
            self._rooms = rooms
            self._main.linked_rooms_changed()
        if not rooms:
            self.release()
            return
        now = dt_util.now()
        links = {
            r: link
            for r in rooms
            if (entry := self._main.hass.config_entries.async_get_entry(r)) is not None
            and (link := link_of(entry.data)) is not None
        }
        views = [self.view(z, c) for z, c in zones.items()]
        self.standing_in = self.takeover.decide(
            views,
            links,
            house=self.house,
            policy=self._main.sources.backup_policy(),
            delay_s=self._main.sources.backup_delay_s(),
            margin_f=self._main.sources.backup_margin_f(),
            back_s=switch_back_delay_s(self._main.config),
            now=now,
        )
        turns, wants = self.turns(zones, now)
        shares = self.group.decide(
            views,
            links,
            now=now,
            home=not all(c is None or nobody_home(c) for c in zones.values()),
            turns=turns,
            turn_wants=wants,
            house=self.house,
            standing_in=self.standing_in,
        )
        for zone, coordinator in zones.items():
            if coordinator is not None:
                self._tell(zone, coordinator, shares.get(zone, lg.NO_SHARE), why)
        self.shares = shares
        self._announce(zones)
        self._arm(self.takeover.next_change_s())

    def _tell(self, zone: str, coordinator: ClimateAdvisorCoordinator, share: lg.Share, why: str) -> None:
        if not coordinator.automation_engine.set_linked_hold(*holds_for(share)):
            return
        _LOGGER.info(
            "Linked zones (%s): zone=%s blocked=%s heat -%.1f cool +%.1f why=%s for=%s standing in=%s",
            why,
            coordinator._zone_log_id(),
            sorted(share.blocked),
            share.back_heat_f,
            share.back_cool_f,
            share.why,
            share.other,
            zone in self.standing_in,
        )
        coordinator.linked_hold_changed()

    def _announce(self, zones: Mapping[str, ClimateAdvisorCoordinator | None]) -> None:
        """Tell the user once when another system starts standing in, and once when it is over."""
        missing = self.takeover.missing if self.standing_in else None
        if missing == self._told:
            return
        before, self._told = self._told, missing
        hass = self._main.hass
        if missing is None:
            still_linked = before in zones and self.house != lg.HOUSE_EACH
            if not still_linked:
                return
            title, key, zone = "notify.title.heat_source_back", "notify.linked_heating_back", before
        else:
            title, zone = "notify.title.entity_unavailable", missing
            rooms_out = missing != self._main._entry_id
            key = "notify.linked_main_stands_in" if rooms_out else "notify.linked_rooms_stand_in"
        main = zone_registry.resolve_zone_display_name(hass, str(self._main._entry_id))
        name = zone_registry.resolve_zone_display_name(hass, str(zone))
        self._main._notify_in_background(i18n.Msg(title), i18n.Msg(key, zone=name, main=main), "entity_health")

    def _arm(self, seconds: float | None) -> None:
        self.stop()
        if seconds is None:
            return

        @callback
        def _due(_now: datetime) -> None:
            self._cancel_timer = None
            self.check("wait over")

        self._cancel_timer = _call_later(self._main, seconds + 1.0, self._main._zone_scoped_sync(_due))

    def stop(self) -> None:
        """Cancel a running wait."""
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None

    def release(self) -> None:
        """No rooms any more, or the main zone unloads: every zone is on its own again."""
        self.stop()
        for zone in {str(self._main._entry_id), *self.shares}:
            coordinator = self._main if zone == self._main._entry_id else None
            coordinator = coordinator or zone_registry.get_coordinator(self._main.hass, zone)
            if coordinator is not None and coordinator.automation_engine.set_linked_hold(None):
                coordinator.linked_hold_changed()
        self.shares, self.standing_in = {}, frozenset()


def runner_for(coordinator: ClimateAdvisorCoordinator) -> LinkedGroupRunner | None:
    """The decision this zone is part of: its own as a main zone, its main zone's as a room."""
    if linked_zones.main_zone_id(coordinator.config) is None:
        return coordinator.linked_group
    main = coordinator._linked_main()
    return main.linked_group if main is not None else None
