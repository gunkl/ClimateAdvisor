"""Going back to the thermostat that stopped responding (Issue #1983).

Occupant view: the main thermostat dropped out and the backup took over. When the main one answers again, Climate
Advisor waits until it has answered without a break for the zone's "Wait before switching back" (10 minutes by default,
0 = at once) before it hands the job back, so a thermostat that keeps dropping off Wi-Fi does not start and stop the
backup each time. The backup keeps the house comfortable meanwhile, and "it's back" is said once, when the job really
changes hands.

There is no wait when the user picks a heat source, when the backup stops responding too, or when the backup never took
over. The wait is a router hold on the returning thermostat (``source_router.SourceHold``), so every plan and command
stays with the backup; it is in memory only, so a restart during it switches back at once.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .automation import _call_later
from .const import (
    CONF_SWITCH_BACK_DELAY,
    DEFAULT_SWITCH_BACK_DELAY_SECONDS,
    MAX_SWITCH_BACK_DELAY_SECONDS,
)
from .source_router import (
    HEAT_SOURCE_BOTH,
    HOLD_SWITCH_BACK,
    MODE_OFF,
    SourceHold,
    SourceRouter,
    is_first_choice,
)
from .time_utils import seconds_since

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


def switch_back_delay_s(config: Mapping[str, Any]) -> float:
    """The zone's wait in seconds, 0 to 60 minutes; unset or unreadable is the default."""
    raw = config.get(CONF_SWITCH_BACK_DELAY)
    try:
        value = float(raw) if raw is not None else math.nan
    except TypeError, ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        return float(DEFAULT_SWITCH_BACK_DELAY_SECONDS)
    return min(value, float(MAX_SWITCH_BACK_DELAY_SECONDS))


class SwitchBack:
    """One zone's wait before the returned thermostat gets its job back."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        """Nothing is waiting."""
        self._coord = coordinator
        self._entity: str | None = None
        self._since: datetime | None = None
        self._cancel_timer: Callable[[], None] | None = None
        self._at_once: str | None = None  # back with a wait of 0: handed over by the change being handled

    # ---- what the coordinator asks ----

    @property
    def waiting(self) -> bool:
        """A returned thermostat's wait is running."""
        return self._entity is not None

    def waiting_for(self, entity: str) -> bool:
        """``entity`` is answering again and its wait is running."""
        return self._entity == entity

    @property
    def switches_back_at(self) -> datetime | None:
        """When the wait ends (None: none running)."""
        if self._since is None:
            return None
        return self._since + timedelta(seconds=switch_back_delay_s(self._coord.config))

    def view(self) -> dict[str, Any] | None:
        """The wait as ``coordinator.source_outage_view`` reports it, else None."""
        router, at = self._router(), self.switches_back_at
        if router is None or self._entity is None or self._since is None or at is None:
            return None
        return {
            "source": self._entity,
            "other": self._coord._other_source(router, self._entity),
            "state": "switching_back",
            "since": self._since.isoformat(),
            "switches_back_at": at.isoformat(),
        }

    def next_step(self, now: datetime) -> tuple[datetime, str] | None:
        """The hand-over as a Next Automation step: when, and the thermostat that takes the job."""
        at = self.switches_back_at
        if at is None or at <= now or self._entity is None:
            return None
        return at, self._coord.automation_engine._source_name(self._entity)

    # ---- what happened ----

    def source_back(self, entity: str) -> None:
        """``entity`` answers again: when the other thermostat had taken over from it, the wait starts here (unless it
        is 0). Synchronous: it runs before any handler of the change can command."""
        router = self._router()
        if router is None or not self._backup_took_over(router, entity):
            return
        delay = switch_back_delay_s(self._coord.config)
        if delay <= 0:
            self._at_once = entity
            return
        other = self._coord._other_source(router, entity)
        self._entity, self._since = entity, dt_util.now()
        router.set_hold(
            # only for jobs the backup can do: one it cannot do goes to the returned thermostat at once
            SourceHold(entity, HOLD_SWITCH_BACK, since=self._since, modes=router.known_modes().get(other) or None)
        )
        router.forget_off(entity)  # it may come back running: it is turned off once while the backup has the job
        self._arm(delay)
        _LOGGER.info(
            "Switch back: %s is responding again; %s keeps the job for %ds (zone=%s)",
            entity,
            other,
            int(delay),
            self._coord._zone_log_id(),
        )

    def take_at_once(self, entity: str) -> bool:
        """True (once) when ``entity`` came back after a takeover and there is no wait."""
        due, self._at_once = self._at_once == entity, None
        return due

    def source_lost(self, entity: str) -> None:
        """``entity`` stopped responding. The returned thermostat dropping again ends its wait (the next return starts
        a new one, still the same outage). The backup dropping ends the hold; ``async_finish`` follows."""
        if self._entity is None:
            return
        _LOGGER.info(
            "Switch back: %s stopped responding during the wait for %s (zone=%s)",
            entity,
            self._entity,
            self._coord._zone_log_id(),
        )
        if entity == self._entity:
            self.cancel()
        elif (router := self._router()) is not None:
            router.clear_hold(self._entity, HOLD_SWITCH_BACK)  # commands go to the returned thermostat from here on

    def selection_changed(self, selection: str) -> None:
        """The heat source was picked by hand: no wait. The re-route that follows hands the job over; "it's back" is
        said when the returned thermostat is part of the choice."""
        entity, router = self._entity, self._router()
        if entity is None or router is None:
            return
        self.cancel()
        self._coord._source_outage_notices.pop(entity, None)
        if selection == HEAT_SOURCE_BOTH or is_first_choice(selection, entity, router.main, router.second):
            self._coord._announce_source_back(entity)

    def apply_setting(self, data: Mapping[str, Any]) -> bool:
        """A changed wait takes effect at once; one that is running keeps the time already waited."""
        config = self._coord.config
        new = data.get(CONF_SWITCH_BACK_DELAY)
        if new == config.get(CONF_SWITCH_BACK_DELAY):
            return False
        if new is None:
            config.pop(CONF_SWITCH_BACK_DELAY, None)
        else:
            config[CONF_SWITCH_BACK_DELAY] = new
        delay = switch_back_delay_s(config)
        _LOGGER.info("Switch back: the wait is now %ds (zone=%s)", int(delay), self._coord._zone_log_id())
        if self._since is not None:
            self._arm(max(0.0, delay - seconds_since(self._since, now=dt_util.now())))
        self._coord.async_update_listeners()
        return True

    async def async_finish(self, why: str) -> None:
        """The wait is over: the returned thermostat gets its job back, and the household is told once."""
        entity, router = self._entity, self._router()
        if entity is None or router is None:
            return
        self.cancel()
        self._coord._source_outage_notices.pop(entity, None)
        await self._coord._async_reroute_heat_sources(f"{entity} is available again ({why})")
        if router.lead == entity:
            self._coord._announce_source_back(entity)
        else:
            _LOGGER.info("Switch back: %s has no job now, no notice (zone=%s)", entity, self._coord._zone_log_id())
        self._coord.async_update_listeners()

    def cancel(self) -> None:
        """End the wait without handing anything over (also the unload sweep's entry)."""
        entity, router = self._entity, self._router()
        self._entity = self._since = None
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None
        if entity is not None and router is not None:
            router.clear_hold(entity, HOLD_SWITCH_BACK)

    # ---- internals ----

    def _router(self) -> SourceRouter | None:
        return self._coord._source_router()

    def _backup_took_over(self, router: SourceRouter, entity: str) -> bool:
        """The other thermostat has the job, can keep it, and ``entity`` would take it back now."""
        coord = self._coord
        engine = coord.automation_engine
        selection = engine.heat_source_selection()
        other = coord._other_source(router, entity)
        if router.lead != other or not is_first_choice(selection, entity, router.main, router.second):
            return False
        if selection == HEAT_SOURCE_BOTH:
            return False  # the one that kept responding ran on its own; the returned one simply joins it
        if coord._startup_coalesce_active and not coord._source_outage_notices.get(entity):
            return False  # thermostats still loading after a restart: the startup re-route decides
        views = engine._source_views(router)
        if not views[other].available or other in router.held_out(selection, router.job or MODE_OFF):
            return False
        return router.plan(selection, views).lead == entity

    def _arm(self, seconds: float) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
        self._cancel_timer = _call_later(self._coord, seconds, self._coord._zone_scoped(self._async_wait_over))

    async def _async_wait_over(self, _now: Any) -> None:
        self._cancel_timer = None
        await self.async_finish("the wait is over")
