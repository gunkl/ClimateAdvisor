"""Whether Climate Advisor may learn from the house now, in the running zone (Issue #1545).

Occupant view: the "Thermal learning" switch pauses learning, for example while a stove or a second heater warms the
house. After it is switched on again learning waits an hour, because the other heat lingers; a pause of more than a week
raises a reminder in Repairs.

``learning_exclusion`` holds the rule. This part owns the switch and gathers every other reason (learning turned off,
the thermostat recalibrating, a second heat source, the fireplace) into the one answer every learning path asks for.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from . import i18n
from .const import DOMAIN, ISSUE_THERMAL_LEARNING_PAUSED
from .cycle_recorder import CUT_LEARNING_EXCLUDED
from .learning_exclusion import (
    PAUSE_REMINDER_AFTER_S,
    PAUSE_TAIL_S,
    REASON_RECAL,
    THERMAL_TAIL_ANNOUNCE_WINDOW_S,
    ThermalLearningPause,
    blocks_fits,
)
from .learning_exclusion import resolve as resolve_learning_exclusion
from .time_utils import seconds_since
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .observations_live import ObservationsLive
    from .swing_live import SwingLive

_LOGGER = logging.getLogger(__name__)


class LearningPauseHost(ZoneHost):
    """What only this part asks of its zone: the parts that have learning windows open."""

    @property
    def swing(self) -> SwingLive:
        return self._c.swing

    @property
    def observations(self) -> ObservationsLive:
        return self._c.observations


class LearningPauseLive(ZonePart):
    """One zone's Thermal learning switch, and why learning is excluded now. Event loop only.

    The switch is saved by ``to_state`` and taken back by ``restore_switch``; the coordinator calls both at their place
    in the zone's state file.
    """

    host: LearningPauseHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = LearningPauseHost(coordinator)
        # the "Thermal learning" switch (default on) and its after-heat tail
        self._pause = ThermalLearningPause()
        self._reminded = False  # the 7-day Repairs reminder is raised (in memory; re-derived at start)

    # ---- the saved switch ----

    def to_state(self) -> Any:
        return self._pause.to_state()

    def restore_switch(self, raw: Any) -> None:
        """Take over the saved switch and its tail (what cannot be read: switch on)."""
        self._pause = ThermalLearningPause.from_state(raw)

    def announce_restored(self, saved_at: Any) -> None:
        """Say in the log that a pause was restored; with the switch on, remove a notice left by an earlier run."""
        if self._pause.enabled:
            self._clear_reminder()  # a notice left by an earlier run is stale
        else:
            _LOGGER.info(
                "Thermal learning pause restored (switch off since %s) from state saved %s",
                self._pause.off_since,
                saved_at,
            )

    # ---- may it learn now ----

    def exclusion(self, now: datetime | None = None) -> frozenset[str]:
        """The reasons thermal learning is excluded now (empty = it may learn): ``paused`` (the Thermal learning switch
        is off, or was turned back on less than ``PAUSE_TAIL_S`` ago), ``learning_off`` (the Enable Learning option is
        off) and ``recal`` (the thermostat recalibrates, Issue #1676). EVERY learning path asks here: the v3
        observations, swing and coast samples, the cycle recorder, the chart rows' ``learn_excl`` mask, and (through
        ``fits_blocked``) every model refit. Never raises."""
        try:
            return resolve_learning_exclusion(
                self._pause,
                now or dt_util.now(),
                learning_enabled=bool(self.host.config.get("learning_enabled", True)),
                recal_active=self.host.thermostat_recalibrating(),
                second_source_running=self.host.source_learning.second_running(),
                fireplace=self.host.fireplace.masks_learning(now or dt_util.now()),
            )
        except Exception:  # noqa: BLE001 - a resolver failure must never break a listener; learning reads as allowed
            _LOGGER.debug("learning exclusion resolver failed", exc_info=True)
            return frozenset()

    def fits_blocked(self) -> bool:
        """True while a reason stops the model REFITS (``paused`` or ``learning_off``; not the short ``recal``)."""
        return blocks_fits(self.exclusion())

    def indoor_f(self) -> float | None:
        """The always-primary reading thermal learning samples (Issue #895), or None while the thermostat recalibrates.

        Issue #1676: every learning input (v3 observations, swing and coast, the cycle recorder) reads through here, so
        the false reading is treated like a missing one: the sample is skipped, never fitted.
        """
        if self.exclusion():
            return None
        return self.host.main_sensor_f()

    @property
    def enabled(self) -> bool:
        """The Thermal learning switch (True = learning on; the after-heat tail may still hold it excluded)."""
        return bool(self._pause.enabled)

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        """The Status / diagnostics / AI view of the learning state (one source: the resolver)."""
        now = now or dt_util.now()
        pause = self._pause
        reasons = sorted(self.exclusion(now))
        return {
            "switch_on": bool(pause.enabled),
            "excluded": bool(reasons),
            "reasons": reasons,
            "paused_since": pause.off_since.isoformat() if pause.off_since else None,
            "tail_until": pause.tail_until.isoformat() if pause.in_tail(now) and pause.tail_until else None,
        }

    async def async_set(self, enabled: bool) -> None:
        """The Thermal learning switch (switch entity and dashboard). Off: learning stops at once (open learning windows
        are dropped, the pause start is announced); on: learning resumes after the ``PAUSE_TAIL_S`` after-heat tail.
        Saved at once. Never raises."""
        now = dt_util.now()
        changed = self._pause.turn_on(now) if enabled else self._pause.turn_off(now)
        if not changed:
            return
        _LOGGER.info(
            "Thermal learning %s (zone=%s)%s",
            "switched on" if enabled else "paused",
            self.host.log_id,
            f"; the after-heat tail holds it excluded until {self._pause.tail_until}" if enabled else "",
        )
        if enabled:
            self._clear_reminder()
            self.host.emit_event(
                "thermal_learning_resumed",
                {
                    "zone": self.host.title,
                    "tail_s": PAUSE_TAIL_S,
                    "tail_until": self._pause.tail_until.isoformat() if self._pause.tail_until else None,
                },
            )
        else:
            self.close_windows("thermal learning paused")
            # a marked row at the moment of the pause (no event label), so a pause starting between two 30-minute polls
            # does not leave the steps up to the next poll looking like clean learning data
            self.host.add_chart_row()
            self.host.emit_event(
                "thermal_learning_paused",
                {"zone": self.host.title, "since": now.isoformat()},
            )
        self.host.spawn(self.host.save_state())

    def close_windows(self, why: str) -> None:
        """Drop the learning windows open when learning becomes excluded, so nothing learned before the change is
        completed with data from after it (Issue #1545; the #1676 recalibration does the same): open coast windows
        and swing candidates are discarded unrecorded, open v3 observations are abandoned, and the cycle recorder sees
        a ``gap``. An open cycle keeps its clean part before the change."""
        dropped = self.host.swing.drop_open()
        self.host.observations.drop_all()
        self.host.cycles.gap(CUT_LEARNING_EXCLUDED)
        _LOGGER.info("Thermal learning windows closed (%s): coast_windows_dropped=%s", why, dropped or "none")

    def tick(self, now: datetime) -> None:
        """5-minute tick: announce the end of the after-heat tail once, raise the 7-day Repairs reminder while the
        switch has been off longer than ``PAUSE_REMINDER_AFTER_S`` (cleared when it is switched on). Never raises."""
        try:
            pause = self._pause
            if pause.tail_ended(now):
                tail_end = pause.tail_until
                pause.clear_tail()
                _LOGGER.info("Thermal learning pause ended: zone=%s (after-heat tail over)", self.host.log_id)
                # Announced only when it is news: not when the tail ran out while Home Assistant was down (the Activity
                # row would carry the wrong time), and not while another reason (learning turned off) still excludes.
                late = tail_end is not None and seconds_since(tail_end, now=now) > THERMAL_TAIL_ANNOUNCE_WINDOW_S
                if not late and not (self.exclusion(now) - {REASON_RECAL}):
                    self.host.emit_event(
                        "thermal_learning_pause_ended",
                        {"zone": self.host.title},
                    )
                self.host.spawn(self.host.save_state())
                self.host.update_entities()  # the switch's attributes (excluded / tail_until) changed
            if pause.off_longer_than(now, PAUSE_REMINDER_AFTER_S):
                self._raise_reminder(pause.off_since or now)
            elif pause.enabled:
                self._clear_reminder()  # idempotent: also removes a stale notice from an earlier run
            elif self._reminded:
                self._clear_reminder()
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("thermal learning tick failed", exc_info=True)

    def _issue_id(self) -> str:
        return f"{ISSUE_THERMAL_LEARNING_PAUSED}_{self.host.entry_id or 'default'}"

    def _raise_reminder(self, since: datetime) -> None:
        """The zone's Repairs reminder that Thermal learning has been off for over a week (Issue #1545). One issue per
        zone, ignorable (never fixable: the switch is the fix), persistent; created once per pause."""
        if self._reminded:
            return
        self._reminded = True
        try:
            local = dt_util.as_local(since)
            ir.async_create_issue(
                self.host.hass,
                DOMAIN,
                self._issue_id(),
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_THERMAL_LEARNING_PAUSED,
                translation_placeholders={
                    "zone": self.host.title,
                    "date": i18n.render(
                        i18n.Msg("common.date_time", date=i18n.Date(local), time=i18n.Time(local)),
                        i18n.hass_language(self.host.hass),
                    ),
                },
            )
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("Thermal learning Repairs reminder failed", exc_info=True)

    def _clear_reminder(self) -> None:
        """Remove the Repairs reminder (the switch is on again, or the zone is going away). Never raises."""
        self._reminded = False
        try:
            ir.async_delete_issue(self.host.hass, DOMAIN, self._issue_id())
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Thermal learning Repairs reminder removal failed", exc_info=True)
