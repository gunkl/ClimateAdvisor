"""The thermostat's recalibration after a heating shutdown in the running zone (Issues #1676, #1880).

Occupant view: when the furnace overheats and trips its high limit, the thermostat reads several degrees too high for a
while. Climate Advisor then takes the room temperature from another sensor, learns nothing from the false reading, says
so in the Activity log and shows a Repairs notice. The notice goes away after a week without a trip.

The pure halves: ``thermostat_recal`` (when a recalibration starts and ends) and ``recal_notice`` (when the notice is
gone). ``watch`` is shared with the engine, whose resolver reads the same state.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.issue_registry import EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, EventIssueRegistryUpdatedData
from homeassistant.util import dt as dt_util

from . import i18n
from .const import (
    CONF_THERMOSTAT_RECAL_GUARD,
    DEFAULT_THERMOSTAT_RECAL_GUARD,
    DOMAIN,
    ISSUE_THERMOSTAT_RECALIBRATION,
    ISSUE_THERMOSTAT_RECALIBRATION_NO_ALTERNATE,
    RECAL_ISSUE_QUIET_DAYS,
    TEMP_SOURCE_CLIMATE_FALLBACK,
)
from .recal_notice import STATE_KEY, RecalNotice
from .thermostat_recal import STARTED, TIMED_OUT, RecalStep, ThermostatRecal
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class RecalibrationLive(ZonePart):
    """One zone's recalibration watch and its Repairs notice. Event loop only, except the plain reads."""

    state_key = STATE_KEY

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        # Issue #1676: the thermostat's recalibration after a heating shutdown, shared with the engine.
        self.watch = ThermostatRecal()
        # Issue #1880: the notice's last trip and "Ignore forever" flag (saved)
        self._notice = RecalNotice()
        self._unsub_issues: Callable[[], None] | None = None

    # ---- life cycle ----

    def restore(self, raw: Any) -> None:
        """Restore the last trip and the "Ignore forever" flag (a state file without the key reads as none)."""
        self._notice = RecalNotice.from_state(raw)

    def to_state(self) -> dict[str, Any]:
        return self._notice.to_state()

    async def async_start(self) -> None:
        # Issue #1880: the occupant's Unignore of the recalibration notice drops "Ignore forever"; a deleted notice
        # drops it too (the next trip is a new notice). A closure, not a method: the unit-test stubs turn
        # @callback-decorated methods into mocks.
        @callback
        def _on_issue_registry_updated(event: Event[EventIssueRegistryUpdatedData]) -> None:
            self._issue_updated(event.data)

        self._unsub_issues = self.host.hass.bus.async_listen(
            EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, self.host.scoped_sync(_on_issue_registry_updated)
        )

    def stop(self) -> None:
        if self._unsub_issues is not None:
            self._unsub_issues()
            self._unsub_issues = None

    # ---- what others ask ----

    def for_resolver(self) -> ThermostatRecal | None:
        """The recalibration state for the indoor resolver and learning, or None when the occupant turned the guard off
        (``thermostat_recalibration_guard``)."""
        if self.host.config.get(CONF_THERMOSTAT_RECAL_GUARD, DEFAULT_THERMOSTAT_RECAL_GUARD) is False:
            return None
        return self.watch

    @property
    def active(self) -> bool:
        """True while the thermostat is reading falsely high after a heating shutdown (Issue #1676)."""
        recal = self.for_resolver()
        return recal is not None and recal.active

    def false_entities(self) -> list[str] | None:
        """The entities reading falsely on a chart row (the thermostat and the sensors on its device) while it
        recalibrates, else None. Written as the row's ``recal_false`` so the v4 fit skips them (Issue #1676); the
        readings themselves are still logged as received."""
        if not self.active:
            return None
        ids = {str(self.host.config.get("climate_entity") or "")}
        ids.update(str(e) for e in self.host.thermostat_device_sensors)
        return sorted(i for i in ids if i)

    def status(self) -> dict[str, Any] | None:
        """The Status card's recalibration line, or None when the thermostat is not recalibrating (Issue #1676)."""
        recal = self.for_resolver()
        if recal is None or not recal.active:
            return None
        alternate = self.host.indoor_reading().recal_entity
        return {
            "since": recal.since.isoformat() if recal.since is not None else None,
            "entity": alternate,
            "name": self.host.friendly_name(alternate) if alternate else None,
        }

    # ---- the watch ----

    def observe(self, *, previous_action: str | None = None) -> None:
        """Feed the thermostat's own reading to the recalibration watch and announce what changed (Issue #1676).

        Event loop only (it announces). Called first by ``_async_thermostat_changed`` (``previous_action``: the old
        state's ``hvac_action``, so a run that ends in this very event still counts as recent heating) and by
        ``_refresh_indoor_sensor_health`` (the periodic ticks and updates). Only on the ``climate_fallback`` source: a
        dedicated sensor is not the thermostat's reading. Never raises.
        """
        recal = self.for_resolver()
        if recal is None:
            return
        if self.host.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) != TEMP_SOURCE_CLIMATE_FALLBACK:
            return
        try:
            now = dt_util.now()
            if str(previous_action).lower() == "heating":
                recal.note_heating(now)
            climate_entity: Any = self.host.config.get("climate_entity")
            state = self.host.hass.states.get(climate_entity)
            action = state.attributes.get("hvac_action") if state is not None else None
            step = recal.observe(now, self.host.indoor_reading().primary_value, action)
            if step is not None:
                self._announce(step)
        except Exception:  # noqa: BLE001 - the watch must never break the listener or the funnel
            _LOGGER.debug("Thermostat recalibration watch failed", exc_info=True)

    def _announce(self, step: RecalStep) -> None:
        """Log, record and notify one recalibration transition (Issue #1676).

        Start: one WARNING line, a ``thermostat_recalibration_started`` Activity event, the zone's Repairs notice, and
        the learning windows open right now are closed so the false reading never enters them. End: one line (INFO when
        it settled, WARNING when it ran out of time) and a ``thermostat_recalibration_ended`` event. The switch of the
        room's sensor itself is the ``indoor_source_changed`` row from ``_note_indoor_source``.
        """
        zone = self.host.title
        thermostat = str(self.host.config.get("climate_entity") or "")
        jump = round(step.reading_f - step.baseline_f, 2)
        if step.kind == STARTED:
            alternate = self.host.indoor_reading().recal_entity
            alt_name = self.host.friendly_name(alternate) if alternate else None
            _LOGGER.warning(
                'Thermostat recalibration detected: zone="%s" thermostat=%s reading=%.2f°F before=%.2f°F jump=%.2f°F'
                " (heating stopped below the setpoint, a high-limit trip); %s",
                zone,
                thermostat,
                step.reading_f,
                step.baseline_f,
                jump,
                f"room temperature from {alternate} until it settles, thermal learning paused"
                if alternate
                else "no other temperature sensor configured: still using the thermostat's reading,"
                " thermal learning paused",
            )
            self.host.emit_event(
                "thermostat_recalibration_started",
                {
                    "zone": zone,
                    "thermostat": thermostat,
                    "thermostat_name": self.host.friendly_name(thermostat),
                    "reading_f": round(step.reading_f, 2),
                    "baseline_f": round(step.baseline_f, 2),
                    "jump_f": jump,
                    "alternate_entity": alternate,
                    "alternate_name": alt_name,
                },
            )
            self._raise_issue(alt_name, step.since)
            self._close_learning_windows()
            return
        _LOGGER.log(
            logging.WARNING if step.kind == TIMED_OUT else logging.INFO,
            'Thermostat recalibration ended: zone="%s" thermostat=%s how=%s minutes=%.1f peak=%.2f°F reading=%.2f°F'
            " before=%.2f°F",
            zone,
            thermostat,
            step.kind,
            step.minutes,
            step.peak_f,
            step.reading_f,
            step.baseline_f,
        )
        self.host.emit_event(
            "thermostat_recalibration_ended",
            {
                "zone": zone,
                "thermostat": thermostat,
                "thermostat_name": self.host.friendly_name(thermostat),
                "how": step.kind,
                "minutes": step.minutes,
                "peak_f": round(step.peak_f, 2),
                "reading_f": round(step.reading_f, 2),
                "baseline_f": round(step.baseline_f, 2),
            },
        )

    def _close_learning_windows(self) -> None:
        """Close the learning windows open at the jump so the false reading never enters them (Issue #1676).

        The coast windows (post-run overshoot, ``swing.coast_*``) are dropped unrecorded: their extreme would be the
        false reading. The cycle recorder treats it as the thermostat going unavailable (``gap``): an open cycle keeps
        its clean part before the jump. Samples taken while it lasts are skipped by ``_learning_indoor_f``.
        """
        dropped = self.host.drop_coast_windows()
        self.host.cycles.gap("unavailable")
        _LOGGER.info(
            "Thermal learning paused for the thermostat recalibration: coast_windows_dropped=%s", dropped or "none"
        )

    # ---- Issue #1880: the notice follows Home Assistant's Repairs pattern ----

    def _raise_issue(self, alt_name: str | None, since: datetime) -> None:
        """Create or refresh the zone's Repairs notice for a recalibration (Issues #1676, #1880).

        One issue per zone (``thermostat_recalibration_<entry_id>``), persistent so it survives a restart. Issue #1880
        (Home Assistant's Repairs pattern): while trips keep coming the notice is only refreshed (wording and time of
        the latest trip), so one the occupant ignored stays ignored; after ``RECAL_ISSUE_QUIET_DAYS`` without a trip
        ``tick`` deletes it, so the next trip is a NEW notice that shows. Fixable: the Fix step offers
        "It's been fixed", "Ignore until it stops and comes back" and "Ignore forever" (``repairs.py``); ``data``
        carries the zone. The trip time is saved at once. Removed with the zone (``async_remove_entry``), never on a
        reload. Never raises.
        """
        entry_id = self.host.entry_id or "default"
        try:
            notice = self._notice
            notice.note_trip(since)
            issue_id = self._issue_id()
            existing = ir.async_get(self.host.hass).async_get_issue(DOMAIN, issue_id)
            if existing is None or getattr(existing, "issue_id", None) != issue_id:
                _LOGGER.info("Thermostat recalibration Repairs notice raised: zone=%s", self.host.log_id)
            elif existing.dismissed_version is not None:
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice refreshed, still ignored by the occupant: zone=%s%s",
                    self.host.log_id,
                    " (ignored forever)" if notice.ignore_forever else "",
                )
            local = dt_util.as_local(since)
            ir.async_create_issue(
                self.host.hass,
                DOMAIN,
                issue_id,
                data={"entry_id": entry_id},
                is_fixable=True,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=(
                    ISSUE_THERMOSTAT_RECALIBRATION if alt_name else ISSUE_THERMOSTAT_RECALIBRATION_NO_ALTERNATE
                ),
                translation_placeholders={
                    "zone": self.host.title,
                    "thermostat": self.host.friendly_name(self.host.config.get("climate_entity")),
                    "sensor": alt_name or "",
                    "time": i18n.render(
                        i18n.Msg("common.date_time", date=i18n.Date(local), time=i18n.Time(local)),
                        i18n.hass_language(self.host.hass),
                    ),
                },
            )
            self.host.spawn(self.host.save_state())
        except Exception:  # noqa: BLE001 - a notice must never break the funnel
            _LOGGER.debug("Thermostat recalibration Repairs notice failed", exc_info=True)

    def _issue_id(self) -> str:
        return f"{ISSUE_THERMOSTAT_RECALIBRATION}_{self.host.entry_id or 'default'}"

    def tick(self, now: datetime) -> None:
        """5-minute tick: delete the recalibration notice when its problem is gone (Issue #1880). Never raises.

        Gone = the guard is switched off (nothing is detected any more), or no trip for ``RECAL_ISSUE_QUIET_DAYS``
        unless the occupant chose "Ignore forever". A notice with no known trip time (raised by a version before
        #1880, or the state file was lost) starts its quiet spell now rather than being deleted at once.
        """
        try:
            issue_id = self._issue_id()
            issue = ir.async_get(self.host.hass).async_get_issue(DOMAIN, issue_id)
            if issue is None or getattr(issue, "issue_id", None) != issue_id:  # none (or a registry stand-in)
                return
            notice = self._notice
            if self.host.config.get(CONF_THERMOSTAT_RECAL_GUARD, DEFAULT_THERMOSTAT_RECAL_GUARD) is False:
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice removed: zone=%s (the recalibration guard is off)",
                    self.host.log_id,
                )
                notice.ignore_forever = False
                ir.async_delete_issue(self.host.hass, DOMAIN, issue_id)
                self.host.spawn(self.host.save_state())
                return
            if notice.last_trip is None:
                notice.note_trip(now)
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice has no known trip time: zone=%s; its quiet spell starts"
                    " now",
                    self.host.log_id,
                )
                self.host.spawn(self.host.save_state())
                return
            if notice.ignore_forever or not notice.quiet_spell_over(now):
                return
            _LOGGER.info(
                "Thermostat recalibration Repairs notice removed: zone=%s (no trip since %s, %d days); the next trip"
                " raises a new notice",
                self.host.log_id,
                notice.last_trip.isoformat(),
                RECAL_ISSUE_QUIET_DAYS,
            )
            ir.async_delete_issue(self.host.hass, DOMAIN, issue_id)
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("Thermostat recalibration notice tick failed", exc_info=True)

    def set_ignore_forever(self, forever: bool) -> None:
        """The Fix step's choice (Issue #1880): True = "Ignore forever" (never deleted after a quiet spell), False =
        "Ignore until it stops and comes back" / "It's been fixed". Saved at once."""
        notice = self._notice
        if notice.ignore_forever == forever:
            return
        notice.ignore_forever = forever
        _LOGGER.info("Thermostat recalibration Repairs notice: zone=%s ignore_forever=%s", self.host.log_id, forever)
        self.host.spawn(self.host.save_state())

    def _issue_updated(self, data: Mapping[str, Any]) -> None:
        """Issue registry change (Issue #1880): the occupant's Unignore of this zone's recalibration notice, or its
        deletion, drops "Ignore forever". Never raises."""
        try:
            if data.get("domain") != DOMAIN or data.get("issue_id") != self._issue_id():
                return
            if not self._notice.ignore_forever:
                return
            if data.get("action") == "remove":
                self.set_ignore_forever(False)
                return
            issue = ir.async_get(self.host.hass).async_get_issue(DOMAIN, self._issue_id())
            if issue is not None and issue.dismissed_version is None:
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice un-ignored by the occupant: zone=%s", self.host.log_id
                )
                self.set_ignore_forever(False)
        except Exception:  # noqa: BLE001 - a listener must never raise
            _LOGGER.debug("Thermostat recalibration notice update failed", exc_info=True)
