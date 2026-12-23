"""Keeps a zone's comfort periods current while it runs (Issue #2004).

Occupant view: when a period's schedule (or on/off entity) turns on or off, the thermostat gets the new comfort
temperatures then, not at the next 30-minute cycle. Nothing happens while the change makes no difference (Away,
Vacation, asleep, or an earlier period in the list is already on). A manual thermostat change, an open door and the
fans keep their precedence, because the write is the regular cycle's own.

``ComfortPeriodWatch`` owns the ``LivePeriods`` readings every comfort read goes through
(``comfort_periods.comfort_setting``) and the ``WeekScheduleReader`` that tells the plan what is coming.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.core import Event
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .automation import _in_sleep_window
from .comfort_periods import LIVE_KEY, LivePeriods, period_entities, stored_periods
from .const import OCCUPANCY_AWAY, OCCUPANCY_VACATION
from .week_schedule import WeekScheduleReader

_LOGGER = logging.getLogger(__name__)

_READINGS = {"on": True, "off": False}


class ComfortPeriodWatch:
    """The comfort periods of one zone: their readings, their listeners, and the prompt switch."""

    def __init__(self, coordinator: Any) -> None:
        self._coordinator = coordinator
        self._live: LivePeriods | None = None
        self._reader: WeekScheduleReader | None = None
        self._unsubs: list[Any] = []
        self._started = False

    async def async_start(self) -> None:
        """Read every period's entity and follow it. Without periods this does nothing at all."""
        c = self._coordinator
        periods = stored_periods(c.config)
        if not periods:
            return
        self._live = LivePeriods(periods, clock=dt_util.now, applies=self._applies)
        entities = period_entities(c.config)
        for entity in entities:
            self._read(entity)
        c.config[LIVE_KEY] = self._live
        self._unsubs.append(
            async_track_state_change_event(c.hass, entities, c._zone_scoped(self._async_entity_changed))
        )
        self._reader = WeekScheduleReader(c.hass, self._on_week)
        self._reader.watch(entities)
        await self._reader.async_load()
        self._started = True
        _LOGGER.info(
            "Comfort periods watched: %s", ", ".join(f"{p.entity} ({p.heat:.1f}-{p.cool:.1f} F)" for p in periods)
        )

    def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        if self._reader is not None:
            self._reader.unload()

    def _applies(self, at: datetime) -> bool:
        """Occupied and awake at ``at``. Away covers today only, as in the plan and the chart."""
        engine = self._coordinator.automation_engine
        occupancy = getattr(engine, "_occupancy_mode", None)
        local = dt_util.as_local(at)
        if occupancy == OCCUPANCY_VACATION or (occupancy == OCCUPANCY_AWAY and local.date() <= dt_util.now().date()):
            return False
        return not _in_sleep_window(local, self._coordinator.config)

    def _read(self, entity: str) -> None:
        live = self._live
        if live is None:
            return
        state = self._coordinator.hass.states.get(entity)
        live.on[entity] = _READINGS.get(state.state) if state is not None else None
        changed = getattr(state, "last_changed", None)
        if isinstance(changed, datetime):
            live.since[entity] = changed
        else:
            live.since.pop(entity, None)

    def _on_week(self, entity: str) -> None:
        """A schedule helper's week was read for the first time or edited: the plan follows it."""
        if self._live is None or self._reader is None:
            return
        self._live.weeks[entity] = self._reader.week(entity)
        if self._started and not self._coordinator._startup_coalesce_active:
            self._coordinator._spawn(self._coordinator.async_request_refresh())

    async def _async_entity_changed(self, event: Event[Any]) -> None:
        live, c = self._live, self._coordinator
        if live is None:
            return
        entity = event.data["entity_id"]
        before = live.active()
        self._read(entity)
        after = live.active()
        if live.on[entity] is None:
            _LOGGER.warning("Comfort period entity %s cannot be read: the normal comfort temperatures apply", entity)
        if before == after:
            return
        _LOGGER.info(
            "Comfort period now: %s (was %s)",
            f"{after.entity} {after.heat:.1f}-{after.cool:.1f} F" if after else "none",
            before.entity if before else "none",
        )
        if c.automation_engine is None or c._current_classification is None:
            return
        if c._suppress_during_startup_coalescing("comfort period"):
            return  # the first write after startup reads the period itself
        await c._reapply_classification_after_tou_change()
        c._spawn(c.async_request_refresh())  # the plan, the chart and the room targets follow
