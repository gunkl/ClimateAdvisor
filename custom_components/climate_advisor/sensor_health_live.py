"""What the zone's sensors and entities are doing (Issues #805, #1032, #1033, #1230, #1455, #1709), in the running zone.

Occupant view: when a sensor stops answering, comes back, or Climate Advisor reads the room, the outdoors or the
humidity from another one, the Activity log and the log say so once. A configured entity that is missing or
unavailable is also a notification, at most one a day while it lasts.

Choosing the reading itself stays with the coordinator (``_get_indoor_temp_with_provenance``, ``_get_outdoor_temp``,
``_read_dew_point``): it tells this part which source it used. The pure halves are ``entity_health`` (which entities are
watched and what a missing one means) and ``learning_health`` (what thermal learning kept and skipped).
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.util import dt as dt_util

from . import i18n, learning_health
from .automation import _in_sleep_window, sleep_sensor_counts
from .const import COMPANION_CONSISTENCY_F
from .entity_health import (
    THERMOSTAT_CONFIG_KEY,
    EntityHealthIssue,
    entity_health_consequence_msg,
    run_entity_health_sweep,
)
from .humidity_facts import DewPoint, fmt_dp_log
from .humidity_sources import ROLE_INDOOR_DAY, ROLE_INDOOR_SLEEP, ROLE_OUTDOOR, read_humidity_source
from .indoor_temp import IndoorTempReading, read_indoor_sensors_f
from .record_text import msg_text
from .temperature import next_fallback_episode, reminder_due
from .time_utils import seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

# Issue #805: how often to re-notify about an entity that is still missing/unavailable
# after the initial ok->missing transition notification. Long enough to never feel like
# spam (one message per day, not per 30-min cycle — the original bug's failure mode),
# short enough that a problem discovered "yesterday" surfaces again "today" if truly
# still unresolved rather than being silently forgotten after a single missed alert.
ENTITY_HEALTH_REMINDER_SECONDS: float = 24 * 60 * 60

# Issue #1455: what each humidity role is called in its source-change line and Activity row.
_HUMIDITY_ROLE_SUBJECT: Final[dict[str, str]] = {
    ROLE_INDOOR_DAY: "status.humidity_subject.indoor_day",
    ROLE_INDOOR_SLEEP: "status.humidity_subject.indoor_sleep",
    ROLE_OUTDOOR: "status.humidity_subject.outdoor",
}
# Issue #1341: source role / kind / reason codes -> catalog keys (log and Activity text; the logs render English).
_SOURCE_ROLE_KEYS: Final[dict[str, str]] = {
    "sleep_sensor": "status.source_role.sleep_sensor",
    "finer_sensor": "status.sensor_role.finer_sensor",
    "thermostat": "status.sensor_role.thermostat",
    "dedicated_sensor": "status.source_role.dedicated_sensor",
}
_COMPANION_REASON_KEYS: Final[dict[str, str]] = {
    "unavailable": "status.indoor_source.reason_unavailable",
    "stale": "status.indoor_source.reason_stale",
    "implausible": "status.indoor_source.reason_implausible",
    "ambiguous": "status.indoor_source.reason_ambiguous",
    "entity_missing": "status.indoor_source.reason_entity_missing",
    "non_numeric": "status.indoor_source.reason_non_numeric",
    "non_finite": "status.indoor_source.reason_non_finite",
    "not_proven": "status.indoor_source.reason_not_proven",
}
_HUMIDITY_KIND_KEYS: Final[dict[str, str]] = {
    "chosen": "status.humidity_kind.chosen",
    "weather_service": "status.humidity_kind.weather_service",
    "thermostat": "status.humidity_kind.thermostat",
    "device_sensor": "status.humidity_kind.device_sensor",
}
# Issue #1659: the sensor-failure reasons the "sleep sensor not usable" line names, each a word in every language.
_SLEEP_REASON_WORDS = {
    "entity_missing": "status.indoor_source.why.entity_missing",
    "implausible": "status.indoor_source.why.implausible",
    "no_reading": "status.indoor_source.why.no_reading",
    "non_finite": "status.indoor_source.why.non_finite",
    "non_numeric": "status.indoor_source.why.non_numeric",
    "not_configured": "status.indoor_source.why.not_configured",
    "stale": "status.indoor_source.why.stale",
    "unavailable": "status.indoor_source.why.unavailable",
}


def _sleep_reason_word(reason: object) -> i18n.Code | str:
    """The ``why`` param of ``status.indoor_source.reason_sleep_unusable``: a catalog word, or the code as text."""
    code = str(reason)
    return i18n.Code(_SLEEP_REASON_WORDS[code]) if code in _SLEEP_REASON_WORDS else code.replace("_", " ")


@dataclasses.dataclass
class _Episode:
    """One sensor's failure: ``reason`` is the live state (it drives the Settings text), ``announced`` what the Activity
    log last reported, so events fire on transitions only."""

    reason: str | None = None
    announced: str | None = None
    since: datetime | None = None


class SensorHealthHost(ZoneHost):
    """What only this part asks of its zone."""

    def known_occupancy(self) -> str | None:
        """The occupancy mode Climate Advisor acts on now, None while it is not known."""
        return self._c._promise_occupancy()

    @property
    def finer_sensors_allowed(self) -> bool:
        """The thermostat's own finer sensor may stand in for its reading (a setting)."""
        return self._c._companion_for_resolver() is not None

    def last_door_reading(self, entity_id: str) -> str | None:
        """What a door or window sensor said before it stopped answering."""
        return self._c._sensor_last_readings().get(entity_id)

    def whole_house_fan_on(self) -> bool:
        """The whole-house fan runs, or Climate Advisor believes that it does."""
        ae = getattr(self._c, "automation_engine", None)
        return bool(
            ae is not None and (self._c._get_fan_physical_state() is True or ae._fan_active or ae._fan_override_active)
        )

    def ventilation_fan_disabled(self) -> bool:
        """No ventilation fan is set up."""
        return self._c._fan_mode_disabled()


class SensorHealthLive(ZonePart):
    """One zone's sensor failures, source changes and entity outages. Event loop only, except the plain reads."""

    host: SensorHealthHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = SensorHealthHost(coordinator)
        self._outdoor = _Episode()  # Issue #1032: the dedicated outdoor sensor
        self._primary = _Episode()  # Issue #1033: the zone's main room reading ...
        self._sleep = _Episode()  # ... and the bedroom sensor in the sleep window
        # The thermostat's finer sensor in use now, and the one-time note that several of them match
        self._companion_in_use: str | None = None
        self._ambiguous_logged = False
        # Issue #1230 R1c / #1455: the source CA last announced per reading ("indoor" temperature, "humidity:<role>"),
        # a key is absent until its first announcement. Event loop only (see _announce_source).
        self._sources_announced: dict[str, str | None] = {}
        self._indoor_role: str | None = None
        self._companions_seen: set[str] = set()
        self._left_sleep_failed = False
        self._announced_recal = False
        # Issue #805: transient (not persisted) entity-health transition tracker, keyed by
        # config_key -> {"status": str, "first_seen": datetime, "last_notified": datetime}.
        # Not persisted across restarts by design — a restart re-evaluates from scratch,
        # which is desirable since a restart is itself the most common way an entity
        # reappears (and is exactly when "still missing" should notify fresh, not wait
        # out a stale reminder window from before the restart).
        self._outages: dict[str, dict[str, Any]] = {}

    # ---- what others ask ----

    @property
    def outdoor_reason(self) -> str | None:
        """Why the outdoor sensor is not used now (None: it is, or none is configured)."""
        return self._outdoor.reason

    @property
    def indoor_reason(self) -> str | None:
        """Why the zone has no main room reading now (None: it has one)."""
        return self._primary.reason

    @property
    def companion_in_use(self) -> str | None:
        """The thermostat's finer sensor that supplies the room temperature now."""
        return self._companion_in_use

    def learning_health(self, *, for_display: bool = False) -> dict[str, Any]:
        """What thermal learning kept and skipped, per kind of observation (``learning_health.build``)."""
        state = self.host.learning._state
        return learning_health.build(
            thermal_observations=getattr(state, "thermal_observations", []),
            rejections=self.host.rejections,
            model_cache=getattr(state, "thermal_model_cache", None),
            config=getattr(self.host, "config", None),
            fan_disabled=for_display and self.host.ventilation_fan_disabled(),
            for_display=for_display,
        )

    # ---- sensor failures ----

    def note_outdoor_sensor(
        self, reason: str | None, entity_id: str | None, source_in_use: str | None, value_f: float | None
    ) -> None:
        """Track sensor-fallback state and announce transitions only (Issue #1032).

        Called on every outdoor read (several times per tick), so the INFO log and the
        Activity Log event fire once per episode: None→reason (fallback), reason A→B, and
        reason→None (recovered). The current reason is always tracked (it drives the Settings
        text), but nothing is announced while the startup coalesce is active — the sensor
        entity may simply not be loaded yet at HA boot.
        """
        episode = self._outdoor
        episode.reason = reason
        if self.host.settling:
            return
        announced = episode.announced
        if reason == announced:
            return
        step = next_fallback_episode(reason, announced, episode.since, dt_util.now())
        if step.kind == "none":
            return
        if step.kind in ("fallback", "changed"):
            _LOGGER.info(
                "Outdoor sensor fallback: reason=%s entity=%s using=%s value_f=%s",
                reason,
                entity_id,
                source_in_use,
                f"{value_f:.1f}" if value_f is not None else "unknown",
            )
            self.host.emit_event(
                "outdoor_sensor_fallback",
                {"reason": reason, "entity": entity_id, "source_in_use": source_in_use, "value_f": value_f},
            )
        else:
            minutes = step.minutes_down
            _LOGGER.info(
                "Outdoor sensor recovered: entity=%s previous_reason=%s minutes_in_fallback=%s value_f=%s",
                entity_id,
                announced,
                minutes,
                f"{value_f:.1f}" if value_f is not None else "unknown",
            )
            self.host.emit_event(
                "outdoor_sensor_recovered",
                {"entity": entity_id, "value_f": value_f, "previous_reason": announced, "minutes_in_fallback": minutes},
            )
        episode.since = step.since
        episode.announced = step.announced

    def refresh(self) -> None:
        """Single event-loop funnel that detects indoor sensor failure episodes (Issue #1033).

        The ONLY caller of ``_note_indoor_sensor`` and therefore the only place the
        indoor sensor unavailable/recovered events originate. Never call this from
        ``_get_indoor_temp*``, ``_emit_event`` (which reads indoor temp), the resolver, the
        engine or ``get_chart_data`` (runs in an executor thread). Event loop only.
        """
        self.host.recalibration.observe()  # Issue #1676: first, so the reading below already reflects it
        reading = self.host.indoor_reading()
        primary_entity = self.host.primary_indoor_entity()
        self._note_indoor_sensor("primary", reading.reason, primary_entity, reading.primary_value)
        self._note_companion(reading)
        self._note_indoor_source(reading)
        sleep_entity = self.host.config.get("sleep_indoor_temp_entity")
        if sleep_entity and sleep_sensor_counts(
            _in_sleep_window(dt_util.now(), self.host.config), self.host.known_occupancy()
        ):
            self._note_indoor_sensor("sleep", reading.sleep_reason, sleep_entity, reading.value)
        else:
            if self._sleep.announced is not None:
                _LOGGER.debug("Indoor sensor episode cleared: role=sleep reason=window_ended_or_unconfigured")
            self._sleep = _Episode()

    def _note_indoor_sensor(self, role: str, reason: str | None, entity_id: str | None, value_f: float | None) -> None:
        """Track one indoor sensor role's failure episode; announce transitions only (Issue #1033).

        The current reason is always tracked (drives the Settings text); nothing is announced
        while the startup coalesce is active. Called only by ``refresh``.
        """
        episode = self._primary if role == "primary" else self._sleep
        episode.reason = reason
        if self.host.settling:
            return
        announced = episode.announced
        step = next_fallback_episode(reason, announced, episode.since, dt_util.now())
        if step.kind == "none":
            return
        if step.kind in ("fallback", "changed"):
            using = "none" if role == "primary" else "primary_sensor"
            _log = _LOGGER.warning if role == "primary" else _LOGGER.info
            _log("Indoor sensor unavailable: role=%s reason=%s entity=%s using=%s", role, reason, entity_id, using)
            self.host.emit_event(
                "indoor_sensor_unavailable",
                {"role": role, "reason": reason, "entity": entity_id, "using": using, "value_f": None},
            )
        else:
            _LOGGER.info(
                "Indoor sensor recovered: role=%s entity=%s previous_reason=%s minutes_down=%s value_f=%s",
                role,
                entity_id,
                announced,
                step.minutes_down,
                f"{value_f:.1f}" if value_f is not None else "unknown",
            )
            self.host.emit_event(
                "indoor_sensor_recovered",
                {
                    "role": role,
                    "entity": entity_id,
                    "value_f": value_f,
                    "previous_reason": announced,
                    "minutes_down": step.minutes_down,
                },
            )
        episode.announced = step.announced
        episode.since = step.since

    # ---- which sensor the room temperature comes from ----

    def _note_companion(self, reading: IndoorTempReading) -> None:
        """Track and announce the thermostat's finer companion sensor entering/leaving use (Issue #1230 R1b).

        Called only by ``refresh`` (event loop). The current state always drives the Settings
        label. It announces nothing about a switch: the one INFO line and Activity entry per real change of the room's
        sensor come from ``_note_indoor_source`` (Issue #1230 R1c). Ambiguity (two candidates both usable) is noted
        once at INFO.
        """
        using, reason = reading.companion_entity, reading.companion_reason
        self._companion_in_use = using
        if reason == "ambiguous" and not self._ambiguous_logged:
            self._ambiguous_logged = True
            _LOGGER.info(
                "Thermostat companion sensor not used: several temperature sensors on the thermostat's device all"
                " match its reading (candidates=%s); keeping the thermostat's own reading",
                ", ".join(self.host.thermostat_device_sensors),
            )

    def source_role(self, entity_id: str, reading: IndoorTempReading) -> str:
        """Code of the role of the sensor CA reads the room from (``sleep_sensor``, ``finer_sensor``, ``thermostat``,
        ``dedicated_sensor``); ``_SOURCE_ROLE_KEYS`` names each in words."""
        if reading.remote_context is not None or entity_id == self.host.config.get("sleep_indoor_temp_entity"):
            return "sleep_sensor"
        if entity_id in self.host.thermostat_device_sensors:
            return "finer_sensor"
        if entity_id == self.host.config.get("climate_entity"):
            return "thermostat"
        return "dedicated_sensor"

    def _source_reason(self, reading: IndoorTempReading, using: str, was_role: str) -> i18n.Msg:
        """Why the room's sensor changed, as a message (Issue #1230 R1c); ``was_role`` is a role code."""
        if reading.recal_entity is not None and using == reading.recal_entity:
            return i18n.Msg("status.indoor_source.reason_recal_started")  # Issue #1676
        if self._announced_recal:
            return i18n.Msg("status.indoor_source.reason_recal_settled")
        if reading.remote_context is not None:
            if self._left_sleep_failed:
                return i18n.Msg("status.indoor_source.reason_sleep_reporting_again")
            return i18n.Msg("status.indoor_source.reason_sleep_started")
        if was_role == "sleep_sensor":
            if reading.sleep_reason:
                return i18n.Msg(
                    "status.indoor_source.reason_sleep_unusable", why=_sleep_reason_word(reading.sleep_reason)
                )
            if _in_sleep_window(dt_util.now(), self.host.config) and not sleep_sensor_counts(
                True, self.host.known_occupancy()
            ):
                return i18n.Msg("status.indoor_source.reason_away_thermostat_only")  # Issue #1826
            return i18n.Msg("status.indoor_source.reason_sleep_ended")
        if using == reading.companion_entity:
            if using in self._companions_seen:
                return i18n.Msg("status.indoor_source.reason_finer_again")
            return i18n.Msg("status.indoor_source.reason_finer_proven")
        if was_role == "finer_sensor":
            if not self.host.finer_sensors_allowed:
                return i18n.Msg("status.indoor_source.reason_setting_off")
            if reading.companion_reason == "inconsistent":
                return i18n.Msg("status.indoor_source.reason_inconsistent", n=COMPANION_CONSISTENCY_F)
            key = _COMPANION_REASON_KEYS.get(
                reading.companion_reason or "", "status.indoor_source.reason_finer_dropped"
            )
            return i18n.Msg(key)
        return i18n.Msg("status.indoor_source.reason_setting_changed")

    def _note_indoor_source(self, reading: IndoorTempReading) -> None:
        """Announce each real change of the sensor CA reads the room from, once (Issue #1230 R1c).

        The single owner of that INFO line and of the ``indoor_source_changed`` Activity entry (the resolver's own
        lines are DEBUG). Called only by ``refresh`` (event loop). Per zone, one line per change
        of sensor - thermostat attribute, thermostat's finer sensor, dedicated sensor, sleep sensor - never per call.
        Silent while the startup coalesce is active; the first announcement after it is a "using" line, not a switch.
        A moment with no usable reading (``source_entity`` None) changes nothing here: the outage is announced by
        ``_note_indoor_sensor`` and the same sensor coming back is not a switch.
        """
        using = reading.source_entity
        if self._announced_recal and reading.recal_entity is None and using == self._sources_announced.get("indoor"):
            # Issue #1676: the fallback sensor kept supplying the room for another reason (the sleep window started):
            # the next switch away from it is not the thermostat settling.
            self._announced_recal = False
        if using is None or not self._source_changed("indoor", using):
            return
        previous = self._sources_announced.get("indoor")
        role = self.source_role(using, reading)
        role_text = i18n.render_en(i18n.Msg(_SOURCE_ROLE_KEYS[role]))  # the log and the stored payload are English

        def _fmt(value: float | None) -> str:
            return "no reading" if value is None else f"{value:.2f}".rstrip("0").rstrip(".") + "°F"

        to_value = reading.value
        to_name = self.host.friendly_name(using)
        to_text = f'"{to_name}" ({using}, {role_text}, {_fmt(to_value)})'
        if previous is None:
            self._announced_recal = reading.recal_entity is not None and using == reading.recal_entity
            self._record_indoor_source(using, role)
            self._announce_source("indoor", using, subject="room temperature", to_text=to_text)
            return
        was_role = self._indoor_role or "thermostat"
        was_role_text = i18n.render_en(i18n.Msg(_SOURCE_ROLE_KEYS[was_role]))
        reason = self._source_reason(reading, using, was_role)
        from_value = self._indoor_readings().get(previous)
        from_name = self.host.friendly_name(previous)
        self._left_sleep_failed = was_role == "sleep_sensor" and bool(reading.sleep_reason)
        self._announced_recal = reading.recal_entity is not None and using == reading.recal_entity
        self._record_indoor_source(using, role)
        self._announce_source(
            "indoor",
            using,
            subject="room temperature",
            to_text=to_text,
            from_text=f'"{from_name}" ({previous}, {was_role_text}, {_fmt(from_value)})',
            reason=reason,
            event_type="indoor_source_changed",
            payload={
                "from_entity": previous,
                "from_name": from_name,
                "from_role": was_role_text,
                "from_role_key": _SOURCE_ROLE_KEYS[was_role],
                "from_value_f": from_value,
                "to_entity": using,
                "to_name": to_name,
                "to_role": role_text,
                "to_role_key": _SOURCE_ROLE_KEYS[role],
                "to_value_f": to_value,
            },
        )

    def _indoor_readings(self) -> dict[str, float | None]:
        """Every known indoor sensor's reading now, for the "instead of" value of a switch line (never raises).

        Same reads as ``_read_chart_indoor_sensors`` but over the candidates already held by the resolver's
        ``CompanionSensors``, so it neither refreshes the registry cache nor mutates any state.
        """
        try:
            return read_indoor_sensors_f(
                hass=self.host.hass,
                unit=self.host.config.get("temp_unit", "fahrenheit"),
                climate_entity=self.host.config.get("climate_entity"),
                indoor_temp_entity=self.host.config.get("indoor_temp_entity"),
                sleep_indoor_temp_entity=self.host.config.get("sleep_indoor_temp_entity"),
                companion_entities=self.host.thermostat_device_sensors,
            )
        except Exception:  # noqa: BLE001 - log text must never fail the funnel
            return {}

    def _record_indoor_source(self, using: str, role: str) -> None:
        """Remember the announced sensor's role (and that a finer sensor has been in use); ``_announce_source``
        records the sensor itself."""
        self._indoor_role = role
        if role == "finer_sensor":
            self._companions_seen.add(using)

    # ---- one writer for every source change ----

    def _source_changed(self, key: str, using: str | None) -> bool:
        """Whether ``using`` is a REAL change of the source announced for ``key`` (Issue #1230 R1c, #1455).

        False while the startup coalesce is active (nothing is announced or recorded) and for a repeat of the
        announced source; True for the first source after startup and for every real change. ``None`` is a source
        here (humidity: "no source"); the temperature caller never passes it.
        """
        if self.host.settling:
            return False
        return key not in self._sources_announced or self._sources_announced[key] != using

    def _announce_source(
        self,
        key: str,
        using: str | None,
        *,
        subject: str,
        to_text: str,
        from_text: str | None = None,
        reason: i18n.Msg | str | None = None,
        event_type: str | None = None,
        payload: dict[str, Any] | None = None,
        using_note: i18n.Msg | str | None = None,
    ) -> None:
        """The one writer of a source announcement: one INFO line and, on a real change, one Activity event.

        Shared by the room temperature (``_note_indoor_source``, Issue #1230 R1c) and the three humidity roles
        (``note_humidity_source``, Issue #1455). Call only after ``_source_changed(key, using)`` is True, and only on
        the event loop (the map has no lock; every caller runs there). The first announcement for ``key`` is
        ``Zone "<title>": <subject> using <to_text>`` (plus ``: <using_note>`` when given) with no event; each later
        one is ``Zone "<title>": <subject> now from <to_text> instead of <from_text>: <reason>`` plus the event
        ``event_type`` with ``zone``, ``payload`` and ``reason``.
        """
        announced = self._sources_announced
        first = key not in announced
        announced[key] = using
        zone = self.host.title
        # Issue #1341: the log and the stored ``reason`` are the English record; a ``Msg`` reason also travels as
        # ``reason_key`` / ``reason_params`` so the Activity row can show it in the viewer's language.
        note_text = i18n.render_en(using_note) if isinstance(using_note, i18n.Msg) else using_note
        reason_text = i18n.render_en(reason) if isinstance(reason, i18n.Msg) else reason
        if first:
            if note_text:
                _LOGGER.info('Zone "%s": %s using %s: %s', zone, subject, to_text, note_text)
            else:
                _LOGGER.info('Zone "%s": %s using %s', zone, subject, to_text)
            return
        _LOGGER.info('Zone "%s": %s now from %s instead of %s: %s', zone, subject, to_text, from_text, reason_text)
        if event_type:
            event: dict[str, Any] = {"zone": zone, **(payload or {}), "reason": reason_text}
            if isinstance(reason, i18n.Msg):
                wire = reason.to_wire()
                event["reason_key"] = wire["key"]
                event["reason_params"] = wire["params"]
            self.host.emit_event(event_type, event)

    # ---- where the humidity and the outdoor dew point come from ----

    def note_outdoor_dew_point(self, reading: DewPoint) -> None:
        """Announce, once per change, that the outdoor dew point comes from the weather service because the outdoor
        humidity sensor has no usable temperature, and when it is back on the sensor (Issue #1709).

        Occupant view: with a humidity-only outdoor sensor the humid-night guard (fan starts, window advice) reads the
        weather service's dew point; the log says so instead of the guard quietly using another source. Same
        mechanism as the humidity sources (``_source_changed`` / ``_announce_source``): one INFO line per real
        change, nothing for a repeat or during the startup coalesce. Installs that never fall back log nothing. Values
        at native resolution. Event loop only (the 5-minute sample). Never raises.
        """
        try:
            if not reading.known:
                return
            key = "dew_point:outdoor"
            fell_back = reading.fallback_from is not None
            using = reading.temp_source if fell_back else reading.humidity_source
            if not fell_back and key not in self._sources_announced:
                return
            if not self._source_changed(key, using):
                return
            if fell_back:
                to_text = f"weather service {reading.temp_source} (dew_point_f={fmt_dp_log(reading.dp_f)})"
                why = (
                    f"outdoor humidity sensor {reading.fallback_from} has no usable temperature "
                    f"({reading.fallback_reason})"
                )
            else:
                to_text = (
                    f"{reading.humidity_source} with {reading.temp_source} (dew_point_f={fmt_dp_log(reading.dp_f)})"
                )
                why = "the outdoor humidity sensor's temperature is usable again"
            previous = self._sources_announced.get(key)
            self._announce_source(
                key,
                using,
                subject="outdoor dew point",
                to_text=to_text,
                from_text=str(previous),
                reason=why,
                using_note=why,
            )
        except Exception:  # noqa: BLE001 - log text must never fail the sample
            _LOGGER.debug("dew point: could not announce the outdoor dew-point source", exc_info=True)

    def _humidity_kind(self, role: str, source: str | None, chosen: str | None) -> str | None:
        """Code of the kind of a humidity source (Issue #1455): ``chosen``, ``weather_service``, ``thermostat`` or
        ``device_sensor``; None for "no source"."""
        if source is None:
            return None
        if chosen and source == chosen:
            return "chosen"
        if "#" in source:
            return "weather_service" if role == ROLE_OUTDOOR else "thermostat"
        return "device_sensor"

    def _humidity_reason(self, role: str, source: str | None, chosen: str | None) -> i18n.Msg:
        """Why this humidity source is the one in use, as a message (Issue #1455)."""
        if chosen and source == chosen:
            return i18n.Msg("status.humidity_source.reason_back_to_chosen")
        if chosen:
            return i18n.Msg("status.humidity_source.reason_chosen_unavailable")
        if source is None:
            if role == ROLE_OUTDOOR:
                return i18n.Msg("status.humidity_source.reason_no_outdoor")
            return i18n.Msg("status.humidity_source.reason_no_device_sensor")
        if "#" in source:
            if role == ROLE_OUTDOOR:
                return i18n.Msg("status.humidity_source.reason_weather_service")
            return i18n.Msg("status.humidity_source.reason_no_device_sensor")
        return i18n.Msg("status.humidity_source.reason_device_sensor")

    def note_humidity_source(self, role: str, source: str | None, value: float | None, chosen: str | None) -> None:
        """Announce each real change of the humidity source a chart role reads, once (Issue #1455).

        Occupant view: when the bedroom's humidity sensor dies, or the outdoor line drops to the weather service's
        area-wide humidity, the log and the Activity log say so instead of the chart line quietly changing meaning.
        Same mechanism as the room temperature (``_source_changed`` / ``_announce_source``, Issue #1230 R1c): one
        INFO line and one ``humidity_source_changed`` event per real change per role per zone, nothing for a repeat,
        nothing while the startup coalesce is active, and the first source after it is a "using" line only. "No
        source" (``None``) is a source here, so a dead bedroom sensor with no fallback is announced too. Called from
        ``_read_chart_humidity``, whose every caller (the five chart-row sites) runs on the event loop. Chart only:
        no Repairs card. Never raises.
        """
        try:
            key = f"humidity:{role}"
            if not self._source_changed(key, source):
                return
            subject_msg = (
                i18n.Msg(_HUMIDITY_ROLE_SUBJECT[role])
                if role in _HUMIDITY_ROLE_SUBJECT
                else i18n.Msg("status.humidity_subject.other", role=role)
            )
            subject = i18n.render_en(subject_msg)
            reason = self._humidity_reason(role, source, chosen)
            to_name = self._humidity_name(source)
            to_kind_code = self._humidity_kind(role, source, chosen)
            to_kind = i18n.render_en(i18n.Msg(_HUMIDITY_KIND_KEYS[to_kind_code])) if to_kind_code else None
            to_text = self._humidity_text(source, to_name, to_kind, value)
            announced = self._sources_announced
            if key not in announced:
                note = None if chosen and source == chosen else reason
                self._announce_source(key, source, subject=subject, to_text=to_text, using_note=note)
                return
            previous = announced[key]
            from_value = read_humidity_source(self.host.hass, previous)
            from_name = self._humidity_name(previous)
            from_kind_code = self._humidity_kind(role, previous, chosen)
            from_kind = i18n.render_en(i18n.Msg(_HUMIDITY_KIND_KEYS[from_kind_code])) if from_kind_code else None
            self._announce_source(
                key,
                source,
                subject=subject,
                to_text=to_text,
                from_text=self._humidity_text(previous, from_name, from_kind, from_value),
                reason=reason,
                event_type="humidity_source_changed",
                payload={
                    "role": role,
                    "subject": subject,
                    "subject_key": subject_msg.key,
                    "from_entity": previous,
                    "from_name": from_name,
                    "from_kind": from_kind,
                    "from_kind_key": _HUMIDITY_KIND_KEYS[from_kind_code] if from_kind_code else None,
                    "from_rh": from_value,
                    "to_entity": source,
                    "to_name": to_name,
                    "to_kind": to_kind,
                    "to_kind_key": _HUMIDITY_KIND_KEYS[to_kind_code] if to_kind_code else None,
                    "to_rh": value,
                },
            )
        except Exception:  # noqa: BLE001 - log text must never fail a chart row
            _LOGGER.debug("chart_log: could not announce the humidity source", exc_info=True)

    def _humidity_name(self, source: str | None) -> str | None:
        """Friendly name of a humidity source's entity (``climate.x#current_humidity`` names ``climate.x``)."""
        if source is None:
            return None
        return self.host.friendly_name(source.split("#", 1)[0])

    @staticmethod
    def _humidity_text(source: str | None, name: str | None, kind: str | None, value: float | None) -> str:
        """``"<name>" (<source>, <kind>, <value>%)``, or ``no humidity source``; the value at native resolution."""
        if source is None:
            return "no humidity source"
        shown = "no reading" if value is None else f"{value:g}%"
        return f'"{name}" ({source}, {kind}, {shown})'

    # ---- configured entities that are missing or unavailable (Issue #805) ----

    def check_entities(self) -> list:
        """Detect missing/unavailable configured entities and notify on new outages (Issue #805).

        Runs every update cycle via ``run_entity_health_sweep()`` (entity_health.py).
        Debounced (edge-triggered): notifies once when an entity transitions from OK to
        missing/unavailable, then at most once per ``ENTITY_HEALTH_REMINDER_SECONDS``
        while it stays missing — never every cycle, which is exactly the every-30-min
        spam the reporter's own log showed for a different bug and is what motivated
        this debounce shape here too. Recovery is logged at INFO but does not notify
        (keeps this quiet by default).

        Suppressed entirely during the startup-coalesce window
        (``host.settling``) so entities that simply haven't loaded yet
        at boot never false-positive — the same window ``_compute_automation_status()``
        already uses to suppress alarm-shaped states for the same race condition.

        Isolated in its own try/except: a bug in this detector must never be able to
        abort the update cycle whose only other job that instant is detecting a
        *different* problem — this fix exists to catch silent failures, not add one.
        """
        if self.host.settling:
            return []
        try:
            issues = [self._with_detail(i) for i in run_entity_health_sweep(self.host.hass, self.host.config)]
            self._process_outages(issues)
            return issues
        except Exception:
            _LOGGER.error("Entity health sweep failed internally", exc_info=True)
            return []

    def _with_detail(self, issue: EntityHealthIssue) -> EntityHealthIssue:
        """Attach the rule-aware consequence text (Issue #1181 D2, Issue #1181 D5) to a sweep issue.

        The wording lives in ``entity_health.entity_health_consequence``; this only gathers the two facts it
        needs: a door/window sensor's last real reading, and whether the whole-house fan is running (or Climate
        Advisor believes it is) while the thermostat cannot be read.
        """
        whf_running = issue.config_key == THERMOSTAT_CONFIG_KEY and self.host.whole_house_fan_on()
        detail_msg = entity_health_consequence_msg(
            issue,
            door_last_reading=self.host.last_door_reading(issue.entity_id),
            whf_running=whf_running,
        )
        return dataclasses.replace(
            issue,
            detail=i18n.render_en(detail_msg) if detail_msg is not None else "",
            detail_msg=detail_msg,
        )

    def _process_outages(self, issues: list) -> None:
        """Diff the current sweep result against tracked state and notify on new/stale outages.

        Tracked per ``EntityHealthIssue.state_key``: one slot per entity, so a second door/window sensor that
        fails during the first one's outage is announced too (Issue #1181).
        """
        now = dt_util.now()
        current_keys = set()
        to_notify: list = []
        activity: list[tuple[str, Any]] = []  # Issue #1322: (entity_id, recorder), run after the notification

        for issue in issues:
            key = issue.state_key
            current_keys.add(key)
            tracked = self._outages.get(key)
            step = next_fallback_episode(
                issue.status,
                tracked["status"] if tracked else None,
                tracked["first_seen"] if tracked else None,
                now,
            )
            if step.kind == "fallback":
                # ok -> missing/unavailable transition — a brand new outage.
                down_since = self._down_since(issue, now)
                self._outages[key] = {
                    "status": issue.status,
                    "first_seen": now,
                    "last_notified": now,
                    "entity_id": issue.entity_id,
                    "friendly_name": issue.friendly_name,
                    "friendly_name_msg": issue.friendly_name_msg.to_wire() if issue.friendly_name_msg else None,
                    "down_since": down_since,
                }
                to_notify.append(issue)
                # Issue #1322: the Activity log records the outage (once per outage, never per reminder).
                outage = {
                    "entity_id": issue.entity_id,
                    # a ``MsgText`` is its English text; ``split_msg_fields`` adds the standard ``<field>_key`` /
                    # ``<field>_params`` (the one convention every event field uses)
                    "friendly_name": msg_text(issue.friendly_name_msg) or issue.friendly_name,
                    "status": issue.status,
                    "criticality": issue.criticality,
                    "detail": msg_text(issue.detail_msg) or issue.detail,
                    "down_since": down_since.isoformat(),
                }
                activity.append((issue.entity_id, lambda data=outage: self.host.emit_event("entity_unavailable", data)))
            else:
                # "none"/"changed" (missing <-> unavailable): same outage, only the reminder rule applies.
                # Anything but a new outage means an entry was tracked (next_fallback_episode saw its status).
                tracked_entry = cast(dict[str, Any], tracked)
                tracked_entry["status"] = issue.status
                if reminder_due(tracked_entry["last_notified"], now, ENTITY_HEALTH_REMINDER_SECONDS):
                    tracked_entry["last_notified"] = now
                    to_notify.append(issue)

        for key in list(self._outages.keys()):
            if key not in current_keys:
                tracked = self._outages.pop(key)
                down_since = tracked.get("down_since") or tracked.get("first_seen") or now
                outage_minutes = max(0, int(seconds_since(down_since, now=now) // 60))
                _LOGGER.info(
                    "Entity health: %s is available again outage_minutes=%d",
                    key,
                    outage_minutes,
                )
                # Issue #1322: the Activity log records the recovery and how long the entity was out.
                recovered = {
                    "entity_id": tracked.get("entity_id", key),
                    "friendly_name": (
                        msg_text(i18n.Msg.from_wire(tracked["friendly_name_msg"]))
                        if tracked.get("friendly_name_msg")
                        else tracked.get("friendly_name", key)
                    ),
                    "outage_minutes": outage_minutes,
                    "down_since": down_since.isoformat(),
                }
                activity.append((key, lambda data=recovered: self.host.emit_event("entity_recovered", data)))

        if to_notify:
            self._notify_outages(to_notify)
        # Issue #1322: the Activity rows come after the notification and are isolated, so a failure recording them
        # can never cost the occupant the outage notification (this detector exists to catch silent failures).
        for entity_id, record in activity:
            try:
                record()
            except Exception:
                _LOGGER.warning("Entity health: could not record the Activity row for %s", entity_id)

    def _down_since(self, issue: EntityHealthIssue, now: datetime) -> datetime:
        """When the entity actually went down: its state's ``last_changed`` (the sweep only runs every cycle).

        A missing entity has no state, and a ``last_changed`` in the future (clock skew) is not trusted: both fall
        back to when Climate Advisor noticed (Issue #1322).
        """
        state = self.host.hass.states.get(issue.entity_id) if issue.entity_id else None
        changed = getattr(state, "last_changed", None)
        if isinstance(changed, datetime) and changed.tzinfo is not None and changed <= now:
            return changed
        return now

    def _notify_outages(self, issues: list) -> None:
        """Log every issue unconditionally, then send one batched user notification.

        The unconditional log happens regardless of whether the push/email call below
        succeeds — ``notify_service`` is itself one of the monitored entities (Issue
        #805), so a broken notify target must not mean the failure goes unrecorded
        anywhere. The HA log is the fallback channel of last resort. An issue's ``detail`` (Issue #1181:
        what Climate Advisor is doing about a dark door/window sensor or an unreadable thermostat) replaces
        the generic "may not be able to control your HVAC" sentence.
        """
        for issue in issues:
            log_fn = _LOGGER.error if issue.criticality == "critical" else _LOGGER.warning
            log_fn(
                "Entity health: %s (%s) is %s%s",
                issue.friendly_name,
                issue.entity_id,
                issue.status,
                f" — {issue.detail}" if issue.detail else "",
            )

        def _name(i: EntityHealthIssue) -> i18n.Msg | str:
            return i.friendly_name_msg or i.friendly_name

        def _detail(i: EntityHealthIssue) -> i18n.Msg | str:
            return i.detail_msg or i.detail

        if len(issues) == 1:
            issue = issues[0]
            message: i18n.Msg = i18n.Msg(
                "notify.entity_health_single",
                name=_name(issue),
                entity_id=issue.entity_id,
                consequence=_detail(issue) if issue.detail else i18n.Msg("notify.entity_generic_consequence_single"),
            )
        else:
            # The per-entity consequence sentences are listed one after another; they are rendered here, in the
            # language the notification will be sent in, because a variable-length list of sentences has no single
            # catalog message (Issue #1341). Everything else stays one message.
            lang = i18n.hass_language(self.host.hass)
            details = " ".join(
                i18n.render(
                    i18n.Msg("notify.entity_detail_line", name=_name(i), entity_id=i.entity_id, detail=_detail(i)),
                    lang,
                )
                for i in issues
                if i.detail
            )
            message = i18n.Msg(
                "notify.entity_health_multi",
                count=len(issues),
                names=i18n.ListOf(
                    [i18n.Msg("notify.entity_label", name=_name(i), entity_id=i.entity_id) for i in issues]
                ),
                details=details or i18n.render(i18n.Msg("notify.entity_generic_consequence_multi"), lang),
            )

        # Issue #1322: the title says what happened. "not found" only when every listed entity is really missing; an
        # entity that exists but reports unavailable (a weather service outage) is "unavailable".
        if all(i.status == "missing" for i in issues):
            title = i18n.Msg("notify.title.entity_not_found")
        elif all(i.status != "missing" for i in issues):
            title = i18n.Msg("notify.title.entity_unavailable")
        else:
            title = i18n.Msg("notify.title.entities_mixed")
        self.host.notify(title, message, "entity_health")
