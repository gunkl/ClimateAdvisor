"""Doors and windows of one zone: what their sensors read, the delay after opening, and what happens then.

Occupant view: open a door or window and after the set delay the thermostat pauses, or natural ventilation starts; close
the last one and it goes on. A sensor that stops reporting never starts a pause, but it does not end one either: it
counts as it last read. A sensor that only reconnects while its window has been open for hours is no new opening.

The engine decides what an open or closed house means (``handle_door_window_open``,
``handle_all_doors_windows_closed``); this part tells it when.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    CONF_SENSOR_DEBOUNCE,
    CONF_SENSOR_POLARITY_INVERTED,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    is_availability_recovery,
)
from .time_utils import instant_after
from .whf_safety_live import after_sensor_event, check_after_event
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class OpeningsHost(ZoneHost):
    """What only this part asks of its zone."""

    def record_promise_reading(self) -> None:
        """The household promises see the house as it is at this moment."""
        self._c.watch.record_reading()


class OpeningsLive(ZonePart):
    """One zone's doors and windows. Event loop only."""

    host: OpeningsHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = OpeningsHost(coordinator)
        self.sensors: list[str] = []  # the sensors that are listened to
        self.open_timers: dict[str, Any] = {}  # opened, and still inside the delay
        self.timer_expiry: dict[str, str] = {}  # when that delay is over
        # Last REAL reading ("open"/"closed") per sensor; the coordinator saves and restores it (Issue #1181)
        self.last_readings: dict[str, str] = {}
        # Issue #645: last_changed timestamps known to be a reconnect/availability blip
        # (old_state was unavailable/unknown, not a genuine off->on transition) rather than
        # a real door-open event — see _async_door_window_changed()/delay_pending().
        self._reconnect_blips: dict[str, Any] = {}
        self._unsub: list[Callable[[], None]] = []

    def stop(self) -> None:
        for cancel in self.open_timers.values():
            cancel()
        self.open_timers.clear()
        self.timer_expiry.clear()
        self._unsubscribe()

    def start_listening(self) -> None:
        """Watch the zone's doors and windows. The coordinator calls it early in the set-up, before anything waits."""
        self.sensors = self.configured_sensors()
        self._subscribe()

    # ---- which sensors ----

    def configured_sensors(self) -> list[str]:
        """Resolve all monitored sensor entity IDs.

        Returns the configured door_window_sensors list directly. Binary sensor
        groups in HA are themselves binary_sensor entities, so they can be
        monitored without expansion — their state reflects member states.
        """
        return list(self.host.config.get("door_window_sensors", []))

    def _subscribe(self) -> None:
        """Subscribe to state changes for all resolved door/window sensors."""
        for sensor_id in self.sensors:
            self._unsub.append(
                async_track_state_change_event(
                    self.host.hass,
                    sensor_id,
                    self.host.scoped(self._async_door_window_changed),
                )
            )

    def _unsubscribe(self) -> None:
        """Unsubscribe all door/window sensor listeners."""
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    def follow_sensors(self) -> None:
        """Listen to the door/window sensors the zone has now."""
        # Re-resolve group membership in case it changed
        new_resolved = self.configured_sensors()
        if set(new_resolved) != set(self.sensors):
            _LOGGER.info("Door/window sensor membership changed; updating listeners")
            self._unsubscribe()
            self.sensors = new_resolved
            self._subscribe()

    # ---- what they read ----

    def state_is_open(self, state: Any) -> bool:
        """Return True when an HA contact-sensor State (or None) reads 'open', respecting polarity.

        Shared by ``is_open`` (the live read) and ``_async_door_window_changed``
        (the event's ``old_state``) so both agree on what "open" means (Issue #1048
        change 19) — an unavailable/unknown/missing state is never open.
        """
        if not state:
            return False
        if self.host.config.get(CONF_SENSOR_POLARITY_INVERTED, False):
            return bool(state.state == "off")
        return bool(state.state == "on")

    def real_reading(self, state: Any) -> str | None:
        """The one definition of a door/window sensor's REAL reading: ``"open"``, ``"closed"``, or ``None``.

        Issue #1181. ``None`` means the sensor is dark (unavailable, unknown or missing): it says nothing
        about the door or window. ``state_is_open`` stays the one definition of what "open" means (polarity);
        this adds only the dark case on top of it.
        """
        if not state or state.state not in ("on", "off"):
            return None
        return "open" if self.state_is_open(state) else "closed"

    def _record_reading(self, entity_id: str, state: Any) -> bool:
        """Remember a sensor's last real reading. Dark states are ignored. True when the record changed."""
        reading = self.real_reading(state)
        last = self.last_readings
        if reading is None or last.get(entity_id) == reading:
            return False
        _LOGGER.debug(
            "Contact sensor last real reading recorded: %s — %s (was %s)", entity_id, reading, last.get(entity_id)
        )
        last[entity_id] = reading
        return True

    def sync_readings(self) -> bool:
        """Record every configured sensor's live real reading and drop records of removed sensors.

        A dark sensor keeps its old record. True when anything changed (the caller persists).
        """
        last = self.last_readings
        changed = False
        for sensor_id in list(last):
            if sensor_id not in self.sensors:
                del last[sensor_id]
                changed = True
        for sensor_id in self.sensors:
            changed = self._record_reading(sensor_id, self.host.hass.states.get(sensor_id)) or changed
        return changed

    def is_open(self, entity_id: str) -> bool:
        """Check if a door/window sensor is in the 'open' state, respecting polarity."""
        return self.state_is_open(self.host.hass.states.get(entity_id))

    def holds_open(self, entity_id: str) -> bool:
        """True when this sensor must keep a door/window pause alive (Issue #1181, owner decision D1).

        The ONE authoritative question for every pause-ending / HVAC-restoring decision: a sensor holds the
        pause when it reads open, or when it is dark and its last real reading was open. A dark sensor whose
        last real reading was closed, or that never reported, does not hold anything -- and no dark sensor
        ever STARTS a pause (starting asks ``is_open``, which keeps counting a dark sensor closed).
        """
        if self.is_open(entity_id):
            return True
        if self.real_reading(self.host.hass.states.get(entity_id)) is not None:
            return False  # readable and not open: closed
        return self.last_readings.get(entity_id) == "open"

    def any_open(self) -> bool:
        """Return True if any monitored contact sensor is currently open."""
        return any(self.is_open(s) for s in self.sensors)

    def any_holding_open(self) -> bool:
        """True when any monitored sensor holds a door/window pause (see ``holds_open``)."""
        return any(self.holds_open(s) for s in self.sensors)

    # ---- the delay after opening ----

    def in_delay(self, entity_id: str) -> bool:
        """True while THIS sensor is open and still inside its own open delay (Issue #1227).

        Same signals as ``delay_pending`` (the timer registry, plus last_changed for the
        #623 registration race and the #645 reconnect-blip exclusion), asked for one sensor.
        """
        if entity_id in self.open_timers:
            return True
        if not self.is_open(entity_id):
            return False
        state = self.host.hass.states.get(entity_id)
        last_changed = getattr(state, "last_changed", None) if state else None
        if last_changed is None or self._reconnect_blips.get(entity_id) == last_changed:
            return False
        debounce_sec = self.host.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        return bool((dt_util.now() - last_changed).total_seconds() < debounce_sec)

    def any_settled_open(self) -> bool:
        """True when any monitored sensor holds open AND is past its OWN delay (Issue #1227).

        Per sensor, never house-wide: a window open for hours stays open while a second door is still
        inside its delay, and a door opened moments ago is not open yet even if another window is settled.
        """
        return any(self.holds_open(s) and not self.in_delay(s) for s in self.sensors)

    def any_open_and_settled(self) -> bool:
        """True when any monitored sensor READS open (not dark) AND is past its OWN delay (Issue #1289).

        The START-side read for nat-vent reactivation: one sensor open past its delay is enough to say
        "the house is open", whatever any other sensor is doing (a second door inside its delay does
        not hide it). Unlike ``any_settled_open`` (holding-based, for keeping a pause), a dark
        sensor never counts here -- a dark sensor never STARTS anything (Issue #1181).
        """
        return any(self.is_open(s) and not self.in_delay(s) for s in self.sensors)

    def delay_pending(self) -> bool:
        """True if any monitored sensor is open and still within its debounce window.

        Checks both the internal timer registry (open_timers, populated once
        _async_door_window_changed() has processed the state-changed event) and each
        open sensor's own HA-authoritative last_changed timestamp — so a sensor that
        has JUST opened, but whose debounce-timer registration hasn't run yet (a race
        between this coordinator's periodic refresh cycle and the event bus dispatching
        the state-changed callback — Issue #623), is still correctly treated as
        pending rather than settled. This is the single shared signal consumed by both
        automation.py's _sync_paused_by_door_with_live_sensors() (Issue #620) and
        _idle_open (Issue #504) — fixing it here fixes both callers.

        Issue #645: a sensor re-reporting "on" after an unavailable/unknown blip (e.g. a
        group/helper entity re-registering during an HA restart) stamps a fresh
        last_changed exactly like a genuine open would, even though the window has
        physically been open for hours — _async_door_window_changed() records that
        specific last_changed value in _reconnect_blips so it's excluded
        here rather than read as "just opened." A later GENUINE off->on transition moves
        last_changed again, which no longer matches the recorded blip value, so this
        exclusion never masks a real open.
        """
        if self.open_timers:
            return True
        debounce_sec = self.host.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        now = dt_util.now()
        for sensor_id in self.sensors:
            if not self.is_open(sensor_id):
                continue
            state = self.host.hass.states.get(sensor_id)
            last_changed = getattr(state, "last_changed", None) if state else None
            if last_changed is None:
                continue
            if self._reconnect_blips.get(sensor_id) == last_changed:
                continue
            if (now - last_changed).total_seconds() < debounce_sec:
                return True
        return False

    def cancel_delays(self) -> None:
        """Cancel all pending door/window debounce timers.

        Called when a manual HVAC override is detected so that orphaned
        debounce timers for still-open sensors cannot interfere with the
        manual grace period.
        """
        if self.open_timers:
            _LOGGER.info(
                "Cancelling %d pending debounce timer(s) due to manual override",
                len(self.open_timers),
            )
            for cancel in self.open_timers.values():
                cancel()
            self.open_timers.clear()
            self.timer_expiry.clear()

    # ---- a door or window changes ----

    @check_after_event(after_sensor_event)
    async def _async_door_window_changed(self, event: Event) -> None:
        """Handle a door/window sensor state change with debounce."""
        entity_id = event.data.get("entity_id", "")
        new_state = event.data.get("new_state")
        if not new_state:
            return

        # Issue #1215: a promise reading at the transition, so a sealed-house run (P9) ends where the window opened.
        self.host.record_promise_reading()
        self.host.cycles.flags()  # Issue #1512: windows are an exclusion flag on the open cycles

        # Issue #489: refresh immediately on every raw transition (open or closed) so
        # contact_status/contact_sensors reflect live sensor state right away. It does not
        # affect the debounce below, which still exclusively gates the HVAC pause/resume and
        # nat-vent decision. It is NOT display-only: the refresh runs the regular cycle
        # (apply_classification -> band apply), which writes the comfort setpoint through the
        # single setpoint path -- with the remote-sensor offset HELD while the sensor is inside
        # its debounce (Issue #1194 b, FREEZE).
        self.host.hass.async_create_task(self.host.request_refresh())

        # Issue #1181: remember the last REAL reading (old state first, so a missed earlier event still
        # leaves the right record). A sensor that goes dark keeps this record; it is what lets a pause the
        # sensor caused outlive the outage. Persisted so a restart during the outage keeps it.
        _record_changed = self._record_reading(entity_id, event.data.get("old_state"))
        _record_changed = self._record_reading(entity_id, new_state) or _record_changed
        if _record_changed:
            await self.host.save_state()

        if self.is_open(entity_id):
            # Issue #645: a group/helper sensor re-reporting "on" after being unavailable
            # (e.g. re-registering during an HA restart/integration reload) is not a genuine
            # door-open event — the physical state never changed, HA's state machine just
            # stamped a fresh last_changed on the unavailable->on transition. Starting a
            # normal debounce timer here would treat a window that's been open for hours the
            # same as a window that just opened, silently re-arming the ~10-minute debounce
            # protection on every restart. Record the blip's last_changed so
            # delay_pending() can exclude it, and skip debounce entirely — a
            # genuinely brand-new sensor (never seen this session) has no open_timers
            # entry either way, so live guards (_apply_comfort_band(), etc.) still see it as
            # open via _any_monitored_sensor_open(); nothing here weakens that.
            # old_state is deliberately NOT treated as a blip when None — HA's state-changed
            # listener only fires with old_state=None when the entity had no prior state at
            # all (not the case for an already-registered sensor waking from unavailable),
            # and treating it as a blip would risk silently skipping debounce on a genuine
            # first-ever open in some other, more exotic startup ordering.
            old_state = event.data.get("old_state")
            if is_availability_recovery(old_state):
                if new_state.last_changed is not None:
                    self._reconnect_blips[entity_id] = new_state.last_changed
                _LOGGER.info(
                    "Contact sensor reconnected while open: %s (was %s) — not a genuine open event, skipping debounce",
                    entity_id,
                    old_state.state if old_state else "none",
                )
                return

            # Sensor transitioned to open — start debounce timer if not already running
            if entity_id in self.open_timers:
                return  # Timer already pending for this sensor

            debounce_sec = self.host.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
            _expiry_time = instant_after(debounce_sec)
            _expiry_iso = _expiry_time.isoformat()
            self.timer_expiry[entity_id] = _expiry_iso
            _LOGGER.info(
                "Contact sensor opened: %s — debounce started (%ds), nat vent eval at %s",
                entity_id,
                debounce_sec,
                dt_util.as_local(_expiry_time).strftime("%H:%M:%S"),
            )

            @callback
            def _debounce_expired(_now: Any, eid: str = entity_id) -> None:
                """Debounce period elapsed — schedule async check."""

                async def _do_debounce() -> None:
                    self.open_timers.pop(eid, None)
                    self.timer_expiry.pop(eid, None)
                    if self.is_open(eid):
                        c = self.host.classification
                        _LOGGER.info(
                            "Debounce expired for %s — evaluating nat vent conditions "
                            "(classification=%s, hvac_mode=%s, windows_recommended=%s)",
                            eid,
                            c.day_type if c else "none",
                            c.hvac_mode if c else "none",
                            c.windows_recommended if c else False,
                        )
                        await self.host.decide(self.host.engine.handle_door_window_open, eid)
                        # Trigger coordinator refresh so sensor entities reflect post-evaluation state
                        self.host.hass.async_create_task(self.host.request_refresh())
                        if self.host.day_record.record:
                            self.host.day_record.record.door_window_pause_events += 1
                            sensor_key = eid.split(".")[-1]
                            self.host.day_record.record.door_pause_by_sensor[sensor_key] = (
                                self.host.day_record.record.door_pause_by_sensor.get(sensor_key, 0) + 1
                            )

                            # Track window compliance — credit any open during a windows-recommended day
                            c = self.host.classification
                            if c and c.windows_recommended and not self.host.day_record.record.windows_opened:
                                self.host.day_record.record.windows_recommended = (
                                    True  # credit and denominator agree (O5)
                                )
                                self.host.day_record.record.windows_opened = True
                                self.host.day_record.record.window_open_actual_time = dt_util.now().isoformat()

                            # Always track physical window opens (independent of recommendations)
                            if not self.host.day_record.record.windows_physically_opened:
                                self.host.day_record.record.windows_physically_opened = True
                                self.host.day_record.record.window_physical_open_time = dt_util.now().isoformat()

                            await self.host.save_state()

                self.host.hass.async_create_task(_do_debounce())

            cancel = self.host.call_later(debounce_sec, self.host.scoped_sync(_debounce_expired))
            self.open_timers[entity_id] = cancel
        else:
            # Sensor transitioned to closed — cancel any pending debounce timer
            cancel = self.open_timers.pop(entity_id, None)
            self.timer_expiry.pop(entity_id, None)
            self._reconnect_blips.pop(entity_id, None)
            if cancel:
                cancel()
                _LOGGER.info("Contact sensor closed: %s — debounce cancelled", entity_id)

            # Issue #1048 change 19: a closed->closed (or unavailable->closed) re-report
            # carries no information. After an HA restart every contact sensor re-registers
            # and fires one of these, which flooded the Activity Log with ~48 identical
            # "all sensors closed" rows. Skip only when nothing could need clearing: the
            # prior state exists and was not open, the engine is not paused by a door (a
            # persisted pause must still clear after a restart), nat-vent is inactive and no
            # fan session is live (handle_all_doors_windows_closed() also ends those).
            # old_state=None (no prior state at all) always proceeds.
            _old_state = event.data.get("old_state")
            _engine = self.host.engine
            if (
                _old_state is not None
                and not self.state_is_open(_old_state)
                and not _engine._paused_by_door
                and not _engine._natural_vent_active
                and not _engine.fan_owner.active
                and not _engine.fan_owner.override_active
            ):
                _LOGGER.debug(
                    "Contact sensor closed re-report skipped: %s (was %s) — nothing paused or ventilating",
                    entity_id,
                    getattr(_old_state, "state", "none"),
                )
                return

            # Check if ALL monitored sensors are now closed. Issue #1181: a sensor that is dark after last
            # reading OPEN is not closed -- it holds the pause until it reports again (owner decision D1).
            all_closed = not self.any_holding_open()
            if not all_closed and self.real_reading(new_state) is None:
                _LOGGER.info(
                    "Contact sensor unreadable: %s (state=%r) — last real reading %s; any door/window pause it caused"
                    " holds until it reports again or the thermostat is changed",
                    entity_id,
                    getattr(new_state, "state", "none"),
                    self.last_readings.get(entity_id, "none"),
                )
            if all_closed:
                # Track window close time if we were tracking compliance
                if (
                    self.host.day_record.record
                    and self.host.day_record.record.windows_opened
                    and self.host.day_record.record.window_close_actual_time is None
                ):
                    self.host.day_record.record.window_close_actual_time = dt_util.now().isoformat()
                # Track physical close time (independent of recommendations)
                if (
                    self.host.day_record.record
                    and self.host.day_record.record.windows_physically_opened
                    and self.host.day_record.record.window_physical_close_time is None
                ):
                    self.host.day_record.record.window_physical_close_time = dt_util.now().isoformat()
                await self.host.decide(self.host.engine.handle_all_doors_windows_closed)
                # Issue #489: post-decision refresh, mirroring the open path's
                # post-handle_door_window_open refresh above — covers the real-pause-
                # resume case (HVAC mode/temp restored, grace started), not just the
                # display-only case already handled by the top-of-function refresh.
                self.host.hass.async_create_task(self.host.request_refresh())
                await self.host.save_state()

    # ---- the planned window time ends ----

    def check_planned_window_end(self) -> None:
        """Pause for a window left open when the planned window period ends (Issue #1211, owner decision O4).

        The period ends silently (clock past ``window_close_time``/the ODE cutoff, or the flag cleared by the
        live gate or a reclassification); the engine detects that edge and runs its pause-only reconcile.
        Scheduled as a task because the callers are synchronous (the 5-minute tick, ``_apply_outdoor_temp``).
        """
        engine = self.host.engine
        if engine is None or engine.consume_planned_window_exit_edge() is not True:
            return
        self.host.spawn(self._async_planned_window_exit_sync())

    async def _async_planned_window_exit_sync(self) -> None:
        try:
            await self.host.decide(self.host.engine.async_sync_after_planned_window_exit)
        except Exception:
            _LOGGER.warning("Planned-window exit reconcile failed; the next cycle retries", exc_info=True)
