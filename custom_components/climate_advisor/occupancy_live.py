"""Whether somebody is home in one zone, and what happens when everyone leaves or someone comes back.

Occupant view: the home, vacation and guest switches say who is there. A change must hold for a minute before it counts,
so a switch that drops out does not send a welcome. Coming home and vacation act at once; when everyone leaves, the
away temperatures wait for the delay set in Configure.

What an empty or occupied house does to the thermostat is the engine's (``handle_occupancy_away`` and its siblings);
``away_off_live`` has the "When away" choice. The mode itself is the coordinator's (``host.occupancy_mode``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AWAY_DELAY_MINUTES,
    CONF_GUEST_TOGGLE,
    CONF_GUEST_TOGGLE_INVERT,
    CONF_HOME_TOGGLE,
    CONF_HOME_TOGGLE_INVERT,
    CONF_VACATION_TOGGLE,
    CONF_VACATION_TOGGLE_INVERT,
    OCCUPANCY_AWAY,
    OCCUPANCY_GUEST,
    OCCUPANCY_HOME,
    OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
    OCCUPANCY_TOGGLE_KEYS,
    OCCUPANCY_VACATION,
    is_unavailable_state,
)
from .occupancy_priority import OccupancyPriorityInputs, decide_occupancy_priority
from .safety_hold import away_delay_minutes
from .time_utils import seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class OccupancyHost(ZoneHost):
    """What only this part asks of its zone."""

    def set_occupancy_mode(self, mode: str) -> None:
        """The zone acts on ``mode`` from now on."""
        self._c._occupancy_mode = mode

    def read_room_sensors_again(self) -> None:
        """Which room sensors count depends on who is home."""
        self._c.sensor_health.refresh()

    def replan_day(self) -> None:
        """The plan of the day depends on who is home."""
        self._c.timeline.run("occupancy")


class OccupancyLive(ZonePart):
    """Who is home in one zone. Event loop only, except ``restore_held``."""

    host: OccupancyHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = OccupancyHost(coordinator)
        self.away_since: datetime | None = None
        self.away_timer: Callable[[], None] | None = None  # the delay after leaving
        self.away_ends: datetime | None = None  # Issue #2119: when that timer fires; set and cleared with it
        # Issue #1739: last real (on/off) effective value per toggle entity, so an unavailable/unknown toggle keeps
        # it; the 60 s confirmation timer for a toggle change that would move the mode (and the entity that armed it).
        self._last_known: dict[str, bool] = {}
        self.mode_restored = False  # a same-day occupancy mode was restored from disk
        self._confirm_cancel: Callable[[], None] | None = None
        self._confirm_entity: str | None = None
        self._confirm_mode: str | None = None  # the mode the pending confirmation would move to
        self._unsub: list[Callable[[], None]] = []
        #: Issue #1050: a comfort restore on arrival waits; as of the last cycle, for the chart's worker thread.
        self.restore_held = False

    def stop(self) -> None:
        self.cancel_away_timer()
        self.cancel_confirmation()  # Issue #1739: no late mode change after unload/reload
        self.stop_listening()

    # ---- start ----

    def restore_day(self, state: Mapping[str, Any]) -> None:
        """Take over the saved occupancy (same day only; ``settle_mode`` lets the live toggles win, Issue #1354)."""
        _saved_mode = state.get("occupancy_mode")
        self.host.set_occupancy_mode(_saved_mode if isinstance(_saved_mode, str) else OCCUPANCY_HOME)
        self.mode_restored = "occupancy_mode" in state  # Issue #1739: seeds unavailable toggles at startup
        self.host.engine.set_occupancy_mode(self.host.occupancy_mode)
        away_since = state.get("occupancy_away_since")
        if away_since:
            try:
                self.away_since = datetime.fromisoformat(away_since)
            except ValueError, TypeError:
                self.away_since = None

    def settle_mode(self) -> None:
        """At start: the mode the toggles say now, for this zone and its engine."""
        _restored_engine_mode = self.host.engine._occupancy_mode
        self._seed_from_restored_mode()  # Issue #1739
        self.host.set_occupancy_mode(self.mode_from_toggles())
        # Issue #1984: a change of occupancy while Home Assistant was off counts from now
        if self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            self.host.tou.left()
        else:
            self.host.tou.arrived(dt_util.now())
        # Issue #1354: the live toggles win over a restored mode (the engine is single, no shadow engine to sync).
        # A restore from another day no longer carries the mode, and a same-day one may be stale.
        self.host.engine.set_occupancy_mode(self.host.occupancy_mode)
        if _restored_engine_mode != self.host.occupancy_mode:
            _LOGGER.info(
                "Occupancy at startup: engine %s -> live toggles %s", _restored_engine_mode, self.host.occupancy_mode
            )
        if self.host.occupancy_mode not in {OCCUPANCY_HOME, OCCUPANCY_GUEST} and self.away_since is None:
            # Count away minutes from startup. No 15-minute away timer and no handle_occupancy_*() here: the
            # setback reaches the thermostat through the normal plan application (startup coalesce).
            self.away_since = dt_util.now()

    # ---- the toggles ----

    def start_listening(self) -> None:
        """Subscribe to state changes for all configured occupancy toggles."""
        for conf_key in OCCUPANCY_TOGGLE_KEYS:
            entity_id = self.host.config.get(conf_key)
            if entity_id:
                self._unsub.append(
                    async_track_state_change_event(
                        self.host.hass,
                        entity_id,
                        self.host.scoped(self._async_occupancy_toggle_changed),
                    )
                )

    def stop_listening(self) -> None:
        """Unsubscribe all occupancy toggle listeners."""
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    def _toggle_on(self, entity_id: str, invert: bool) -> bool:
        """Check if a toggle entity is effectively ON, respecting invert.

        Issue #1739: toggles shared with HomeKit drop to ``unavailable``/``unknown`` (or the entity is briefly
        missing) for reasons that have nothing to do with anyone coming or going. Such a state is not a reading:
        the toggle keeps its last real on/off value. Only a toggle that never reported one (and was not seeded from
        the restored mode, see ``_seed_from_restored_mode``) counts as OFF.
        """
        state = self.host.hass.states.get(entity_id)
        if not state or is_unavailable_state(state.state):
            known = self._last_known.get(entity_id)
            if state:
                _LOGGER.warning(
                    "Occupancy toggle %s is %s — keeping last known value: %s",
                    entity_id,
                    state.state,
                    "none, treating as OFF" if known is None else ("on" if known else "off"),
                )
            return bool(known)
        raw_on = state.state == "on"
        effective = not raw_on if invert else raw_on
        self._last_known[entity_id] = effective
        return effective

    def _seed_from_restored_mode(self) -> None:
        """Issue #1739: at startup, a toggle with no real reading takes the value the restored mode implies.

        Without it an unavailable vacation toggle at startup computes OFF and a same-day restored vacation mode would
        flip to home (and send a welcome). Only a same-day restored mode counts (``mode_restored``); with
        nothing restored the toggle keeps the old behaviour (OFF). The seed lives in the same last-known store, so a
        toggle that stays unavailable keeps it until it reports. That store is not persisted itself: the same-day
        restored mode is what the seed is derived from, and a restore from another day carries no mode at all.
        """
        if not self.mode_restored:
            return
        mode = self.host.occupancy_mode
        implied = {
            CONF_GUEST_TOGGLE: mode == OCCUPANCY_GUEST,
            CONF_VACATION_TOGGLE: mode == OCCUPANCY_VACATION,
            CONF_HOME_TOGGLE: mode in (OCCUPANCY_HOME, OCCUPANCY_GUEST),
        }
        for conf_key, effective_on in implied.items():
            entity_id = self.host.config.get(conf_key)
            if not entity_id or entity_id in self._last_known:
                continue
            state = self.host.hass.states.get(entity_id)
            if state is not None and not is_unavailable_state(state.state):
                continue  # it reports a real value: that is read as usual
            self._last_known[entity_id] = effective_on
            _LOGGER.info(
                "Occupancy toggle %s has no reading at startup — assuming %s from the restored %s mode",
                entity_id,
                "on" if effective_on else "off",
                mode,
            )

    def mode_from_toggles(self) -> str:
        """Compute effective occupancy mode from toggle entities (priority order).

        Issue #744 (strangler-fig completion Phase 4): resolves each toggle's
        effective boolean via ``self._toggle_on()`` (still the only HA-state
        touchpoint — reads ``hass.states`` and applies the invert flag), then
        delegates the guest > vacation > home/away priority decision itself to
        ``occupancy_priority.decide_occupancy_priority()``, a pure leaf. Not flag-
        gated — see that module's own docstring for why this extraction needed no
        A/B shadow proof (it was already effectively pure).
        """
        cfg = self.host.config
        guest_entity: str | None = cfg.get(CONF_GUEST_TOGGLE)
        vacation_entity: str | None = cfg.get(CONF_VACATION_TOGGLE)
        home_entity: str | None = cfg.get(CONF_HOME_TOGGLE)
        inputs = OccupancyPriorityInputs(
            guest_configured=bool(guest_entity),
            guest_on=bool(guest_entity and self._toggle_on(guest_entity, cfg.get(CONF_GUEST_TOGGLE_INVERT, False))),
            vacation_configured=bool(vacation_entity),
            vacation_on=bool(
                vacation_entity and self._toggle_on(vacation_entity, cfg.get(CONF_VACATION_TOGGLE_INVERT, False))
            ),
            home_configured=bool(home_entity),
            home_on=bool(home_entity and self._toggle_on(home_entity, cfg.get(CONF_HOME_TOGGLE_INVERT, False))),
        )
        return decide_occupancy_priority(inputs)

    def _toggle_states(self) -> dict[str, str]:
        """``{toggle entity id: its state now}`` for the configured home / vacation / guest toggles (never raises)."""
        snapshot: dict[str, str] = {}
        for conf_key in OCCUPANCY_TOGGLE_KEYS:
            entity_id = self.host.config.get(conf_key)
            if not entity_id:
                continue
            state = self.host.hass.states.get(entity_id)
            snapshot[str(entity_id)] = str(state.state) if state is not None else "missing"
        return snapshot

    # ---- a toggle changes ----

    async def _async_occupancy_toggle_changed(self, event: Event) -> None:
        """Handle an occupancy toggle state change (Issue #1739: a change must hold for 60 s before it acts).

        The mode is recomputed now only to decide whether to arm (or re-arm) the confirmation; the move itself, with
        all of its side effects, happens in ``apply_confirmed_change`` once the toggles still say so.
        """
        entity_id = event.data.get("entity_id", "unknown")
        new_mode = self.mode_from_toggles()
        pending = self._confirm_cancel is not None

        if new_mode == self.host.occupancy_mode:
            if pending:
                armed_by = self._confirm_entity
                self.cancel_confirmation()
                _LOGGER.info(
                    "Occupancy toggle change reverted within %ds — mode stays %s (trigger: %s, first change: %s)",
                    OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
                    new_mode,
                    entity_id,
                    armed_by,
                )
            return  # No effective change

        if pending and self._confirm_mode == new_mode:
            # An event that leaves the pending target unchanged (an attribute update, a toggle dropping to
            # unavailable and keeping its last value, a toggle the priority ignores) is no new reading: the window
            # keeps running, so a chatty entity cannot hold off a real change for ever.
            _LOGGER.debug(
                "Occupancy toggle event: confirmation of %s -> %s already pending (trigger: %s)",
                self.host.occupancy_mode,
                new_mode,
                entity_id,
            )
            return

        self.cancel_confirmation()  # a change to another mode restarts the window
        _LOGGER.info(
            "Occupancy toggle change %s -> %s waiting %ds for confirmation (trigger: %s)",
            self.host.occupancy_mode,
            new_mode,
            OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
            entity_id,
        )

        @callback
        def _occupancy_toggle_confirm_expired(_now: Any) -> None:
            self._confirm_cancel = None
            trigger = self._confirm_entity or "unknown"
            self._confirm_entity = None
            self._confirm_mode = None
            self.host.spawn(self.apply_confirmed_change(trigger))

        self._confirm_entity = entity_id
        self._confirm_mode = new_mode
        self._confirm_cancel = self.host.call_later(
            OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
            self.host.scoped_sync(_occupancy_toggle_confirm_expired),
        )

    def cancel_confirmation(self) -> None:
        """Cancel a pending occupancy toggle confirmation (Issue #1739)."""
        cancel = self._confirm_cancel
        if cancel:
            cancel()
            _LOGGER.debug("Occupancy toggle confirmation cancelled")
        self._confirm_cancel = None
        self._confirm_entity = None
        self._confirm_mode = None

    async def apply_confirmed_change(self, trigger_entity: str) -> None:
        """Move the occupancy mode if the toggles still differ from it after the confirmation window (Issue #1739)."""
        new_mode = self.mode_from_toggles()

        if new_mode == self.host.occupancy_mode:
            _LOGGER.debug("Occupancy toggle confirmation: mode already %s — nothing to do", new_mode)
            return

        old_mode = self.host.occupancy_mode
        _LOGGER.info(
            "Occupancy mode changed: %s -> %s (trigger: %s)",
            old_mode,
            new_mode,
            trigger_entity,
        )

        # Track away minutes
        now = dt_util.now()
        present_modes = {OCCUPANCY_HOME, OCCUPANCY_GUEST}
        was_present = old_mode in present_modes
        is_present = new_mode in present_modes
        delay_minutes = away_delay_minutes(self.host.config)
        setback_at = now + timedelta(minutes=delay_minutes)

        if was_present and not is_present:
            # Leaving home
            self.away_since = now
            # Issue #1984: until the away timer sets the house back, an arrival's usual temperatures stay
            self.host.tou.left(setback_at)
        elif not was_present and is_present:
            # Cancel pending away setback timer
            self.cancel_away_timer()
            self.host.tou.arrived(now)  # Issue #1984: before any band is resolved for the new occupancy
            # Returning home
            if self.away_since and self.host.day_record.record:
                elapsed = seconds_since(self.away_since, now=now) / 60.0
                self.host.day_record.record.occupancy_away_minutes += elapsed
                _LOGGER.debug(
                    "Away duration: %.1f minutes added to daily record",
                    elapsed,
                )
            self.away_since = None

        self.host.set_occupancy_mode(new_mode)
        # Issue #85: sync occupancy mode to engine immediately so guards
        # take effect even before the delayed away timer fires
        self.host.engine.set_occupancy_mode(new_mode)
        self.host.arrival.occupancy_changed(old_mode, new_mode)  # Issue #1981
        self._emit_change(old_mode, new_mode, trigger_entity)  # Issue #1826 (observability)
        if was_present and not is_present:
            await self.host.fireplace.everyone_left()  # Issue #1545: everyone left with the fireplace on
        # Issue #1826: the bedroom sensor stops (or starts) counting with the occupancy: switch the room's reading
        # and announce it now, so the next decision (the remote loop's step on a return home) reads the right sensor.
        try:
            self.host.read_room_sensors_again()
        except Exception:  # noqa: BLE001 - must never skip the occupancy handler, chart row or save
            _LOGGER.debug("indoor sensor health refresh after occupancy change failed", exc_info=True)
        # Issue #1230 R3a: an occupancy change regenerates the timeline (shadow; never raises).
        self.host.replan_day()

        # Issue #1405: a Home/Guest bank's end timer never fires into another occupancy.
        self.host.tou.cancel_home_end()

        # Issue #1826: the welcome-home log line names the toggle whose confirmed change this is
        self.host.engine.occupancy_trigger_entity = trigger_entity
        try:
            # Call appropriate automation handler
            if new_mode == OCCUPANCY_VACATION:
                self.cancel_away_timer()
                await self.run_handler(OCCUPANCY_VACATION)
            elif new_mode == OCCUPANCY_AWAY:
                delay_seconds = delay_minutes * 60
                _LOGGER.info(
                    "Starting %d-minute occupancy away timer before applying setback",
                    delay_minutes,
                )
                self.cancel_away_timer()

                async def _apply_away_setback() -> None:
                    await self.run_handler(OCCUPANCY_AWAY)
                    self.host.add_chart_row("occupancy_setback")  # Issue #1425: the band changes here
                    self.host.refresh_after_occupancy()

                @callback
                def _occupancy_away_timer_expired(_now: Any) -> None:
                    self.away_timer = None
                    self.away_ends = None
                    self.host.engine.set_away_setback_pending(False)  # Issue #1433: the setback is due now
                    _LOGGER.info("Occupancy away timer expired — applying setback")
                    self.host.hass.async_create_task(_apply_away_setback())

                self.away_timer = self.host.call_later(
                    delay_seconds,
                    self.host.scoped_sync(_occupancy_away_timer_expired),
                )
                self.away_ends = setback_at
                # Issue #1433: until the timer expires no other path (the 30-minute cycle, bedtime, pre-cool, a
                # time-of-use start) sends the setback; the thermostat stays on the home band the chart draws (#1425).
                self.host.engine.set_away_setback_pending(True)
            elif new_mode in present_modes:
                self.cancel_away_timer()
                # Issue #899: occupancy left away/vacation — cancel any pending TOU T_start
                # guard timer rather than leaving it to fire later against a mode it no longer
                # applies to.
                self.host.tou.cancel_away_start()
                await self.run_handler(new_mode)
        finally:
            self.host.engine.occupancy_trigger_entity = None

        # Issue #1425: a chart row at the change itself, so the Away strip and the band start and end when you left
        # and came home, not at the next 30-minute poll.
        self.host.add_chart_row("occupancy_change")
        self.host.refresh_after_occupancy()
        await self.host.save_state()

    def _emit_change(self, old_mode: str, new_mode: str, trigger_entity: str) -> None:
        """One ``occupancy_mode_changed`` Activity row per confirmed occupancy change, in BOTH directions (Issue #1826).

        Why: a "Welcome home" that arrives while the occupant is away left only a chart row and INFO logs, so nobody
        could tell which toggle moved the mode. Carries the entity whose change was confirmed and the state of every
        configured toggle at that moment. Observational: nothing reads it back, and it never raises into the change.
        """
        try:
            self.host.emit_event(
                "occupancy_mode_changed",
                {
                    "zone": self.host.title,
                    "old_occupancy": old_mode,
                    "new_occupancy": new_mode,
                    "trigger_entity": trigger_entity,
                    "toggle_states": self._toggle_states(),
                },
            )
        except Exception:  # noqa: BLE001 - an observability row must never abort the occupancy change
            _LOGGER.debug("occupancy_mode_changed event failed", exc_info=True)

    # ---- the delay after leaving ----

    def apply_away_delay(self, data: Mapping[str, Any]) -> None:
        """The saved delay after leaving (Issue #1985), used the next time everyone leaves; a wait already running keeps
        its time."""
        self.host.config[CONF_AWAY_DELAY_MINUTES] = away_delay_minutes(data)

    def cancel_away_timer(self) -> None:
        """Cancel any pending occupancy away setback timer."""
        if self.away_timer:
            self.away_timer()
            self.away_timer = None
            self.away_ends = None
            _LOGGER.debug("Occupancy away timer cancelled")
        _engine = getattr(self.host, "engine", None)
        if _engine is not None:
            _engine.set_away_setback_pending(False)  # Issue #1433: no timer, nothing waits for it

    # ---- the engine acts ----

    async def run_handler(self, mode: str) -> None:
        """Run the engine's occupancy handler for an occupancy CHANGE (Issue #1409): inside an open bank window the
        handler's band write becomes the new occupancy's bank write. The only entry the occupancy toggle (and its
        delayed away timer) uses; the harness drives occupancy events through it too."""
        ae = self.host.engine
        handler = {
            OCCUPANCY_AWAY: ae.handle_occupancy_away,
            OCCUPANCY_VACATION: ae.handle_occupancy_vacation,
        }.get(mode, ae.handle_occupancy_home)
        ae._occupancy_bank_write = self.host.tou.occupancy_bank_write
        if mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):  # Issue #1984: the schedule's own choice is back
            self.host.tou.left()
        else:
            self.host.tou.arrived(dt_util.now())
        # Issue #1985: off with a restart is decided from the room now, before the handler plans with it
        _step = getattr(ae, "step_away_restart", None)
        if callable(_step) and not self.host.settling and getattr(self.host, "classification", None) is not None:
            _step()
        with ae.occupancy_change():  # scoped to this task (a context variable), not engine-wide
            await handler()
        # Issue #1984: home again before the setback was ever applied, the restore above has nothing to write; a period
        # an arrival relaxed still goes to the usual temperatures now. No change of the period's band: nothing is sent.
        if self.host.tou.relaxed_peak() is not None:
            await self.host.tou.async_check_period(source="arrival")
        # Issue #1985: a thermostat set to Off while nobody is home (or back from Off) is re-routed now, also when the
        # handler's write was deferred (a door open, an override pending); no change of holds: nothing is sent.
        _sync = getattr(ae, "sync_away_off_holds", None)
        if self.host.sources.router is not None and callable(_sync) and _sync() is True:
            await self.host.sources.async_reroute(f"occupancy {mode}")

    def refresh_restore_hold(self) -> bool:
        """True while the engine is holding a deferred arrival-home comfort restore (Issue #1050).

        EVENT LOOP ONLY: the engine accessor reads ``hass.states`` and self-clears its pending
        marker. ``get_chart_data()`` runs in an executor thread (api.py) and reaches the band
        builder, so it must never call this -- it reads ``restore_held``, which
        this method refreshes once per cycle from ``_resolve_target_band_schedule()``.
        """
        engine = getattr(self.host, "engine", None)
        accessor = getattr(engine, "occupancy_restore_hold_reason", None)
        held = callable(accessor) and isinstance(accessor(), str)
        self.restore_held = held
        return held
