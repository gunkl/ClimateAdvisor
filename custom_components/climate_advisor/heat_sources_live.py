"""The zone's two thermostats in the running zone (Issues #1546, #1983, #1985): which one has the job, and the backup.

Occupant view: a zone can have a second thermostat (a split and a boiler, say). The heat source selector says who heats
and cools: Main, Second or Both. When the one in use stops responding, the other takes over after the zone's wait
("Backup takeover": right away, only if it gets too cold or hot, or never), the user is told once, and the first one
gets its job back when it answers again. A thermostat changed by hand is left alone for the manual-change time.

``source_router`` holds the routing rules and the holds, the engine owns the router and sends the commands,
``source_switch_back`` waits before the job goes back, ``source_learning_live`` learns each source, and
``away_off_live`` knows the thermostats that are off while nobody is home. This module listens to the thermostats,
runs the waits and tells the user. One thermostat: nothing here does anything.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import i18n
from .const import (
    CONF_BACKUP_TAKEOVER,
    CONF_BACKUP_TAKEOVER_DELAY,
    CONF_BACKUP_TAKEOVER_MARGIN_F,
    CONF_HEAT_SOURCE,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_SECOND_CLIMATE_ENTITY,
    DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS,
    DEFAULT_BACKUP_TAKEOVER_MARGIN_F,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DOMAIN,
    MAX_BACKUP_TAKEOVER_DELAY_SECONDS,
    MIN_BACKUP_TAKEOVER_DELAY_SECONDS,
    is_availability_recovery,
    is_unavailable_state,
)
from .hvac_action import is_hvac_compressor_active
from .safety_hold import HOLD_AWAY_OFF, HOLD_FULL_OFF
from .setpoint_combinations import safety_limits
from .source_router import (
    BACKUP_TAKEOVER_IMMEDIATE,
    HEAT_SOURCE_BOTH,
    HOLD_TAKEOVER,
    MODE_OFF,
    LimitInputs,
    ReleaseLimit,
    SourceHold,
    SourceRouter,
    SourceView,
    normalize_backup_takeover,
    normalize_heat_source,
    order_for,
    release_limit,
    second_source_of,
    source_running,
)
from .source_switch_back import SwitchBack
from .status_text import CodedText
from .temperature import first_thermostat_room_f
from .time_utils import seconds_since
from .zone_part import ZonePart

if TYPE_CHECKING:
    from homeassistant.core import Event

    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class HeatSourcesLive(ZonePart):
    """One zone's two thermostats: the selection, the takeover waits, the hand-made changes and the notices."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        # One pending takeover wait per source that stopped responding (and when it started), and the outage notices
        # already sent per source (cleared when it is back).
        self._failover_unsubs: dict[str, Callable[[], None]] = {}
        self._failover_since: dict[str, datetime] = {}
        self.outage_notices: dict[str, set[str]] = {}
        self._grace_timers: dict[str, Callable[[], None]] = {}
        self._unsub_states: Callable[[], None] | None = None
        #: The wait before a returned thermostat gets its job back (Issue #1983).
        self.switch_back = SwitchBack(self)

    async def async_start(self) -> None:
        """Listen to both thermostats of a two-source zone. The coordinator listens itself when there is only one.

        The source in use (the engine's lead) gets today's handling, the other one the second-source handling
        (manual-change grace, availability take-over)."""
        second = self.second_entity
        if second is None:
            return
        self._unsub_states = async_track_state_change_event(
            self.host.hass,
            [self.host.config["climate_entity"], second],
            self.host.scoped(self._async_state_changed),
        )
        self._adopt_grace()
        # Issue #1983: a source that is out at start holds the other one for the whole wait (the strict wait),
        # before the startup re-route or any command can hand the job over.
        self._arm_outages_at_start()

    def stop(self) -> None:
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
        self._cancel_failover()
        self.switch_back.cancel()
        self._cancel_grace_timers()

    @property
    def second_entity(self) -> str | None:
        """The zone's second thermostat, or None (a one-thermostat zone, every pre-#1546 entry)."""
        config = getattr(self.host, "config", None) or {}
        return second_source_of(config, str(config.get("climate_entity") or ""), CONF_SECOND_CLIMATE_ENTITY)

    @property
    def router(self) -> SourceRouter | None:
        """The engine's source router (None: one thermostat, or no engine yet)."""
        router = getattr(getattr(self.host, "engine", None), "source_router", None)
        return router if isinstance(router, SourceRouter) else None

    def heat_source_setting(self) -> str:
        """The heat source selector (Main / Second / Both): what ``select.<zone>_heat_source`` shows."""
        return normalize_heat_source((getattr(self.host, "config", None) or {}).get(CONF_HEAT_SOURCE))

    async def async_set_heat_source(self, option: str) -> None:
        """Set the heat source for good (the select entity's setter): written to the zone's config entry exactly as
        Settings writes it, then applied to the running zone. Never reloads."""
        new = normalize_heat_source(option)
        entry = self.host.hass.config_entries.async_get_entry(self.host.entry_id) if self.host.entry_id else None
        if entry is not None and entry.data.get(CONF_HEAT_SOURCE) != new:
            self.host.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HEAT_SOURCE: new})
        self.apply_heat_source(new)

    def apply_heat_source(self, raw: Any) -> bool:
        """Make a changed heat source selection take effect at once (no reload); False when nothing changed.

        The source being left is turned off once and the selected one takes over the current job
        (``AutomationEngine.reroute_heat_sources``). Never raises.
        """
        new = normalize_heat_source(raw)
        before = self.heat_source_setting()
        if new == before:
            return False
        self.host.config[CONF_HEAT_SOURCE] = new
        _LOGGER.info("Heat source changed %s -> %s (zone=%s)", before, new, self.host.log_id)
        if self.router is not None:
            self.switch_back.selection_changed(new)
            self.host.spawn(self.async_reroute(f"heat source {before} -> {new}"))
            self._replan(before, new)  # Issue #1546 (part 2): planning follows the new source
        self.host.update_entities()
        return True

    async def async_reroute(self, why: str) -> bool:
        """Re-route the current job to the sources the selection and availability now pick; a refresh follows a
        change so the planner re-applies its setpoint to the new source. Never raises."""
        try:
            changed = bool(await self.host.decide(self.host.engine.reroute_heat_sources, why=why))
        except Exception:  # noqa: BLE001 - a re-route must never break a listener
            _LOGGER.warning("Heat sources: re-route failed (%s)", why, exc_info=True)
            return False
        if changed:
            self.host.spawn(self.host.request_refresh())
        return changed

    def is_running(self, router: SourceRouter, entity: str) -> bool:
        """Whether ``entity`` heats or cools now (its hvac_action, else the mode it was last left in)."""
        state = self.host.hass.states.get(entity)
        if state is None or is_unavailable_state(state.state) or state.state == "off":
            return False
        last = router.credited_mode(entity, state.state)
        return source_running(state.attributes.get("hvac_action"), auto_credit=last not in (None, "off"))

    def _entity_states(self) -> list[tuple[str, Any]]:
        """``(entity, state)`` of the zone's thermostats that have a state, the source in use first."""
        lead = self.host.controlled_thermostat()
        router = self.router
        entities = [lead] if router is None else [lead, *(e for e in router.sources if e != lead)]
        return [(e, st) for e, st in ((e, self.host.hass.states.get(e)) for e in entities) if st is not None]

    def states(self) -> list[Any]:
        """The live states of the zone's thermostats, the source in use first (one thermostat: just it)."""
        return [st for _e, st in self._entity_states()]

    def running(self) -> tuple[str | None, Any]:
        """``(entity, state)`` of the source that heats or cools now (the lead first), else the lead's.

        The cycle's equipment reads (activity stamps, the late-start session, the invariant watchdog) use it, so a
        source that is not the lead is never invisible."""
        pairs = self._entity_states()
        for entity, st in pairs:
            if is_hvac_compressor_active(str(st.attributes.get("hvac_action", "") or "")):
                return entity, st
        return pairs[0] if pairs else (None, None)

    def running_state(self) -> Any:
        """The state half of ``running``."""
        return self.running()[1]

    def chart_entity(self) -> str:
        """The thermostat a chart row's ``hvac`` and ``setpoint`` describe (Issue #1546, part 2): the one source that
        runs (credited as the learning mask credits it), else the source in use. So a row where the main source runs
        on its own (also switched on by hand while Second is selected) records ITS run, which teaches the main source,
        and a row where only the second source runs records the second's. One thermostat: that thermostat."""
        lead = self.host.controlled_thermostat()
        router = self.router
        if router is None:
            return lead
        running = [e for e in router.sources if self.is_running(router, e)]
        return running[0] if len(running) == 1 else lead

    def _adopt_grace(self) -> None:
        """Keep the manual-change grace deadlines across a reload of the zone, and arm the end of any still running."""
        router = self.router
        if router is None or not self.host.entry_id:
            return
        stores = self.host.hass.data.setdefault(f"{DOMAIN}_source_grace", {})
        router.adopt_grace_store(stores.setdefault(self.host.entry_id, {}))
        now = dt_util.now()
        for entity, until in list(router._grace_until.items()):
            if router.in_grace(entity, now):
                self._arm_grace_end(entity, seconds_since(now, now=until))

    def _arm_grace_end(self, entity: str, seconds: float) -> None:
        """When the grace on ``entity`` ends, Climate Advisor takes the source back (``revisit_heat_sources``)."""
        old = self._grace_timers.pop(entity, None)
        if old is not None:
            old()

        async def _grace_over(_now: Any) -> None:
            self._grace_timers.pop(entity, None)
            try:
                await self.host.decide(self.host.engine.revisit_heat_sources, why=f"grace on {entity} ended")
            except Exception:  # noqa: BLE001 - a timer must never raise
                _LOGGER.warning("Heat sources: revisit after the grace failed", exc_info=True)

        self._grace_timers[entity] = self.host.call_later(max(1.0, seconds + 1.0), self.host.scoped(_grace_over))

    def _cancel_grace_timers(self) -> None:
        """Cancel the grace-end timers."""
        for unsub in list(self._grace_timers.values()):
            unsub()
        self._grace_timers.clear()

    def _replan(self, before: str, new: str) -> None:
        """A selector change re-plans like a wake-up / bedtime change (Issue #890): the early turn-down is re-evaluated
        on the new source's after-heat, a planned overnight pre-cool is re-planned, and the cycle that follows re-plans
        pre-heat and the time-of-use bank. Logs one INFO line. Never raises."""
        decided: list[str] = []
        try:
            engine = getattr(self.host, "engine", None)
            if engine is not None:
                outcome = engine.radiator.reconcile_stop_early(dt_util.now(), source_changed=True)
                if outcome == "restarted":
                    decided.append("the early turn-down had started and ends: the new source cannot carry the room")
                elif outcome == "kept":
                    decided.append("the early turn-down had started and stays: the new source carries the room")
            decided.extend(self.host.replan_pre_cool())
            self.host.source_learning.note_planning()
        except Exception:  # noqa: BLE001 - a plan read must never fail a selector change
            _LOGGER.debug("Re-planning after a heat source change failed", exc_info=True)
        _LOGGER.info(
            "Heat source %s -> %s: planning follows the new source%s",
            before,
            new,
            f"; {'; '.join(decided)}" if decided else "",
        )
        self.host.spawn(self.host.request_refresh())

    async def _async_state_changed(self, event: Event) -> None:
        """A state change of either thermostat of a two-source zone (Issue #1546): the source in use gets today's
        handling (``ZoneHost.thermostat_changed``), the other one ``_async_other_changed``; then availability.

        Issue #1983: a source that stopped responding (or is back) changes the takeover holds FIRST, before any handler
        of this change can send a command, so a command sent during the wait never lands on the backup."""
        ended = self._note_availability(event)
        entity = event.data.get("entity_id")
        if entity == self.host.engine.climate_entity:
            await self.host.thermostat_changed(event)
        else:
            await self._async_other_changed(event)
        old_state, new_state = event.data.get("old_state"), event.data.get("new_state")
        router = self.router
        if (
            router is not None
            and old_state is not None
            and new_state is not None
            and old_state.state != new_state.state
        ):
            router.note_shown_mode(str(entity))  # Issue #1862: only the first mode change after a write is its echo
        await self._async_availability_changed(event, ended=ended)
        # Issue #1546 (part 2): a run starting or ending on a source
        self.host.source_learning.observe(dt_util.now(), tick=False)
        await self.async_hold_check("source state")  # Issue #1983: the other thermostat's reading counts

    async def _async_other_changed(self, event: Event) -> None:
        """``_async_other_change``, then the whole-house fan's safety check, whatever the change was."""
        try:
            await self._async_other_change(event)
        finally:
            self.host.whf_safety.check_after_thermostat(event)

    async def _async_other_change(self, event: Event) -> None:
        """The thermostat NOT in use changed: equipment facts, a session that ran on it ending, and a manual change.

        A mode or setpoint change the user makes by hand on it gets the zone's manual-change grace: Climate Advisor
        leaves that source alone (never turns it off) until the grace ends. Its own writes coming back are ignored.
        """
        self.host.linked_thermostat_changed(event)  # Issue #1986
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        router = self.router
        if not new_state or not old_state or router is None:
            return
        entity = str(event.data.get("entity_id"))
        await self.host.other_thermostat_ran(entity, old_state, new_state)
        mode_changed = old_state.state != new_state.state
        setpoint_changed = any(
            old_state.attributes.get(a) != new_state.attributes.get(a)
            for a in ("temperature", "target_temp_low", "target_temp_high")
        )
        if not (mode_changed or setpoint_changed):
            return
        if is_unavailable_state(new_state.state) or is_availability_recovery(old_state):
            return
        if self.host.starting_up(f"heat source manual-change detection on {entity}"):
            return
        now = dt_util.now()
        ctx = getattr(event, "context", None)
        try:
            own = (
                self.host.engine.command_context_matches(
                    "climate", getattr(ctx, "id", None), getattr(ctx, "parent_id", None)
                )
                is True
            )
        except TypeError:
            own = False
        # Issue #1862: a throttled cloud thermostat shows a write after the 120 s window. The engine's echo memory
        # (in-window, then the late echo of its latest write to this source) is asked for every setpoint change, so a
        # change to another value also ends the wait for that write's late echo.
        own_setpoint = False
        if setpoint_changed:
            own_setpoint = (
                self.host.engine.recognise_own_setpoint_echo(
                    {
                        a: new_state.attributes.get(a)
                        for a in ("temperature", "target_temp_low", "target_temp_high")
                        if old_state.attributes.get(a) != new_state.attributes.get(a)
                    },
                    step=new_state.attributes.get("target_temp_step"),
                    event_context_id=getattr(ctx, "id", None),
                    event_context_parent_id=getattr(ctx, "parent_id", None),
                    event_context_user_id=getattr(ctx, "user_id", None),
                    entity_id=entity,
                )
                is True
            )
        if mode_changed:
            # a mode change is Climate Advisor's own only when it is the mode it sent (a recent write of another kind
            # does not make the user's mode change its own); the first mode change after that write, however late, is
            # its echo too (Issue #1862)
            own = (
                own
                or router.is_own_echo(entity, new_state.state, now)
                or router.is_late_own_echo(entity, new_state.state)
            )
        else:
            own = own or router.wrote_recently(entity, now) or own_setpoint
        if own:
            return
        grace_s = float(self.host.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS))
        if mode_changed:
            self.host.engine.note_source_hand_mode(str(new_state.state))  # rule 2: their newer action
        router.start_grace(entity, now, grace_s, mode=str(new_state.state))
        self._arm_grace_end(entity, grace_s)
        _LOGGER.info(
            "Manual change on heat source %s (%s -> %s): left alone for %ds, then taken back (zone=%s)",
            entity,
            old_state.state,
            new_state.state,
            int(grace_s),
            self.host.log_id,
        )

    # ---- Issue #1983: the backup takeover (the strict wait) -------------------------------------------------------

    def backup_delay_s(self) -> float:
        """The zone's backup takeover delay in seconds (``backup_takeover_delay_seconds``, 1-60 min, default 2 min)."""
        raw = (getattr(self.host, "config", None) or {}).get(
            CONF_BACKUP_TAKEOVER_DELAY, DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS
        )
        try:
            value = float(raw)
        except TypeError, ValueError:
            return float(DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS)
        if not math.isfinite(value) or value <= 0:
            return float(DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS)
        return min(max(value, float(MIN_BACKUP_TAKEOVER_DELAY_SECONDS)), float(MAX_BACKUP_TAKEOVER_DELAY_SECONDS))

    @staticmethod
    def other_source(router: SourceRouter, entity: str) -> str:
        """The zone's other thermostat."""
        return router.second if entity == router.main else router.main

    def _takeover_hold_for(self, missing: str) -> SourceHold | None:
        """The takeover hold waiting for ``missing`` to come back, or None."""
        router = self.router
        if router is None:
            return None
        hold = router.hold(self.other_source(router, missing), HOLD_TAKEOVER)
        return hold if hold is not None and hold.stands_in_for == missing else None

    def _hold_backup_for(self, missing: str, now: datetime, *, at_start: bool = False) -> bool:
        """Hold the other thermostat while ``missing`` is out (Issue #1983), when it would stand in for it: the
        selection is not Both, ``missing`` comes first in it and leads (or the job is not decided yet), and the other
        one is not in use already (``at_start``: whoever the router made the lead from the live states). True when
        held (new or kept)."""
        router = self.router
        if router is None:
            return False
        selection = self.host.engine.heat_source_selection()
        other = self.other_source(router, missing)
        if selection == HEAT_SOURCE_BOTH or order_for(selection, router.main, router.second)[0] != missing:
            return False
        if other in router.active:
            return False
        if not at_start and router.lead is not None and router.lead != missing and missing not in router.active:
            return False
        router.set_hold(SourceHold(other, HOLD_TAKEOVER, stands_in_for=missing, since=now))
        return True

    def _note_availability(self, event: Event) -> list[SourceHold]:
        """Set or clear the takeover holds for a source that stopped responding or is back (Issue #1983). Synchronous,
        so it runs before any handler of the same change can command. Returns the holds a return ended."""
        router = self.router
        if router is None:
            return []
        entity = str(event.data.get("entity_id"))
        if entity not in router.sources:
            return []
        old_state, new_state = event.data.get("old_state"), event.data.get("new_state")
        was_ok = old_state is not None and not is_unavailable_state(old_state.state)
        is_ok = new_state is not None and not is_unavailable_state(new_state.state)
        if is_ok and not was_ok:
            ended = router.clear_holds_for(entity)
            self._cancel_failover(entity)
            self.switch_back.source_back(entity)
            if ended:
                _LOGGER.info(
                    "Backup takeover: %s is responding again within the wait; %s stays off (zone=%s)",
                    entity,
                    ", ".join(h.entity for h in ended),
                    self.host.log_id,
                )
            return ended
        if was_ok and not is_ok:
            self.switch_back.source_lost(entity)
            router.note_views({entity: SourceView.from_state(entity, old_state)})  # the modes it last reported
            now = dt_util.now()
            if self._hold_backup_for(entity, now) and entity not in self._failover_unsubs:
                # the wait starts here, in the same synchronous step as the hold, so no check that runs before the
                # availability handler (a reactive check of this same change) can read the hold as "wait over"
                self._arm_failover(entity, self.backup_delay_s(), since=now)
        return []

    async def _async_availability_changed(self, event: Event, *, ended: list[SourceHold] | None = None) -> None:
        """A source went unavailable or came back (Issue #1546). The source in use going unavailable is confirmed
        after the zone's backup takeover delay (a short cloud blip is not a failure), then the other source takes over
        and the user is told; a source coming back is routed to again once
        it has responded for the zone's wait before switching back (``source_switch_back``; at once when the other one
        never took over).

        Issue #1983: while the wait runs the other source is held (``_note_availability``), so nothing starts
        it early, whatever command is sent meanwhile; a source that reports for the first time (no earlier state) is
        routed to only when it ended a hold."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        entity = str(event.data.get("entity_id"))
        was_ok = old_state is not None and not is_unavailable_state(old_state.state)
        is_ok = new_state is not None and not is_unavailable_state(new_state.state)
        if was_ok == is_ok:
            return
        if is_ok:
            if self.switch_back.waiting_for(entity):
                # the backup keeps the job; the returned one is turned off once if it came back running
                await self.async_reroute(f"{entity} is responding again, waiting to switch back")
                self.host.update_entities()
                return
            at_once = self.switch_back.take_at_once(entity)
            sent = self.outage_notices.pop(entity, None)
            # a first report at start: the startup re-route decides
            if old_state is not None or at_once or (ended and not self.host.settling):
                await self.async_reroute(f"{entity} is available again")
            if sent or at_once:
                self.announce_back(entity)
            return
        if self.switch_back.waiting:  # still set after source_lost: the backup is the one that dropped
            await self.switch_back.async_finish("the backup stopped responding")
            return
        if old_state is None:
            return
        delay = self.backup_delay_s()
        if self._takeover_hold_for(entity) is not None:
            _LOGGER.info(
                "Backup takeover: %s stopped responding; the other thermostat stays off for %ds (zone=%s)",
                entity,
                int(delay),
                self.host.log_id,
            )
            if entity not in self._failover_unsubs:
                self._arm_failover(entity, delay)
            return
        if entity != self.host.engine.climate_entity:
            await self.async_reroute(f"{entity} is unavailable")
            return
        self._arm_failover(entity, delay)

    def _arm_failover(self, entity: str, seconds: float, *, since: datetime | None = None) -> None:
        """(Re)start the takeover wait for ``entity``: the check runs in ``seconds``. ``since``: when the wait began
        (default now; a delay change re-arms for the time left)."""
        self._cancel_failover(entity)
        self._failover_since[entity] = since or dt_util.now()
        self._failover_unsubs[entity] = self.host.call_later(
            max(0.0, seconds), self.host.scoped(self._failover_check(entity))
        )

    def _arm_outages_at_start(self) -> None:
        """At start (setup, restart, reload; Issue #1983): each source that is unavailable or has no state yet holds the
        other one for the whole wait, from now, unless the other one already shows a heating/cooling mode (it is
        already doing the job: it took over before the restart, or Both)."""
        router = self.router
        if router is None:
            return
        now = dt_util.now()
        for missing in router.sources:
            state = self.host.hass.states.get(missing)
            if state is not None and not is_unavailable_state(state.state):
                continue
            other_state = self.host.hass.states.get(self.other_source(router, missing))
            if (
                other_state is not None
                and not is_unavailable_state(other_state.state)
                and other_state.state != MODE_OFF
            ):
                continue
            if not self._hold_backup_for(missing, now, at_start=True):
                continue
            if router.lead is not None:
                # the router already planned from the live states (a read during setup): re-plan with the hold, so
                # the missing source leads again; the other one is off or unavailable, so nothing is sent
                engine = self.host.engine
                router.refresh(engine.heat_source_selection(), engine._source_views(router))
            delay = self.backup_delay_s()
            _LOGGER.info(
                "Backup takeover: %s is not responding at start; the other thermostat stays off for %ds (zone=%s)",
                missing,
                int(delay),
                self.host.log_id,
            )
            self._arm_failover(missing, delay, since=now)

    def _failover_check(self, entity: str) -> Callable[[Any], Any]:
        """The wait's callback: still unavailable, so the other source takes over (re-route) and the user is told once
        per outage."""

        async def _check(_now: Any) -> None:
            self._failover_unsubs.pop(entity, None)
            self._failover_since.pop(entity, None)
            state = self.host.hass.states.get(entity)
            if state is not None and not is_unavailable_state(state.state):
                return
            if self._takeover_hold_for(entity) is not None:
                if self.backup_policy() == BACKUP_TAKEOVER_IMMEDIATE:
                    await self._async_authorize_takeover(entity, cause="wait_over")
                else:
                    await self._async_keep_backup_held(entity)
                return
            changed = await self.async_reroute(f"{entity} is unavailable")
            router = self.router
            other = self.other_source(router, entity) if router is not None else ""
            if router is not None and (changed or self.host.away_off.held(other) or self.host.away_off.full_off(other)):
                # Issue #1985: the other thermostat set to Off while nobody is home stays off: say so instead
                self._notify_takeover_once(entity, other)

        return _check

    async def _async_authorize_takeover(
        self, missing: str, *, cause: str, room_f: float | None = None, limit_f: float | None = None
    ) -> None:
        """The wait is over and ``missing`` is still out: release the hold and re-route, so the other thermostat takes
        the job at the carried target; tell the user once (whether or not the re-route changed anything).

        Issue #1983 (policies): ``cause`` is ``wait_over`` (Right away), ``setting`` (the choice was changed to Right
        away after the wait), or ``room_low`` / ``room_high`` / ``safety_low`` / ``safety_high`` with the room
        temperature and the limit it passed (Only if too cold or hot, Never). The release is latched: the other
        thermostat keeps the job until ``missing`` is back."""
        router = self.router
        if router is None:
            return
        other = self.other_source(router, missing)
        if self._notify_full_off_outage_once(missing, other) and not self.host.away_off.restarts(other):
            return  # Issue #1985: completely off while nobody is home: it takes nothing over
        router.clear_hold(other, HOLD_TAKEOVER)
        log = _LOGGER.warning if room_f is not None else _LOGGER.info
        log(
            "Backup takeover: %s still not responding after the wait; %s takes over (cause=%s, policy=%s, room=%s,"
            " limit=%s, delay=%ds, zone=%s)",
            missing,
            other,
            cause,
            self.backup_policy(),
            room_f,
            limit_f,
            int(self.backup_delay_s()),
            self.host.log_id,
        )
        self._emit_hold_event(other, missing, phase="released", cause=cause, room_f=room_f, limit_f=limit_f)
        await self.async_reroute(f"{missing} is unavailable")
        other_state = self.host.hass.states.get(other)
        if other_state is None or is_unavailable_state(other_state.state):
            _LOGGER.warning(
                "Backup takeover: %s is not responding either; nothing can take over (zone=%s)",
                other,
                self.host.log_id,
            )
            return
        self._notify_takeover_once(missing, other, room_f=room_f)
        self.host.update_entities()

    def _notify_takeover_once(self, missing: str, other: str, *, room_f: float | None = None) -> None:
        """Tell the user, once per outage, that ``other`` now heats and cools this zone until ``missing`` is back
        (with ``room_f``: because the room passed its limit, Issue #1983).

        Issue #1985: when ``other`` is set to Off while nobody is home it does not take over (it starts only past a
        safety limit): the user is told that instead, once."""
        if self._notify_full_off_outage_once(missing, other) or self._notify_away_off_outage_once(missing, other):
            return
        sent = self.outage_notices.setdefault(missing, set())
        if "takeover" in sent:
            return
        sent.add("takeover")
        engine = self.host.engine
        names = {"source": engine._source_name(missing), "other": engine._source_name(other)}
        body = (
            i18n.Msg("notify.heat_source_takeover", **names)
            if room_f is None
            else i18n.Msg("notify.heat_source_takeover_limit", temp=i18n.Temp(room_f, self.host.temp_unit), **names)
        )
        self.host.notify(i18n.Msg("notify.title.entity_unavailable"), body, "entity_health")

    # ---- Issue #1983 (policies): Only if too cold or hot / Never, the release limits, the notices -----------------

    def backup_policy(self) -> str:
        """The zone's Backup takeover choice (``backup_takeover``; unknown or unset: Right away)."""
        return normalize_backup_takeover((getattr(self.host, "config", None) or {}).get(CONF_BACKUP_TAKEOVER))

    def backup_margin_f(self) -> float:
        """The Only if too cold or hot margin, °F (``backup_takeover_margin_f``, 1-10 °F, default 4 °F)."""
        raw = (getattr(self.host, "config", None) or {}).get(
            CONF_BACKUP_TAKEOVER_MARGIN_F, DEFAULT_BACKUP_TAKEOVER_MARGIN_F
        )
        try:
            value = float(raw)
        except TypeError, ValueError:
            return DEFAULT_BACKUP_TAKEOVER_MARGIN_F
        if not math.isfinite(value) or value <= 0:
            return DEFAULT_BACKUP_TAKEOVER_MARGIN_F
        return min(max(value, 1.0), 10.0)

    def _hold_limit_inputs(self) -> LimitInputs:
        """What the release-limit table reads now: the thresholds in force (the Heat / Cool Threshold sensors' numbers),
        the safety limits in force (``safety_limits``: the occupant's values, else the Vacation temperatures in force)
        and the margin."""
        heat: float | None = None
        cool: float | None = None
        try:
            thresholds = self.host.thresholds()
            heat = float(thresholds["heat"]) if thresholds.get("heat") is not None else None
            cool = float(thresholds["cool"]) if thresholds.get("cool") is not None else None
        except Exception:  # noqa: BLE001 - no threshold: the safety limits still apply
            _LOGGER.debug("Backup takeover: thresholds in force unavailable", exc_info=True)
        limits = safety_limits(self.host.config)
        return LimitInputs(heat, cool, limits.low_f, limits.high_f, self.backup_margin_f())

    def _outage_room_f(self, views: Mapping[str, SourceView] | None = None) -> float | None:
        """The room temperature for the release limits, °F: the zone's indoor reading, else (that reading is the
        silent thermostat's own) the ``current_temperature`` an available thermostat of the zone reports; None when
        neither can be read (the hold then stays, and Status says so)."""
        indoor = self.host.indoor_temp()
        if indoor is not None:
            return float(indoor)
        router = self.router
        if router is None:
            return None
        ordered = (*(h.entity for h in router.holds()), *router.sources)
        answering = [e for e in ordered if views is None or (views.get(e) is not None and views[e].available)]
        # Issue #1983: the thermostat reports in the zone's unit; the release limits are internal F
        return first_thermostat_room_f(self.host.hass, answering, self.host.temp_unit)

    def outage_side(self, other: str) -> str:
        """Which way a held ``other`` could be let run, for the notices and Status: the job's family (``heat`` /
        ``cool``), else (an Off job) what ``other`` can do: ``heat``, ``cool`` or ``both``."""
        router = self.router
        job = (router.job if router is not None else None) or MODE_OFF
        if job in ("heat", "cool"):
            return job
        view = SourceView.from_state(other, self.host.hass.states.get(other))
        heats, cools = view.can_do("heat"), view.can_do("cool")
        if heats and not cools:
            return "heat"
        if cools and not heats:
            return "cool"
        return "both"

    def _outage_limits(self, other: str) -> tuple[str, ReleaseLimit | None]:
        """The side (``outage_side``) and the takeover's release limit for it under the zone's choice."""
        side = self.outage_side(other)
        job = {"heat": "heat", "cool": "cool"}.get(side, "heat_cool")
        return side, release_limit(HOLD_TAKEOVER, self.backup_policy(), job, self._hold_limit_inputs())

    def _limit_params(self, other: str) -> dict[str, Any]:
        """``side`` / ``low`` / ``high`` message params of the held notice and the Status line."""
        side, limit = self._outage_limits(other)
        unit = self.host.temp_unit
        limits = safety_limits(self.host.config)
        low = limit.low_f if limit is not None and limit.low_f is not None else limits.low_f
        high = limit.high_f if limit is not None and limit.high_f is not None else limits.high_f
        return {"side": side, "low": i18n.Temp(low, unit), "high": i18n.Temp(high, unit)}

    async def _async_keep_backup_held(self, missing: str) -> None:
        """The wait is over under Only if too cold or hot / Never: the other thermostat stays held. Tell the user once
        per outage what would still start it, record it, then check the room (it may be past the limit already)."""
        router = self.router
        if router is None:
            return
        other = self.other_source(router, missing)
        params = self._limit_params(other)
        _LOGGER.info(
            "Backup takeover: %s still not responding after the wait; %s stays off (policy=%s, side=%s, zone=%s)",
            missing,
            other,
            self.backup_policy(),
            params["side"],
            self.host.log_id,
        )
        sent = self.outage_notices.setdefault(missing, set())
        if self._notify_full_off_outage_once(missing, other):
            pass  # completely off while nobody is home: nothing starts it
        elif self._notify_away_off_outage_once(missing, other):
            pass  # Issue #1985: set to Off while nobody is home; only a safety limit starts it (its own notice)
        elif "held" not in sent:
            sent.add("held")
            engine = self.host.engine
            self.host.notify(
                i18n.Msg("notify.title.entity_unavailable"),
                i18n.Msg(
                    "notify.heat_source_held",
                    source=engine._source_name(missing),
                    other=engine._source_name(other),
                    **params,
                ),
                "entity_health",
            )
            self._emit_hold_event(other, missing, phase="held", cause="wait_over")
        self.host.update_entities()
        await self.async_hold_check("wait over")

    def announce_back(self, entity: str) -> None:
        """``entity`` has its job back after an outage that outlasted the takeover wait: record it and tell the user,
        whatever the Backup takeover choice (once per outage: the callers clear its notices)."""
        router = self.router
        if router is None:
            return
        other = self.other_source(router, entity)
        self._emit_hold_event(other, entity, phase="back", cause="back")
        _LOGGER.info(
            "Backup takeover: %s is responding again and has its job back (policy=%s, zone=%s)",
            entity,
            self.backup_policy(),
            self.host.log_id,
        )
        engine = self.host.engine
        self.host.notify(
            i18n.Msg("notify.title.heat_source_back"),
            i18n.Msg("notify.heat_source_back", source=engine._source_name(entity)),
            "entity_health",
        )

    def _emit_hold_event(
        self,
        entity: str,
        stands_in_for: str | None,
        *,
        phase: str,
        cause: str,
        reason: str = HOLD_TAKEOVER,
        room_f: float | None = None,
        limit_f: float | None = None,
    ) -> None:
        """The Activity row of a hold (``heat_source_hold``; one type for every hold reason). Only after a wait is
        over, so a short blip leaves a log line and nothing else."""
        self.host.emit_event(
            "heat_source_hold",
            {
                "entity": entity,
                "for": stands_in_for,
                "reason": reason,
                "phase": phase,
                "cause": cause,
                "policy": self.backup_policy(),
                "room_f": round(room_f, 1) if room_f is not None else None,
                "limit_f": round(limit_f, 1) if limit_f is not None else None,
            },
        )

    async def async_hold_check(self, why: str) -> None:
        """The one safety check for every hold reason (Issue #1983; ``source_router.RELEASE_LIMITS``).

        While a hold is in force and no source still allowed is available and able to do the job, a held source that
        can do it is let run once the room is past its release limit (the takeover: the margin or the safety limit by
        the zone's choice; any other reason: the safety limits). A takeover hold counts only once its wait is over (the
        wait is strict, with no exception) and is then released for good (``_async_authorize_takeover``); any other
        reason's source is lifted until a missing allowed source is back. A Right away hold whose wait is over (the
        choice was changed after it) is released at once. Runs on each state change of either thermostat, each
        indoor reading and each update; never raises."""
        replanned = await self.host.away_off.async_restart_check(why)
        router = self.router
        if router is None or not router.holds():
            return
        try:
            await self._async_hold_check_locked(router, why)
            if replanned and router.holds():  # one pass ends the takeover's hold, the next one lets the thermostat run
                await self._async_hold_check_locked(router, why)
        except Exception:  # noqa: BLE001 - a safety check must never break a listener
            _LOGGER.warning("Backup takeover: hold check failed (%s)", why, exc_info=True)

    async def _async_hold_check_locked(self, router: SourceRouter, why: str) -> None:
        """``async_hold_check`` without its guard."""
        waiting = self._failover_unsubs
        policy = self.backup_policy()
        if policy == BACKUP_TAKEOVER_IMMEDIATE:
            for hold in router.holds():
                if hold.reason == HOLD_TAKEOVER and hold.stands_in_for and hold.stands_in_for not in waiting:
                    await self._async_authorize_takeover(hold.stands_in_for, cause="setting")
                    return
        engine = self.host.engine
        selection = engine.heat_source_selection()
        job = router.job or MODE_OFF
        blocked = router.held_out(selection, job)
        if not blocked:
            return
        views = engine._source_views(router)
        allowed = [e for e in order_for(selection, router.main, router.second) if e not in blocked]
        if any(views[e].available and views[e].can_do(job) for e in allowed):
            return
        candidates = [
            h
            for h in router.holds()
            if h.entity in blocked
            and views[h.entity].available
            and views[h.entity].can_do(job)
            and not self.host.away_off.full_off(h.entity)  # Issue #1985: never started, whatever other hold it has
            and not (h.reason == HOLD_TAKEOVER and h.stands_in_for in waiting)
        ]
        if not candidates:
            return
        room = self._outage_room_f(views)
        if room is None:
            _LOGGER.debug("Backup takeover: the room temperature cannot be read; held sources stay off (%s)", why)
            return
        inputs = self._hold_limit_inputs()
        for hold in candidates:
            limit = release_limit(hold.reason, policy, job, inputs)
            crossed = limit.crossed(room) if limit is not None else None
            if limit is None or crossed is None:
                continue
            limit_f = limit.low_f if crossed == "low" else limit.high_f
            cause = f"{'room' if limit.basis == 'margin' else 'safety'}_{crossed}"
            if hold.reason == HOLD_TAKEOVER and hold.stands_in_for:
                await self._async_authorize_takeover(hold.stands_in_for, cause=cause, room_f=room, limit_f=limit_f)
                return
            missing = frozenset(e for e in allowed if not views[e].available)
            router.lift(hold.entity, missing)
            _LOGGER.warning(
                "Source hold lifted: %s runs despite its %s hold (cause=%s, room=%.1f, limit=%.1f, zone=%s)",
                hold.entity,
                hold.reason,
                cause,
                room,
                limit_f,
                self.host.log_id,
            )
            self._emit_hold_event(
                hold.entity, None, phase="lifted", cause=cause, reason=hold.reason, room_f=room, limit_f=limit_f
            )
            if hold.reason == HOLD_AWAY_OFF:
                self._notify_away_off_lifted(hold.entity, missing, limit_f, crossed)
            await self.async_reroute(f"{hold.entity} lifted ({cause})")
            self.host.update_entities()
            return

    # ---- Issue #1985: a thermostat set to Off while nobody is home -----------------------------------------------

    def _notify_full_off_outage_once(self, missing: str, other: str) -> bool:
        """``missing`` stopped responding and ``other`` is completely off while nobody is home: tell the user once per
        outage that nothing heats or cools until ``missing`` responds or somebody is home. True when ``other`` is
        completely off (whether or not the notice was sent now)."""
        if not self.host.away_off.full_off(other):
            return False
        if self.host.away_off.restarts(
            other
        ):  # off now, and it does restart past a safe temperature: the Off notice says so
            return self._notify_away_off_outage_once(missing, other, off=True)
        sent = self.outage_notices.setdefault(missing, set())
        if "full_off" in sent:
            return True
        sent.add("full_off")
        engine = self.host.engine
        _LOGGER.warning(
            "Completely off: %s is not responding and %s is not started while nobody is home (zone=%s)",
            missing,
            other,
            self.host.log_id,
        )
        self.host.notify(
            i18n.Msg("notify.title.entity_unavailable"),
            i18n.Msg(
                "notify.heat_source_full_off_held",
                source=engine._source_name(missing),
                other=engine._source_name(other),
            ),
            "entity_health",
        )
        self._emit_hold_event(other, missing, phase="held", cause="wait_over", reason=HOLD_FULL_OFF)
        return True

    def _notify_away_off_outage_once(self, missing: str, other: str, *, off: bool = False) -> bool:
        """``missing`` stopped responding and ``other`` is set to Off while nobody is home: tell the user once per
        outage that ``other`` stays off and starts only past the lowest (or highest) safe temperature. True when
        ``other`` is held that way (whether or not the notice was sent now). ``off``: known to be, by its restart
        choice."""
        if not off and not self.host.away_off.held(other):
            return False
        sent = self.outage_notices.setdefault(missing, set())
        if "away_off" in sent:
            return True
        sent.add("away_off")
        limits = safety_limits(self.host.config)
        unit = self.host.temp_unit
        engine = self.host.engine
        side = self.outage_side(other)
        _LOGGER.info(
            "Away off: %s is not responding; %s stays off while nobody is home (side=%s, low=%.1f, high=%.1f, zone=%s)",
            missing,
            other,
            side,
            limits.low_f,
            limits.high_f,
            self.host.log_id,
        )
        self.host.notify(
            i18n.Msg("notify.title.entity_unavailable"),
            i18n.Msg(
                "notify.heat_source_away_off_held",
                source=engine._source_name(missing),
                other=engine._source_name(other),
                side=side,
                low=i18n.Temp(limits.low_f, unit),
                high=i18n.Temp(limits.high_f, unit),
            ),
            "entity_health",
        )
        self._emit_hold_event(other, missing, phase="held", cause="wait_over", reason=HOLD_AWAY_OFF)
        return True

    def _notify_away_off_lifted(
        self, entity: str, missing: frozenset[str], limit_f: float | None, crossed: str | None
    ) -> None:
        """A thermostat set to Off while nobody is home was let run because the room passed a safe temperature
        (Issue #1985): tell the user once per outage."""
        key = next(iter(sorted(missing)), entity)
        sent = self.outage_notices.setdefault(key, set())
        if "away_off_lifted" in sent:
            return
        sent.add("away_off_lifted")
        engine = self.host.engine
        unit = self.host.temp_unit
        self.host.notify(
            i18n.Msg("notify.title.entity_unavailable"),
            i18n.Msg(
                "notify.heat_source_away_off_lifted",
                other=engine._source_name(entity),
                source=", ".join(engine._source_name(e) for e in sorted(missing)) or engine._source_name(entity),
                side="cool" if crossed == "high" else "heat",
                limit=i18n.Temp(float(limit_f), unit) if limit_f is not None else "",
            ),
            "entity_health",
        )

    # ---- what the other surfaces show ----

    def outage_view(self) -> dict[str, Any] | None:
        """The zone's backup takeover right now, for Status, Next Automation, describe_zone and diagnostics (None:
        no outage). ``state``: ``confirming`` (the wait runs), ``held`` (the wait is over and the other thermostat
        stays off by the zone's choice), ``taken_over`` or ``switching_back`` (``SwitchBack.view``); ``low_f`` /
        ``high_f``: when the other one would be let run (°F)."""
        router = self.router
        if router is None:
            return None
        if (back := self.switch_back.view()) is not None:
            return back
        waiting = self._failover_unsubs
        selection = self.host.engine.heat_source_selection()
        blocked = router.held_out(selection, router.job or MODE_OFF)
        missing = other = None
        state = ""
        since: datetime | None = None
        for hold in router.holds():
            if hold.reason == HOLD_TAKEOVER and hold.stands_in_for and hold.entity in blocked:
                missing, other = hold.stands_in_for, hold.entity
                state = "confirming" if missing in waiting else "held"
                since = self._failover_since.get(missing) or hold.since
                break
        if missing is None:
            for entity, sent in self.outage_notices.items():
                live = self.host.hass.states.get(entity)
                if "takeover" in sent and (live is None or is_unavailable_state(live.state)):
                    missing, other, state = entity, self.other_source(router, entity), "taken_over"
                    break
        if missing is None or other is None:
            return None
        side, limit = self._outage_limits(other)
        if self.host.away_off.full_off(other):
            state, limit = "held", None  # Issue #1985: completely off while nobody is home: nothing starts it
            if self.host.away_off.restarts(other):
                job = side if side in ("heat", "cool") else "heat_cool"
                limit = release_limit(HOLD_AWAY_OFF, self.backup_policy(), job, self._hold_limit_inputs())
        takes_over_at = (
            since + timedelta(seconds=self.backup_delay_s()) if state == "confirming" and since is not None else None
        )
        return {
            "source": missing,
            "other": other,
            "state": state,
            "since": since.isoformat() if since is not None else None,
            "takes_over_at": takes_over_at.isoformat() if takes_over_at is not None else None,
            "policy": self.backup_policy(),
            "side": side,
            "low_f": limit.low_f if limit is not None else None,
            "high_f": limit.high_f if limit is not None else None,
            "room_readable": self._outage_room_f() is not None,
        }

    def outage_status(self) -> CodedText | None:
        """The Status line while the thermostat in use is out and the other one is held (Issue #1983), else None."""
        view = self.outage_view()
        if view is None or view["state"] in ("taken_over", "switching_back"):
            return None
        engine = self.host.engine
        names = {"source": engine._source_name(view["source"]), "other": engine._source_name(view["other"])}
        if view["state"] == "confirming" and view["policy"] == BACKUP_TAKEOVER_IMMEDIATE and view["takes_over_at"]:
            at = dt_util.parse_datetime(view["takes_over_at"])
            if at is not None:
                return CodedText(
                    "heat_source_takeover_soon",
                    i18n.Msg("status.auto.heat_source_takeover_soon", time=i18n.Time(dt_util.as_local(at)), **names),
                )
        if not view["room_readable"]:
            return CodedText("heat_source_held_blind", i18n.Msg("status.auto.heat_source_held_blind", **names))
        return CodedText(
            "heat_source_held",
            i18n.Msg("status.auto.heat_source_held", **names, **self._limit_params(view["other"])),
        )

    def outage_debug(self) -> dict[str, Any] | None:
        """The Debug / diagnostics view of the backup takeover (Issue #1983): the outage, the holds, the lifts and the
        waits running (None: one thermostat)."""
        router = self.router
        if router is None:
            return None
        return {
            "outage": self.outage_view(),
            "holds": [
                {
                    "entity": h.entity,
                    "reason": h.reason,
                    "for": h.stands_in_for,
                    "since": h.since.isoformat() if h.since is not None else None,
                }
                for h in router.holds()
            ],
            "lifted": sorted(router.lifted()),
            "waits": sorted(self._failover_unsubs),
            "policy": self.backup_policy(),
        }

    def takeover_at(self, now: datetime) -> tuple[datetime, str] | None:
        """When the held thermostat takes over under Right away, or the returned one gets its job back, and its name (a
        Next Automation step); else None."""
        if (back := self.switch_back.next_step(now)) is not None:
            return back
        view = self.outage_view()
        if view is None or view["state"] != "confirming" or view["policy"] != BACKUP_TAKEOVER_IMMEDIATE:
            return None
        at = dt_util.parse_datetime(view["takes_over_at"]) if view["takes_over_at"] else None
        if at is None or at <= now:
            return None
        return at, self.host.engine._source_name(view["other"])

    def apply_backup_takeover(self, data: Mapping[str, Any]) -> bool:
        """Make a changed backup takeover delay take effect at once (Issue #1983, no reload); False when unchanged.

        A wait that is running is re-armed for the time left: the new delay minus the time already waited (at least
        0, so a shorter delay that has already passed lets the other thermostat take over now). Never raises."""
        config = getattr(self.host, "config", None)
        if not isinstance(config, dict):
            return False
        policy_changed = self._apply_backup_policy(config, data)
        new = data.get(CONF_BACKUP_TAKEOVER_DELAY)
        if new == config.get(CONF_BACKUP_TAKEOVER_DELAY):
            if policy_changed:
                self.host.spawn(self.async_hold_check("setting"))
                self.host.update_entities()
            return policy_changed
        before = self.backup_delay_s()
        if new is None:
            config.pop(CONF_BACKUP_TAKEOVER_DELAY, None)
        else:
            config[CONF_BACKUP_TAKEOVER_DELAY] = new
        delay = self.backup_delay_s()
        _LOGGER.info(
            "Backup takeover delay changed %ds -> %ds (zone=%s, waits running=%d)",
            int(before),
            int(delay),
            self.host.log_id,
            len(self._failover_unsubs),
        )
        try:
            now = dt_util.now()
            for entity in list(self._failover_unsubs):
                since = self._failover_since.get(entity) or now
                self._arm_failover(entity, max(0.0, delay - seconds_since(since, now=now)), since=since)
        except Exception:  # noqa: BLE001 - a setting change must never break the update listener
            _LOGGER.warning("Backup takeover: re-arming the wait failed", exc_info=True)
        if policy_changed:
            self.host.spawn(self.async_hold_check("setting"))
        self.host.update_entities()
        return True

    def _apply_backup_policy(self, config: dict[str, Any], data: Mapping[str, Any]) -> bool:
        """Copy a changed Backup takeover choice or margin into the live config (Issue #1983); True when changed. A
        change to Right away after the wait releases a held thermostat at once (the hold check); a stricter choice
        never stops one that has already taken over (its hold is gone)."""
        changed = False
        for key in (CONF_BACKUP_TAKEOVER, CONF_BACKUP_TAKEOVER_MARGIN_F):
            new = data.get(key)
            if new == config.get(key):
                continue
            changed = True
            if new is None:
                config.pop(key, None)
            else:
                config[key] = new
        if changed:
            _LOGGER.info(
                "Backup takeover choice applied: policy=%s margin=%.1fF (zone=%s)",
                self.backup_policy(),
                self.backup_margin_f(),
                self.host.log_id,
            )
        return changed

    def _cancel_failover(self, entity: str | None = None) -> None:
        """Cancel the takeover wait of ``entity``, or every wait."""
        for key in [entity] if entity is not None else list(self._failover_unsubs):
            unsub = self._failover_unsubs.pop(key, None)
            self._failover_since.pop(key, None)
            if unsub is not None:
                unsub()
