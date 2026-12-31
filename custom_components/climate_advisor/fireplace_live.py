"""The fireplace in the running zone (Issue #1545): the signal, the lockout, the blower, the notices and the turn-off.

One ``FireplaceSession`` per zone (``fireplace.py`` holds the rules; this is the live side). While the signal is on:
heating holds at the Away range when the zone's heat-hold option is on (Issue #1892, off by default; the engine's band,
``_fireplace_band``, which widens the ceiling either way), cooling and the fans are locked out (zone capability and
``fan_owner.activate``), the blower may circulate the fire's heat (forced air with a room sensor), learning is masked
until the tail ends, and the heat notices run. Climate Advisor never turns a fireplace on.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import i18n
from .blower_handoff import ECHO_S, BlowerHandoff, OffStep
from .comfort_band import ComfortBand, resolve_active_band
from .comfort_periods import comfort_setting
from .const import (
    CONF_FAN_MODE,
    CONF_FIREPLACE_BLOWER_CIRCULATION,
    CONF_FIREPLACE_ENTITY,
    CONF_FIREPLACE_HEAT_HOLD,
    CONF_FIREPLACE_OFF_WHEN_AWAY,
    CONF_FIREPLACE_ROOM_SENSOR,
    DEFAULT_FIREPLACE_BLOWER_CIRCULATION,
    DEFAULT_FIREPLACE_HEAT_HOLD,
    DEFAULT_FIREPLACE_OFF_WHEN_AWAY,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_WHOLE_HOUSE,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
)
from .current_hold import CurrentHold, hold_sentence_msg
from .fan_mode_resolver import is_thermostat_fan_physically_active
from .fireplace import (
    ALERT_EXTREME,
    ALERT_KINDS,
    CONTROLLABLE_DOMAINS,
    STATE_KEY,
    STOVE_SENSOR_F,
    FireplaceSession,
    circulation_next,
    signal_domain,
    signal_reading,
)
from .rooms import fire_room, stored_rooms
from .temperature import display_temp, read_sensor_state_f, unit_key_from_attr
from .time_utils import seconds_since
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

# Issue #1545: zones that share one fireplace signal send one turn-off and one notice (hass.data, keyed by entity, why).
_TURN_OFF_KEY = "climate_advisor_fireplace_turn_off"
_TURN_OFF_DEDUPE_S = 600.0

# Issue #1545: the fireplace notices, spelled out so the catalog check sees every key in use.
_NOTIFY_KEYS: dict[str, str] = {
    "ceiling": "notify.fireplace_ceiling",
    "margin": "notify.fireplace_margin",
    "rising": "notify.fireplace_rising",
    "extreme": "notify.fireplace_extreme",
    "stove_sensor": "notify.fireplace_stove_sensor",
    "signal_lost": "notify.fireplace_signal_lost",
    "auto_off": "notify.fireplace_auto_off",
    "away_off": "notify.fireplace_away_off",
}


class FireplaceLive(ZonePart):
    """One zone's fireplace: follows the signal, step by step, and mirrors the lockout into the engine."""

    state_key = STATE_KEY

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self._session = FireplaceSession()  # saved under STATE_KEY; mirrored into the engine
        self._handoff = BlowerHandoff()  # whose blower it is, and the blower-off still owed
        self._circ_refused_at: datetime | None = None
        self._cancels: list[Callable[[], None]] = []

    # ---- what the rest of Climate Advisor asks ----

    @property
    def burning(self) -> bool:
        return self._session.active

    @property
    def burning_or_fading(self) -> bool:
        """The fire burns, or its after-heat (the learning tail) is not over yet."""
        return self._session.active or self._session.off_at is not None

    @property
    def circulating(self) -> bool:
        """Climate Advisor runs the blower now to spread the fire's heat."""
        return self._session.blower_on

    def masks_learning(self, now: datetime) -> bool:
        """True while the fire burns or its learning tail runs (the room back within about 1 °F of the main sensor,
        or ``TAIL_FIXED_S`` without a room reading). The room is the fireplace room (Issue #1920, ``_fire_room``) when
        the zone has one, else the Fireplace Room Sensor. Never raises."""
        if not self.burning_or_fading:
            return False
        tail_entity = self._tail_entity()  # Issue #1920: the fireplace room's own sensor when it has one
        has_room = tail_entity is not None
        return self._session.masks_learning(
            now,
            room_f=self._sensor_f(tail_entity) if has_room else None,
            main_f=self._main_f() if has_room else None,
            has_room_sensor=has_room,
        )

    def excluded_room_id(self, now: datetime | None = None) -> str | None:
        """Issue #1920: the fireplace room's id while it is left out of room steering and blower balancing, else None.

        Left out while the fire burns and for the after-heat that follows: until the room is back within about 1 °F of
        the main sensor, at most 6 hours (the learning tail, ``FireplaceSession.masks_learning``, one rule for both).
        Never raises."""
        try:
            room = self._fire_room()
            if room is None or not self.masks_learning(now or dt_util.now()):
                return None
            return str(room.get("id"))
        except Exception:  # noqa: BLE001 - a lookup failure leaves every room in
            _LOGGER.debug("fireplace room lookup failed", exc_info=True)
            return None

    def hold_in_force(self) -> bool | None:
        """Issue #1545: whether the fireplace hold is on now, for the comfort-kept promise (None: no engine)."""
        held = getattr(getattr(self.host, "engine", None), "fireplace_hold_active", None)
        if not callable(held):
            return None
        return held() is True

    def status(self) -> dict[str, Any] | None:
        """The Status / API / diagnostics / AI view of the fireplace, None when the zone has none configured.

        Temperatures (``held``, ``room``) are in the zone's display unit (``unit``), like the other status fields.
        ``room`` is the room's temperature, never a stove's (Issue #2072). ``heat_alerts_read``: ``room`` or ``main``.
        """
        entity = self._entity()
        session = self._session
        if entity is None and not self.burning_or_fading:
            return None
        unit = self.host.config.get("temp_unit", "fahrenheit")
        held_f = self._held_f()
        has_room, room_f = self._heat_notice_room()
        return {
            "entity": entity,
            "on": session.active,
            "since": session.on_since.isoformat() if session.on_since else None,
            "hold": self.host.engine.fireplace_hold_active() is True,
            "held": display_temp(held_f, unit) if held_f is not None else None,
            "unit": unit,
            "whf": self._has_whf(),
            "circulating": session.blower_on,
            "blower_option": self._blower_enabled(),  # Issue #1882
            "heat_hold_option": self._heat_hold_enabled(),  # Issue #1892
            "home": self.host.occupancy_mode not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION),
            "blower_left_to_occupant": session.blower_declined,
            "learning_masked": self.burning_or_fading,
            "tail_from": session.off_at.isoformat() if session.off_at else None,
            "signal_unavailable": session.signal_lost_since is not None,
            "room": display_temp(room_f, unit) if room_f is not None else None,
            "room_sensor_on_stove": self._room_sensor_on_stove(),
            "heat_alerts_read": "room" if has_room else "main",
        }

    def hold_payload(self, hold: CurrentHold) -> dict[str, Any]:
        """The ``current_hold`` field while the fireplace hold applies (Issue #1545), display unit."""
        unit = self.host.config.get("temp_unit", "fahrenheit")
        _lang = i18n.hass_language(getattr(self.host, "hass", None))
        _text_msg = hold_sentence_msg(hold, unit)
        on_since = self._session.on_since
        return {
            "kind": "fireplace",
            "mode": "heat",
            "heat": display_temp(hold.band.floor, unit),
            "cool": display_temp(hold.band.ceiling, unit),
            "since": on_since.isoformat() if on_since else None,
            "text": i18n.render(_text_msg, _lang) if _text_msg is not None else None,
            "text_msg": _text_msg.to_wire() if _text_msg is not None else None,
        }

    def chart_band(self, band: list[dict], now: datetime) -> list[dict]:
        """While the fireplace hold applies, the hour in force now is drawn as the hold (Issue #1545), DISPLAY ONLY.

        Only the current hour: how long the fire burns is unknown, so later hours keep the schedule band they return
        to when it ends. The band schedule itself (prediction, comfort score, chart_log ``lower``/``upper``) is
        unchanged.
        """
        ae = getattr(self.host, "engine", None)
        if not band or ae is None or ae.fireplace_hold_active() is not True:
            return band
        c = getattr(self.host, "classification", None)
        if c is None:
            return band
        try:
            fire = self.host.decide_sync(ae._resolved_comfort_band, c)  # the fire hold (the engine's decision band)
            now_ts = self.host.chart_entry_at(band, now).get("ts")
            return [
                {**e, "lower": round(fire.floor, 1), "upper": round(fire.ceiling, 1)} if e.get("ts") == now_ts else e
                for e in band
            ]
        except Exception:  # noqa: BLE001 - a display layer must never break the chart
            _LOGGER.debug("chart fireplace band unavailable", exc_info=True)
            return band

    # ---- life cycle ----

    def load(self, state: Mapping[str, Any]) -> None:
        """Nothing here: the fireplace is restored later, by ``restore_session``.

        Restoring it reads the room sensors and mirrors the lockout into the engine, so it keeps its place in
        ``async_restore_state``: after observe-only and the thermal learning pause. Without a saved state it is not
        restored at all."""

    def restore_session(self, state: Mapping[str, Any]) -> None:
        """Take over the saved session. Called by ``async_restore_state`` at its own place, see ``load``."""
        self._session = FireplaceSession.from_state(state.get(STATE_KEY))
        self._handoff = BlowerHandoff.restored()
        if self._entity() is None:
            self._reset()  # the fireplace was removed from the options: nothing else to restore
        elif self._session.blower_on and not self._blower_enabled():
            # Issue #1882: the blower option was turned off while Home Assistant was down (or before the restart):
            # the restored circulation is released, its blower-off is sent by the first step (retried until
            # it is sent).
            self._session.blower_on = False
            self._session.blower_off_pending = True
            _LOGGER.info("Fireplace blower option is off: the restored circulation is released (blower-off sent next)")
        self._push_engine()
        if self.burning_or_fading:
            _LOGGER.info(
                "Fireplace session restored: active=%s tail_from=%s blower=%s (state saved %s)",
                self._session.active,
                self._session.off_at,
                self._session.blower_on,
                state.get("last_saved"),
            )

    def to_state(self) -> dict[str, Any]:
        return self._session.to_state()

    def _reset(self) -> None:
        """Forget the fireplace session (the signal was removed from the options), keeping one thing: a blower that
        Climate Advisor's circulation left on (or could not yet turn off) still gets its off command, retried on the
        tick until it is sent or the blower reads off."""
        old = self._session
        fresh = FireplaceSession()
        fresh.blower_off_pending = old.blower_on or old.blower_off_pending
        self._session = fresh
        if fresh.blower_off_pending:
            _LOGGER.info("Fireplace removed from the options while circulating: the blower-off is sent next")

    async def async_start(self) -> None:
        """Listen to the signal and the room sensor (Issue #1545). None configured: nothing subscribed."""
        entities = [e for e in (self._entity(), self._room_entity()) if e]
        if not entities:
            if self._session.active or self._session.blower_on:
                self._reset()  # the fireplace was removed from the options
                self._push_engine()
            if not self._session.blower_off_pending:
                return
        # The thermostat too: a blower-off still owed is sent as soon as the thermostat loads (it is ignored otherwise).
        # Issue #1546: the forced-air thermostat, which may be the zone's second one.
        climate = self.host.config.get("climate_entity")
        if climate:
            entities.append(str(climate))
        blower = self.host.engine.fireplace_forced_air_thermostat()
        if isinstance(blower, str) and blower not in entities:
            entities.append(blower)
        self._cancels.append(
            async_track_state_change_event(self.host.hass, entities, self.host.scoped(self._async_changed))
        )

        @callback
        def _initial_read(_now: Any) -> None:
            # the live signal read once setup is done (a fire lit while Home Assistant was down; the restored session
            # already holds the lockout it had)
            self.host.spawn(self._async_update("setup"))

        self._cancels.append(self.host.call_later(1, self.host.scoped_sync(_initial_read)))

    def stop(self) -> None:
        for cancel in self._cancels:
            cancel()
        self._cancels.clear()

    def tick(self) -> None:
        """The zone's 5-minute sample: the notices, the blower, the tail and the six-hour rule go on without an
        event."""
        if self._entity() or self.burning_or_fading or self._session.blower_off_pending:
            self.host.spawn(self._async_update("tick"))

    # ---- settings saved without a reload ----
    #
    # Applied by ``_async_apply_schedule_times`` after the heat source, the "When away" choice and the linked zones, not
    # by ``apply_setting`` before them: a mid-fire re-plan writes the band, so it needs the rest of the save in force.

    def apply_blower_circulation(self, raw: Any) -> bool:
        """Make a changed fireplace blower option take effect at once (Issue #1882, no reload); False when unchanged.

        Off during a fire: the next fireplace step (run now) stops the blower Climate Advisor started for the fire and
        leaves one the occupant runs alone. On during a fire: the step may start circulation when the gap allows (the
        blower dwell still applies). Every other fireplace rule is untouched. Never raises.
        """
        new = raw is not False
        before = self._blower_enabled()
        if new == before:
            return False
        config = getattr(self.host, "config", None)
        if not isinstance(config, dict):
            return False
        config[CONF_FIREPLACE_BLOWER_CIRCULATION] = new
        session = self._session
        _LOGGER.info(
            "Fireplace blower option changed %s -> %s (zone=%s, fire=%s, blower=%s)",
            "on" if before else "off",
            "on" if new else "off",
            self.host.log_id,
            "on" if session.active else "off",
            "Climate Advisor's" if session.blower_on else ("occupant's" if session.blower_declined else "idle"),
        )
        if session.active or session.blower_on:
            self.host.spawn(self._async_update("setting"))
        self.host.update_entities()
        return True

    def apply_heat_hold(self, raw: Any) -> bool:
        """Make a changed heat-hold option take effect at once (Issue #1892, no reload); False when unchanged.

        The engine reads the option live from the shared config (``fireplace_heat_hold_enabled``). During a fire the
        band is re-planned now (``_reapply``): switched on, heating is held at the Away floor; switched off,
        heating returns to the normal comfort floor (cooling still waits). No fire: nothing is written now; the option
        applies at the next fire. Every other fireplace rule is untouched. Never raises.
        """
        new = raw is True
        before = self._heat_hold_enabled()
        if new == before:
            return False
        config = getattr(self.host, "config", None)
        if not isinstance(config, dict):
            return False
        config[CONF_FIREPLACE_HEAT_HOLD] = new
        session = self._session
        _LOGGER.info(
            "Fireplace heat-hold option changed %s -> %s (zone=%s, fire=%s, occupancy=%s)",
            "on" if before else "off",
            "on" if new else "off",
            self.host.log_id,
            "on" if session.active else "off",
            getattr(self.host, "occupancy_mode", None),
        )
        if session.active:
            self.host.spawn(self._async_heat_hold_replan())
        self.host.update_entities()
        return True

    async def _async_heat_hold_replan(self) -> None:
        """Write the band now after the heat-hold option changed mid-fire (Issue #1892), then refresh so Status, Next
        Action and the other surfaces show (or drop) the hold at once. Never raises."""
        try:
            await self._reapply()
        except Exception:  # noqa: BLE001 - a setting change must never break the update listener
            _LOGGER.warning("Fireplace heat-hold re-plan failed", exc_info=True)
        self.host.spawn(self.host.request_refresh())

    # ---- everyone left ----

    async def everyone_left(self) -> None:
        """Everyone left while a switch / input_boolean fireplace is on: turn it off (the option, on by default)."""
        try:
            if not self._session.active or not bool(
                self.host.config.get(CONF_FIREPLACE_OFF_WHEN_AWAY, DEFAULT_FIREPLACE_OFF_WHEN_AWAY)
            ):
                return
            if self._read_signal() is not True:
                return  # only a fireplace that reads on now
            await self._turn_off("away_off")
        except Exception:  # noqa: BLE001 - must never break the occupancy handler
            _LOGGER.warning("Fireplace turn-off on leaving failed", exc_info=True)

    # ---- settings and sensors ----

    def _config(self) -> Mapping[str, Any]:
        """The zone's config, or an empty one for a coordinator built without ``__init__`` (tests, partial stubs)."""
        config = getattr(self.host, "config", None)
        return config if isinstance(config, Mapping) else {}

    def _entity(self) -> str | None:
        entity = self._config().get(CONF_FIREPLACE_ENTITY)
        return entity if isinstance(entity, str) and entity else None

    def _room_entity(self) -> str | None:
        entity = self._config().get(CONF_FIREPLACE_ROOM_SENSOR)
        return entity if isinstance(entity, str) and entity else None

    def _blower_enabled(self) -> bool:
        """The zone's "run the furnace blower to spread the fire's heat" option (Issue #1882; on by default, so an entry
        from before the option circulates as before). Only a stored False turns it off."""
        return self._config().get(CONF_FIREPLACE_BLOWER_CIRCULATION, DEFAULT_FIREPLACE_BLOWER_CIRCULATION) is not False

    def _heat_hold_enabled(self) -> bool:
        """The zone's "hold heating at Away while the fire burns" option (Issue #1892; off by default, existing zones
        included). Only a stored True turns it on."""
        return self._config().get(CONF_FIREPLACE_HEAT_HOLD, DEFAULT_FIREPLACE_HEAT_HOLD) is True

    def _has_whf(self) -> bool:
        return self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH)

    def _fire_room(self) -> Mapping[str, Any] | None:
        """Issue #1920: the room the fireplace is in (the room marked "Has the fireplace", else the room whose sensor is
        the Fireplace Room Sensor), or None."""
        return fire_room(stored_rooms(self._config()), self._room_entity())

    def _tail_entity(self) -> str | None:
        """The sensor the fire's after-heat is judged on: the fireplace room's own sensor (Issue #1920), else the
        Fireplace Room Sensor. Unchanged for a zone with no room marked: its fire room is the Fireplace Room
        Sensor's."""
        room = self._fire_room()
        sensor = room.get("sensor") if room is not None else None
        if isinstance(sensor, str) and sensor:
            return sensor
        return self._room_entity()

    def _read_signal(self) -> bool | None:
        """The signal now: True / False, None when it is missing or unavailable."""
        entity = self._entity()
        if entity is None or signal_domain(entity) is None:
            return None
        st = self.host.hass.states.get(entity)
        return signal_reading(st.state if st is not None else None)

    def _room_f(self) -> float | None:
        """The fireplace-room sensor in internal °F, None when unset or unreadable."""
        return self._sensor_f(self._room_entity())

    def _sensor_f(self, entity: str | None) -> float | None:
        """A fireplace sensor's reading in internal °F, None when unset or unreadable."""
        if entity is None:
            return None
        st = self.host.hass.states.get(entity)
        if st is None:
            return None
        # the sensor's own unit when it reports one, else the zone's
        unit = unit_key_from_attr(st.attributes.get("unit_of_measurement")) or self.host.config.get(
            "temp_unit", "fahrenheit"
        )
        value, _reason = read_sensor_state_f(st, unit)
        return value

    def _room_sensor_on_stove(self) -> bool:
        """The Fireplace Room Sensor chosen now is on the stove, not in the room (Issue #1897): remembered from a fire,
        or it reads like a stove now (Issue #2072: only a burning fire is remembered, the signal can be off)."""
        entity = self._room_entity()
        if entity is None:
            return False
        room_f = self._room_f()
        return self._session.stove_sensor == entity or (room_f is not None and room_f >= STOVE_SENSOR_F)

    def _heat_notice_room(self) -> tuple[bool, float | None]:
        """Whether the heat notices read a sensor in the fireplace room, and its reading; False: the main sensor.

        The Fireplace Room Sensor, or while that one is on the stove (Issue #1897) the fireplace room's own sensor
        (Rooms) when it has another one that does not read like a stove. The status reads it too (Issue #2072)."""
        entity = self._room_entity()
        if not self._room_sensor_on_stove():
            return entity is not None, self._sensor_f(entity)
        other = self._tail_entity()
        room_f = self._sensor_f(other) if other != entity else None
        return (True, room_f) if room_f is not None and room_f < STOVE_SENSOR_F else (False, None)

    def _main_f(self) -> float | None:
        """The zone's main sensor (the always-primary reading, never the bedroom swap) in internal °F."""
        try:
            return self.host.main_sensor_f()
        except Exception:  # noqa: BLE001 - an unreadable sensor reads as no reading
            return None

    def _held_f(self) -> float | None:
        """The heating floor the fireplace hold keeps now (internal degF), None when no hold applies (nobody home).

        Read from the decision band itself (``AutomationEngine._resolved_comfort_band``, which applies the fire hold),
        never from the display resolver ``current_hold`` (Issue #1404 rule)."""
        c = getattr(self.host, "classification", None)
        ae = getattr(self.host, "engine", None)
        if c is None or ae is None:
            return None
        try:
            if ae.fireplace_hold_active() is not True:
                return None
            band = self.host.decide_sync(ae._resolved_comfort_band, c)
        except Exception:  # noqa: BLE001 - a surface value, never fatal
            return None
        return float(band.floor) if isinstance(band, ComfortBand) else None

    def _ceiling_f(self, now: datetime) -> float | None:
        """The ceiling the heat notices count from: the zone's own band, as it would be without the fire."""
        try:
            c = self.host.classification
            if c is not None:
                return float(
                    resolve_active_band(c, self.host.config, occupancy_mode=self.host.occupancy_mode, now=now).ceiling
                )
            return float(comfort_setting(self.host.config, "comfort_cool"))
        except Exception:  # noqa: BLE001 - no ceiling: only the extreme alert runs
            return None

    # ---- one step ----

    def _push_engine(self) -> None:
        """Mirror the session into the engine (the lockout, Climate Advisor's blower circulation, and the fireplace room
        left out of room steering, Issue #1920)."""
        engine = getattr(self.host, "engine", None)
        if engine is not None:
            engine.set_fireplace_state(lock=self._session.active, circulating=self._session.blower_on)
            setter = getattr(getattr(engine, "steering", None), "set_fire_room_excluded", None)
            if callable(setter):
                setter(self.excluded_room_id())

    async def _async_changed(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        if entity_id == self._entity():
            trigger = "signal"
        elif entity_id == self._room_entity():
            trigger = "room"
        elif self._session.blower_off_pending:
            trigger = "thermostat"
        else:
            if self._session.blower_on:
                self._handoff.taken_over(self._blower_live_on(), dt_util.now())  # only noted; the tick acts on it
            return  # a thermostat update with no blower-off owed
        await self._async_update(trigger)

    async def _async_update(self, trigger: str) -> None:
        """One fireplace step: the signal, the six-hour helper rule, the heat notices, the blower. Never raises."""
        try:
            await self._step(trigger)
        except Exception:  # noqa: BLE001 - the fireplace must never break a listener or the tick
            _LOGGER.warning("Fireplace step failed (trigger=%s)", trigger, exc_info=True)

    async def _step(self, trigger: str) -> None:
        now = dt_util.now()
        session = self._session
        entity = self._entity()
        changed = False
        if session.blower_off_pending:
            changed = await self._retry_blower_off(now)
        if entity is None:
            if session.active or session.blower_on:
                if session.blower_on:
                    await self._set_blower(False, now)
                session.stop(now)
                changed = True
        else:
            outcome = session.note_signal(self._read_signal(), now)
            if outcome is not None:
                changed = True
                _LOGGER.info("Fireplace signal %s (zone=%s, trigger=%s)", outcome, self.host.log_id, trigger)
            if outcome == "started":
                await self._started(now)
            elif outcome == "ended":
                await self._ended(now)
            if session.signal_lost_due(now):
                session.signal_lost_notified = True
                session.signal_lost_said_at = now
                changed = True
                if self._claim_shared(entity, "signal_lost"):  # one notice for zones sharing the signal
                    # Issue #1892: the Away-temperature clause only while the heat-hold option is on
                    locked = ("yes" if self._heat_hold_enabled() else "burning") if session.active else "no"
                    await self._tell("signal_lost", entity=entity, locked=locked)
            if session.auto_off_due(signal_domain(entity), now):
                session.auto_off_sent = True
                changed = True
                await self._turn_off("auto_off")
        if session.active:
            changed = await self._alerts(now) or changed
            changed = await self._blower_step(now) or changed
        elif session.blower_on:
            changed = await self._set_blower(False, now) or changed
        self._push_engine()
        if changed:
            self.host.spawn(self.host.save_state())
            self.host.update_entities()

    async def _started(self, now: datetime) -> None:
        self._push_engine()
        stopped = bool(await self.host.decide(self.host.engine.fan_owner.stop_for_fireplace))
        self.host.close_learning_windows("fireplace on")
        self.host.add_chart_row()
        self.host.emit_event(
            "fireplace_on",
            {
                "zone": self.host.title,
                "fan_stopped": stopped,
                "since": now.isoformat(),
                "held_f": self._held_f(),
                "home": self.host.occupancy_mode not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION),  # Issue #1892
                "whf": self._has_whf(),
            },
        )
        await self._reapply()

    async def _ended(self, now: datetime) -> None:
        if self._session.blower_on:
            await self._set_blower(False, now)
        self._push_engine()
        self.host.add_chart_row()
        self.host.emit_event("fireplace_off", {"zone": self.host.title})
        await self._reapply()

    async def _reapply(self) -> None:
        """Write the band now (the fire hold starts or ends). During startup the coalesced first write does it."""
        if self.host.settling or self.host.classification is None:
            return
        await self.host.apply_band()

    # ---- notices and the turn-off ----

    async def _alerts(self, now: datetime) -> bool:
        """The heat notices, from the fireplace-room sensor when set, else the main sensor.

        Issue #1897: a room sensor that reads like a stove is said once and no longer used for the notices; the
        fireplace room's own sensor (Rooms) is read instead when it has one, else the main sensor."""
        session = self._session
        unit = self.host.config.get("temp_unit", "fahrenheit")
        entity = self._room_entity()
        temp_f = self._room_f()
        found = session.note_room_sensor(entity, temp_f)
        if found and temp_f is not None:
            _LOGGER.info(
                "Fireplace room sensor reads %.1fF, so it is on the stove: zone=%s; heat notices read another sensor",
                temp_f,
                self.host.log_id,
            )
            await self._tell("stove_sensor", entity=entity, temp=i18n.Temp(temp_f, unit))
        has_room, temp_f = self._heat_notice_room()
        if not has_room:
            temp_f = self._main_f()
        ceiling_f = self._ceiling_f(now)
        due = session.step_alerts(temp_f, ceiling_f, unit=unit, now=now)
        if temp_f is None:
            return found or bool(due)
        for kind in due:
            _LOGGER.info(
                "Fireplace heat notice %s: zone=%s reading=%.1fF ceiling=%s source=%s",
                kind,
                self.host.log_id,
                temp_f,
                f"{ceiling_f:.1f}F" if ceiling_f is not None else "none",
                "room" if has_room else "main",
            )
            await self._tell(
                kind,
                temp=i18n.Temp(temp_f, unit),
                ceiling=i18n.Temp(ceiling_f, unit) if ceiling_f is not None else i18n.Temp(temp_f, unit),
                where="room" if has_room else "house",
                # Issue #1892: the ceiling notice says "Heating stays at the Away temperature" only while the hold is
                # in force
                **(
                    {"hold": "yes" if self.host.engine.fireplace_hold_active() is True else "no"}
                    if kind == "ceiling"
                    else {}
                ),
            )
        return found or bool(due)

    async def _tell(self, kind: str, **params: Any) -> None:
        title_key = "notify.title.fireplace_extreme" if kind == ALERT_EXTREME else "notify.title.fireplace"
        message = i18n.Msg(_NOTIFY_KEYS[kind], zone=self.host.title, **params)
        title = i18n.Msg(title_key, zone=self.host.title)
        source = self._entity()
        if kind in ALERT_KINDS:  # Issue #1897: the heat notices have their own switch, under the fireplace one
            await self.host.engine._notify(message, title, "fireplace_heat", observe_only_ok=True, log_trigger=source)
        else:
            await self.host.engine._notify(message, title, "fireplace", observe_only_ok=True, log_trigger=source)

    def _claim_shared(self, entity: str, what: str, *, claim: bool = True) -> bool:
        """Zones sharing one fireplace signal: the first zone acts on ``what`` (a turn-off, the signal-lost notice) and
        the others stand aside for ``_TURN_OFF_DEDUPE_S``. True when this zone acts. ``claim`` False: only
        check (the zone acts without taking the claim from the others)."""
        shared: dict[tuple[str, str], datetime] = self.host.hass.data.setdefault(_TURN_OFF_KEY, {})
        now = dt_util.now()
        done_at = shared.get((entity, what))
        if isinstance(done_at, datetime) and 0 <= seconds_since(done_at, now=now) < _TURN_OFF_DEDUPE_S:
            _LOGGER.info("Fireplace %s: zone=%s already handled by another zone", what, self.host.log_id)
            return False
        if claim:
            shared[(entity, what)] = now
        return True

    async def _turn_off(self, why: str) -> bool:
        """Turn a switch / input_boolean fireplace off (the six-hour helper rule, everyone left) and say so.

        Climate Advisor only ever turns a fireplace OFF (HA-BOUNDARY-EXCEPTIONS). Observe-only: nothing is sent and
        the notice says the fireplace is still on. True when the command was sent.
        """
        entity = self._entity()
        domain = signal_domain(entity)
        if entity is None or domain not in CONTROLLABLE_DOMAINS:
            return False
        if self.host.refuse_if_shut_down("turn the fireplace off"):
            return False
        from .zone_registry import fireplace_signal_is_control_entity  # noqa: PLC0415

        if fireplace_signal_is_control_entity(self.host.hass, entity, self.host.config, self.host.entry_id):
            # an older entry can hold the overlap the Sensors step now refuses: never switch off a fan, an occupancy
            # toggle or a thermostat as if it were the fireplace
            _LOGGER.warning(
                "Fireplace turn-off (%s) refused: zone=%s entity=%s is also a fan, occupancy toggle or thermostat of"
                " a Climate Advisor zone; pick a separate fireplace signal",
                why,
                self.host.log_id,
                entity,
            )
            return False
        observing = self.host.engine.dry_run is True
        # Zones sharing one signal: only a zone that will send claims the turn-off (an observe-only zone that went
        # first would otherwise stop a live zone from sending it); an observe-only zone stands aside once it is done.
        if not self._claim_shared(entity, why, claim=not observing):
            return False
        _LOGGER.info(
            "Fireplace turn-off (%s): zone=%s entity=%s%s",
            why,
            self.host.log_id,
            entity,
            " skipped (observe only)" if observing else "",
        )
        if not observing:
            # sent directly (not through the engine's thermostat / fan sender: this is neither, and must not be
            # journaled as a fan command)
            await self.host.hass.services.async_call(str(domain), "turn_off", {"entity_id": entity}, blocking=False)
        self.host.emit_event("fireplace_turned_off", {"zone": self.host.title, "why": why, "sent": not observing})
        await self._tell(why, entity=entity, sent="yes" if not observing else "no")
        return not observing

    # ---- the blower ----

    def _circulation_possible(self) -> bool:
        """Blower circulation needs the option on (Issue #1882), a fireplace-room sensor and a forced-air thermostat
        (Issue #1545): the main one, or the zone's second thermostat when that one is the forced-air system (#1546)."""
        if not self._blower_enabled():
            return False
        if self._room_entity() is None:
            return False
        return self.host.engine.fireplace_forced_air_thermostat() is not None

    def _blower_live_on(self) -> bool | None:
        """Whether the forced-air thermostat's blower runs now, by its attributes (None: no thermostat state or
        unavailable). Issue #1546: the thermostat the circulation commands, whichever source is in use."""
        cs = self.host.hass.states.get(self.host.engine._fireplace_blower_thermostat())
        if cs is None or cs.state in ("unavailable", "unknown"):
            return None  # a thermostat dropping out is not the occupant changing the blower
        return is_thermostat_fan_physically_active(
            str(cs.attributes.get("fan_mode") or ""),
            str(cs.attributes.get("hvac_action") or ""),
            self.host.engine._fan_profile(),
        )

    async def _blower_step(self, now: datetime) -> bool:
        """Blower circulation while the fire burns (forced air + a room sensor): on while the fire room is
        ``CIRC_START_GAP_F`` above the main sensor, off at ``CIRC_STOP_GAP_F``. The occupant changing the blower during
        a fire hands it to them until the fire ends."""
        session = self._session
        if not self._circulation_possible():
            if not session.blower_on:
                return False  # never started, or the occupant's own blower (declined): left alone
            if not self._blower_enabled():
                _LOGGER.info("Fireplace circulation: the blower option is off; stopping Climate Advisor's blower")
            return await self._set_blower(False, now)
        if session.blower_declined or session.blower_off_pending:
            return False  # theirs; or Climate Advisor's own off is still to be sent (retried first, every step)
        live = self._blower_live_on()
        settled = session.blower_changed_at is None or seconds_since(session.blower_changed_at, now=now) >= ECHO_S
        self._handoff.taken_over(live, now)  # notes the first reading of the blower running
        # until then "not running" is the reading from before Climate Advisor's own command
        settled = settled and (self._handoff.seen_on or not session.blower_on)
        if live is not None and settled and live != session.blower_on:
            # the occupant (or the thermostat's own schedule) changed the blower: theirs until the fire ends
            session.blower_declined = True
            session.set_blower(False, now)
            _LOGGER.info(
                "Fireplace circulation: the blower was changed outside Climate Advisor (now %s); left to the occupant",
                "on" if live else "off",
            )
            self.host.emit_event("fireplace_circulation_released", {"zone": self.host.title})
            return True
        room_f, main_f = self._room_f(), self._main_f()
        gap = room_f - main_f if room_f is not None and main_f is not None else None
        want = circulation_next(session.blower_on, gap, now=now, changed_at=session.blower_changed_at)
        if want == session.blower_on:
            return False
        if want and self._circ_refused_at is not None and seconds_since(self._circ_refused_at, now=now) < 1800:
            return False  # refused recently (no usable fan mode, observe only): retried every 30 minutes
        return await self._set_blower(want, now, gap=gap)

    async def _retry_blower_off(self, now: datetime) -> bool:
        """The blower-off Climate Advisor's circulation owes, until the thermostat confirms it (``BlowerHandoff``).
        True when anything changed."""
        session = self._session
        off = self.host.engine.fireplace_blower_reads_off()  # None: the thermostat is not loaded yet, asked again later
        step = self._handoff.off_step(None if off is None else not off, now)
        if step is OffStep.WAIT:
            return False
        if step is OffStep.SEND:
            if not await self.host.decide(self.host.engine.command_fireplace_circulation, False, retry=True):
                return False
            self._handoff.off_sent(now)
            _LOGGER.info("Fireplace circulation: the owed blower-off is sent (time %d)", self._handoff.sends)
            if self._handoff.sends == 1:
                self.host.emit_event("fireplace_circulation_stopped", {"zone": self.host.title, "gap_f": None})
            return True
        session.blower_off_pending = False
        if step is OffStep.DONE:
            _LOGGER.info("Fireplace circulation: the blower-off has settled")
            return True
        _LOGGER.warning(
            "Fireplace circulation: the thermostat still reads its fan on after %d blower-offs; left as it is",
            self._handoff.sends,
        )
        self.host.emit_event(
            "fireplace_circulation_stopped", {"zone": self.host.title, "gap_f": None, "why": "off_unconfirmed"}
        )
        return True

    async def _set_blower(self, on: bool, now: datetime, *, gap: float | None = None) -> bool:
        session = self._session
        sent = bool(await self.host.decide(self.host.engine.command_fireplace_circulation, on))
        if on and not sent:
            self._circ_refused_at = now
            return False
        self._circ_refused_at = None
        session.set_blower(on, now)
        self._push_engine()
        if on:
            self._handoff = BlowerHandoff(started=now)
            self._handoff.taken_over(self._blower_live_on(), now)  # a thermostat that reports at once
        else:
            # Owed until the thermostat confirms it; also when it could not be sent (the thermostat is not loaded yet,
            # offers no usable fan mode, or observe-only): every step looks again.
            session.blower_off_pending = True
            if not sent:
                _LOGGER.info("Fireplace circulation ended; the blower-off could not be sent yet and is retried")
                return True
            self._handoff.off_sent(now)
        _payload = {"zone": self.host.title, "gap_f": round(gap, 1) if gap is not None else None}
        if on:
            self.host.emit_event("fireplace_circulation_started", _payload)
        else:
            self.host.emit_event("fireplace_circulation_stopped", _payload)
        return True
