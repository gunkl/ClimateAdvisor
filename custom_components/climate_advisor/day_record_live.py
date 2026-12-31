"""The day's record and the runs whose minutes it counts, in the running zone.

Occupant view: how long the equipment heated, cooled or only blew today, what that cost, and what the day was like. The
record is closed just before midnight and kept for the Analysis tab and the suggestions.

A run exists only while the thermostat reports heating or cooling, or while it is set to fan only. This part follows
those starts and stops, says when the equipment last ran, and starts and ends the observation learning takes from a run.
Other features write what they own into ``record`` (a pause, an opened window, a skipped setback). It never commands
anything.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .const import (
    BLOWER_OVERRUN_LINK_S,
    CONF_COOL_POWER_KW,
    CONF_ENERGY_RATE,
    CONF_HEAT_POWER_KW,
    OBS_TYPE_HVAC_COOL,
    OBS_TYPE_HVAC_HEAT,
    REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION,
    REJECT_CYCLE_TOO_SHORT,
    REJECT_HVAC_MODE_SWITCH,
)
from .humidity_facts import overcool_humid_from_facts
from .hvac_action import is_hvac_compressor_active, is_session_running, thermostat_reports_running
from .learning import DailyRecord, estimate_daily_cost
from .time_utils import seconds_since
from .timeline_surfaces import timeline_windows
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .classifier import DayClassification
    from .coordinator import ClimateAdvisorCoordinator, _ThermostatNow
    from .engine_inputs import EngineFacts

_LOGGER = logging.getLogger(__name__)

# Issue #1532: cycle exclusions that say the house cannot be learned from, not that something broke.
_STRUCTURAL_CYCLE_REASONS = frozenset({REJECT_CYCLE_TOO_SHORT, REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION})

# Issue #912: session_mode -> (on_since attr name, DailyRecord field name).
# Centralizes the "which mode -> which timer/field" decision so it is made once,
# not re-implemented at each of the turn-on/turn-off/glide/restart-reconciliation
# call sites. heat/cool share the pre-existing hvac_runtime_minutes counter;
# fan_only gets its own counter so a thermostat fan-only run (or WHF-driven
# fan_only state) is never blended into a number that implies the compressor/
# burner ran (see hvac_runtime_minutes vs. thermostat_fan_only_runtime_minutes
# in learning.py's DailyRecord, and automation.py's separate, unrelated WHF
# fan_runtime_minutes counter — these are three physically distinct things).
_RUNTIME_TRACKING: dict[str, tuple[str, str]] = {
    "heat": ("_hvac_on_since", "hvac_runtime_minutes"),
    "cool": ("_hvac_on_since", "hvac_runtime_minutes"),
    "fan_only": ("_thermostat_fan_only_on_since", "thermostat_fan_only_runtime_minutes"),
}

# #1230 R5c: heat/cool also accumulate into a per-mode field so the optional daily cost estimate can use
# each mode's own power rating. hvac_runtime_minutes stays the combined total.
_RUNTIME_MODE_FIELD: dict[str, str] = {
    "heat": "hvac_heat_runtime_minutes",
    "cool": "hvac_cool_runtime_minutes",
}


class DayRecordHost(ZoneHost):
    """What only this part asks of its zone."""

    def indoor_samples(self) -> list[tuple[str, float]]:
        """Today's room readings, oldest first."""
        return self._c._indoor_temp_history

    def outdoor_samples(self) -> list[tuple[str, float]]:
        """Today's outdoor readings, oldest first."""
        return self._c._outdoor_temp_history

    def shown_plan(self) -> Any:
        """The plan of the day as the cards read it, None without one."""
        return self._c.timeline.shown()

    def count_fan_minutes(self) -> None:
        """The fan's minutes up to now go into today's record."""
        if self._c.runtime_today is not None:
            self._c.runtime_today.step_fan()

    def engine_facts(self, now: datetime) -> EngineFacts:
        """The facts the decisions read at ``now``."""
        return self._c.engine_facts(now)


class DayRecordLive(ZonePart):
    """One zone's record of today and the run under way. Event loop only.

    The record keeps its own key and place in the zone's state file, and which day it belongs to is decided there. So
    the coordinator calls ``to_state``, ``restore_today`` and ``async_recover_yesterday`` itself.
    """

    host: DayRecordHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = DayRecordHost(coordinator)
        self.record: DailyRecord | None = None
        self._hvac_on_since: datetime | None = None
        # Issue #912: separate on-since timer + session-mode memory so a thermostat
        # fan_only run is tracked (and reported) distinctly from real heat/cool
        # runtime. self._session_mode persists the mode decided at turn-on
        # (previously only a local variable) so flush-time logic can consult it.
        self._thermostat_fan_only_on_since: datetime | None = None
        self._session_mode: str | None = None
        self._session_entity: str | None = None  # Issue #1546: the source whose run the session is
        # epoch seconds of the last burner/compressor stop (heating/cooling -> anything else), for the blower overrun
        self._last_stop_ts: float | None = None
        self.last_compressor_start_ts: float | None = None  # the same of its last start; None before the first
        self.overrun_fan_linked = False  # the blower period under way belongs to the run before it
        # Issue #1048 change 9: when the equipment last ran, for the comfort stall alert (``comfort_stall``): "heat" /
        # "cool" -> last hvac_action seen. Not persisted.
        self.equipment_last_active: dict[str, datetime] | None = None
        self._structural_warned = False  # Issue #1532: in-memory, once per run (nothing stored)
        self._late_start_done = False  # Issue #96: prevents repeated late-start init

    @property
    def session_mode(self) -> str | None:
        """The run under way: "heat", "cool" or "fan_only"; None while nothing runs."""
        return self._session_mode

    @property
    def session_entity(self) -> str | None:
        """The thermostat whose run it is."""
        return self._session_entity

    def running_since(self, mode: str) -> datetime | None:
        """Since when heating ("heat") or cooling ("cool") runs and is not yet counted; None while it does not."""
        return self._hvac_on_since if self._session_mode == mode else None

    # ---- the record ----

    def to_state(self) -> Any:
        return asdict(self.record) if self.record else None

    def restore_today(self, raw: Any) -> None:
        """Take over the saved record of today."""
        if raw:
            try:
                self.record = DailyRecord.from_dict(raw)
            except (TypeError, KeyError) as err:
                _LOGGER.warning("Failed to restore today's record: %s", err)

    async def async_recover_yesterday(self, raw: Any) -> None:
        """Close yesterday's record, which Home Assistant was not running for at midnight."""
        try:
            recovered = DailyRecord.from_dict(raw)
            self.apply_estimated_cost(recovered)
            self.host.learning.record_day(recovered)
            await self.host.executor_job(self.host.learning.save_state)
            _LOGGER.info("Recovered yesterday's record during startup")
        except (TypeError, KeyError) as err:
            _LOGGER.warning("Failed to recover yesterday's record: %s", err)

    def ensure(self, classification: DayClassification) -> None:
        """Create or roll over today's ``DailyRecord`` if needed (Issue #602).

        Extracted verbatim from the briefing send (now ``_async_plan_day_for_briefing()``) so it can also be called
        from the regular (every-30-min, self-healing per Issue #588) classification
        cycle, not only from the once-daily ``briefing_time`` trigger. Previously
        ``record`` was created ONLY inside that send, which
        bails out early whenever the weather entity has no forecast at that one
        fixed daily moment — silently blocking manual-override detection and every
        other ``record``-gated bookkeeping counter for the rest of that day.
        Idempotent: no-ops when a record for today already exists.
        """
        _today_str = dt_util.now().strftime("%Y-%m-%d")
        if self.record is not None and self.record.date == _today_str:
            # Issue #1211 (O5): the record's flag means "windows were recommended at any point today". It used
            # to be frozen at the day's first classification, so a window opened on a day that only became a
            # windows day later was credited (windows_opened) against a record that said "not recommended".
            if classification.windows_recommended and not self.record.windows_recommended:
                self.record.windows_recommended = True
            return
        # A new day's record starts from zero (the early return above keeps an existing record for today, so nothing
        # is carried over; review FINAL-A A-8 removed the dead "carry the previous record" fields).
        self.record = DailyRecord(
            date=_today_str,
            day_type=classification.day_type,
            trend_direction=classification.trend_direction,
            windows_recommended=classification.windows_recommended,
            window_open_time=(classification.window_open_time.isoformat() if classification.window_open_time else None),
            window_close_time=(
                classification.window_close_time.isoformat() if classification.window_close_time else None
            ),
            # Issue #1544: the mode the zone runs today (the Analysis "HVAC mode" row): never cool on a heat-only zone.
            hvac_mode_recommended=(
                self.host.day_zone_service().shown_mode(classification.hvac_mode) or classification.hvac_mode
            ),
        )
        # Capture raw forecast high/low for weather bias learning
        if self.host.config.get("learning_enabled", True):
            self.record.forecast_high_f = classification.today_high
            # Issue #1211: never train the weather bias from the (outdoor - 15) stand-in.
            self.record.forecast_low_f = None if classification.low_is_estimated else classification.today_low

    def apply_estimated_cost(self, record: DailyRecord) -> None:
        """Fill ``record.estimated_cost`` from the optional energy settings (None when any input is missing)."""
        cfg = self.host.config
        # owner decision 2026-11-13: a thermostat that has never reported heating/cooling has no measured runtime, so
        # its cost is unknown (None) from day one, never a 0.00 that reads as "nothing ran".
        if not self.host.thermostat.reports_runs():
            record.estimated_cost = None
            return
        record.estimated_cost = estimate_daily_cost(
            record.hvac_heat_runtime_minutes,
            record.hvac_cool_runtime_minutes,
            record.hvac_runtime_minutes,
            cfg.get(CONF_ENERGY_RATE),
            cfg.get(CONF_HEAT_POWER_KW),
            cfg.get(CONF_COOL_POWER_KW),
        )

    async def async_close(self) -> None:
        """Finalize the day's record and hand it to learning."""
        if self.record:
            # Compute avg indoor temp from history
            indoor = self.host.indoor_samples()
            if indoor:
                self.record.avg_indoor_temp = round(
                    sum(t for _, t in indoor) / len(indoor),
                    1,
                )
            # Capture observed outdoor high/low for weather bias learning
            outdoor = self.host.outdoor_samples()
            if self.host.config.get("learning_enabled", True) and outdoor:
                observed_temps = [t for _, t in outdoor]
                self.record.observed_high_f = round(max(observed_temps), 1)
                self.record.observed_low_f = round(min(observed_temps), 1)
            # Flush any accumulated runtime for whichever session mode is active.
            # Issue #912: previously an unconditional flush_hvac_runtime() call, which
            # only ever wrote hvac_runtime_minutes — a fan_only session spanning the
            # day rollover would silently lose its tail. flush_runtime() is a
            # strict superset: for heat/cool it does exactly what flush_hvac_runtime()
            # did, and additionally flushes fan_only's own counter when that's the
            # active mode. No-ops safely if no session is active.
            self.flush_runtime(self._session_mode)
            self.host.count_fan_minutes()  # Issue #2066
            # Watchdog: if HVAC ran significantly but no thermal observations were recorded, warn
            if self.record.hvac_runtime_minutes > 30.0 and self.record.thermal_session_count == 0:
                # Issue #1775: the heating/cooling cycle path logs "Thermal HVAC cycle excluded" (one line per
                # cycle, with its reason); name the reasons of today's cycles instead of an unrelated log line.
                _excl = self.host.cycles.exclusions_for_day(self.record.date)
                _excl_txt = ", ".join(f"{c} x{n}" for c, n in sorted(_excl.items(), key=lambda kv: (-kv[1], kv[0])))
                # Issue #1532: when EVERY exclusion today is structural (the sensor's resolution or the runs' length
                # cannot identify a rate) nothing is broken and it repeats every night, so say so, warn on the first
                # such day of this run only, then log at INFO. Any other reason, or none recorded, stays a WARNING.
                if _excl and all(c in _STRUCTURAL_CYCLE_REASONS for c in _excl):
                    _structural_fmt = (
                        "Thermal learning watchdog: %.1f min HVAC runtime today but zero thermal observations"
                        " recorded; every cycle excluded today is structural, not a fault (%s): the thermostat's"
                        " sensor resolution or the length of the runs cannot identify a rate. %s"
                    )
                    _first = not self._structural_warned
                    self._structural_warned = True
                    _LOGGER.log(
                        logging.WARNING if _first else logging.INFO,
                        _structural_fmt,
                        self.record.hvac_runtime_minutes,
                        _excl_txt,
                        "Warned once; later days of this run log this at INFO." if _first else "Logged at INFO.",
                    )
                else:
                    _LOGGER.warning(
                        "Thermal learning watchdog: %.1f min HVAC runtime today but zero thermal"
                        " observations recorded; cycles excluded today: %s — see the 'Thermal HVAC cycle excluded'"
                        " lines in the HA log for each cycle's reason",
                        self.record.hvac_runtime_minutes,
                        _excl_txt or "none recorded",
                    )
                self.host.emit_event(
                    "thermal_learning_no_observations",
                    {
                        "cycle_exclusions": _excl,
                        "hvac_runtime_minutes": round(self.record.hvac_runtime_minutes, 1),
                        "thermostat_fan_only_runtime_minutes": round(
                            self.record.thermostat_fan_only_runtime_minutes, 1
                        ),
                        "thermal_session_count": self.record.thermal_session_count,
                    },
                )
            self.apply_estimated_cost(self.record)
            self.host.learning.record_day(self.record)
            await self.host.executor_job(self.host.learning.save_state)
            _LOGGER.info("Day record saved for learning")

        self.record = None

    def drop_lost_session(self) -> None:
        """At the change of day: a run that goes on is kept, one whose end was missed is dropped."""
        # Issue #1241: a session still running at 23:59 carries over. The flush above already credited
        # today's part and reset its timer to now, so the rest lands in tomorrow's record (and the live
        # getters keep counting). Clearing it here dropped every post-rollover minute. The clear was also
        # the only daily bound on a session whose off-edge was missed, so keep that: drop the session
        # unless the thermostat still reports it running by the same rule the session edges use.
        if self._session_mode is not None and not self._session_still_running():
            _LOGGER.info(
                "Day rollover: thermostat no longer reports the %s session running; ending it (Issue #1241)",
                self._session_mode,
            )
            self._session_mode = None
            self._session_entity = None
        if self._session_mode is None:
            self._hvac_on_since = None
            self._thermostat_fan_only_on_since = None

    # ---- the minutes ----

    def _start_runtime_timer(self, mode: str) -> None:
        """Start (or restart) the on-since timer for a tracked session mode.

        Issue #912: single entry point for the four call sites (turn-on, glide,
        restart reconciliation) that need to arm the correct timer for
        ``mode`` — see ``_RUNTIME_TRACKING``.
        """
        on_since_attr, _field = _RUNTIME_TRACKING[mode]
        setattr(self, on_since_attr, dt_util.now())

    def flush_runtime(self, mode: str | None) -> None:
        """Flush accumulated runtime for ``mode`` into today's record.

        Issue #912: generic replacement for a mode-blind flush — looks up the
        correct on-since attribute and ``DailyRecord`` field via
        ``_RUNTIME_TRACKING`` rather than always writing ``hvac_runtime_minutes``.
        No-ops silently if ``mode`` is ``None`` or not a tracked mode (e.g. a
        session that never resolved a mode).
        """
        if mode not in _RUNTIME_TRACKING:
            return
        on_since_attr, field = _RUNTIME_TRACKING[mode]
        on_since = getattr(self, on_since_attr)
        if on_since and self.record:
            now = dt_util.now()
            elapsed = seconds_since(on_since, now=now) / 60.0
            setattr(self.record, field, getattr(self.record, field) + elapsed)
            split_field = _RUNTIME_MODE_FIELD.get(mode)
            if split_field:
                setattr(self.record, split_field, getattr(self.record, split_field) + elapsed)
            if mode == "cool" and self._overcool_humid_now(now):
                # Issue #1695: reported cooling while the house was humid by the verdict humid overcool engages on (the
                # 5-minute dew-point tick flushes a running cool session before taking its sample, so each slice gets
                # the verdict it ran under).
                self.record.hvac_cool_humid_runtime_minutes += elapsed
            setattr(self, on_since_attr, now)  # Reset to now for continued tracking

    def _overcool_humid_now(self, now: datetime) -> bool:
        """Whether humid overcool would call the house humid at ``now`` (Issue #1695): the one reader the decision
        uses (``humidity_facts.overcool_humid_from_facts`` on the zone's ``engine_facts``: the overcool humid
        latch, on at a 60 °F indoor dew point, off at or below 58 °F). Unknown or unreadable = not humid."""
        try:
            return overcool_humid_from_facts(self.host.engine_facts(now))[0]
        except Exception:  # noqa: BLE001 - runtime accounting must never break on a humidity read
            _LOGGER.debug("humid overcool verdict for runtime split failed", exc_info=True)
            return False

    def flush_hvac_runtime(self) -> None:
        """Flush accumulated heat/cool HVAC runtime to today's record.

        Issue #912: thin named wrapper kept so existing call sites/tests that
        reference ``flush_hvac_runtime()`` by name don't need to change — real
        work now lives in the generic ``flush_runtime()``. Only
        flushes when the active session is heat or cool; a fan_only session's
        runtime is flushed separately (see the fan_only-specific call sites).
        """
        if self._session_mode in ("heat", "cool"):
            self.flush_runtime(self._session_mode)

    def _runtime_today(self, mode: str) -> float:
        """Return today's accumulated runtime (minutes) for a tracked session mode.

        Issue #912: adds the accumulated base runtime from today's record to the
        elapsed time of any session of ``mode`` currently in progress — the same
        "live, not just last-flushed" guarantee ``hvac_runtime_today()``
        (Issue #464) already provided for heat/cool, generalized so
        ``thermostat_fan_only_runtime_today()`` gets it for free.
        """
        on_since_attr, field = _RUNTIME_TRACKING[mode]
        base = getattr(self.record, field) if self.record is not None else 0.0
        on_since = getattr(self, on_since_attr)
        if on_since is not None:
            base += seconds_since(on_since, now=dt_util.now()) / 60.0
        return round(base, 1)

    def hvac_runtime_today(self) -> float:
        """Return today's heat/cool HVAC runtime in minutes, computed live (Issue #464).

        `coordinator.data[ATTR_HVAC_RUNTIME_TODAY]` is only refreshed once per
        update cycle (up to ~30 min stale) — this method is the single source of
        truth for consumers that need the current value right now (AI context
        builders previously hand-copied this exact formula for that reason).
        Adds the accumulated base runtime from today's record to the elapsed
        time of any HVAC session currently in progress. Thin wrapper over
        ``_runtime_today()`` (Issue #912) — "heat" and "cool" share the
        same tracked tuple, so either key returns the identical value.
        """
        return self._runtime_today("heat")

    def thermostat_fan_only_runtime_today(self) -> float:
        """Return today's thermostat fan_only runtime in minutes, computed live.

        Issue #912: mirrors ``hvac_runtime_today()`` but for fan_only
        sessions — kept as a physically distinct counter from both
        ``hvac_runtime_minutes`` (true compressor/burner runtime) and
        ``automation.py``'s unrelated WHF ``fan_owner.get_fan_runtime_minutes()``.
        """
        return self._runtime_today("fan_only")

    # ---- the run under way ----

    async def async_follow_run(self, old_state: Any, new_state: Any, *, entity: str | None = None) -> None:
        """HVAC runtime tracking via hvac_action (preferred) or mode: on/off/glide edges of the session.

        Starts/flushes the runtime timer and opens/ends the heat/cool thermal observation at the thermostat's
        real edges. Called by ``_async_thermostat_changed`` ahead of the startup-coalescing return (Issue #1286).
        """
        new_action = new_state.attributes.get("hvac_action", "").lower()
        old_action = old_state.attributes.get("hvac_action", "").lower()
        self._note_thermostat_action(
            old_action, new_action, entity=entity if entity is not None else getattr(new_state, "entity_id", None)
        )

        # Owner decision 2026-11-13 ("Never, remove it."): a heating or cooling run exists ONLY when the thermostat
        # reports hvac_action heating/cooling. The #93 mode fallback (a mode selected and hvac_action fan / missing
        # counted as running) and its #1240 refinement are superseded: a fan, a missing hvac_action or a selected
        # mode is never a run. The thermostat's fan_only session (#912) is unchanged: mode fan_only and not idle.
        was_running = is_session_running(old_state.state, old_action)
        is_running = is_session_running(new_state.state, new_action)
        # Issue #986: CA's own fan or natural ventilation is never the thermostat's fan_only session.
        if (
            is_running
            and not is_hvac_compressor_active(new_action)
            and (self.host.engine.fan_owner.active or self.host.engine._natural_vent_active)
        ):
            is_running = False

        _LOGGER.info(
            "_async_thermostat_changed: hvac action=%s was_running=%s is_running=%s",
            new_action,
            was_running,
            is_running,
        )
        self.host.cycles.thermostat_event(old_state, new_state, was_running, is_running)  # Issue #1512
        # Issue #1546: one HVAC session at a time, owned by the source that started it; its runtime and thermal
        # observation end on that source's own edge. Another source's edges never start or end it.
        _entity = entity if entity is not None else getattr(new_state, "entity_id", None)
        _owner = self._session_entity
        if (
            _owner is not None
            and isinstance(_entity, str)
            and _entity != _owner
            and self.host.sources.router is not None
        ):
            return

        if not was_running and is_running:
            # HVAC just turned on — determine session_mode from hvac_action or hvac_mode
            action = new_action
            if action == "heating":
                session_mode = "heat"
            elif action == "cooling":
                session_mode = "cool"
            elif new_state.state == "fan_only":
                session_mode = "fan_only"
            else:
                session_mode = None
            # Issue #912: store the resolved mode and start the correctly-scoped timer
            # via _RUNTIME_TRACKING, instead of unconditionally setting _hvac_on_since
            # (which blended fan_only runtime into hvac_runtime_minutes). Only heat/cool
            # start a thermal observation — a fan_only session is not compressor/burner
            # activity and must never be recorded as an OBS_TYPE_HVAC_COOL observation.
            self._session_mode = session_mode
            self._session_entity = _entity if isinstance(_entity, str) else None
            if session_mode in _RUNTIME_TRACKING:
                self._start_runtime_timer(session_mode)
            # Issue #1234: a phantom session (mode change while hvac_action reads idle/off) never reaches
            # here since #1240 gates is_running on is_hvac_action_reported_idle, so it opens no observation
            # and no swing sample; the real hvac_action edge starts the observation.
            if session_mode in ("heat", "cool"):
                await self.host.observations.start_hvac(session_mode)
        elif was_running and not is_running:
            # HVAC just turned off — flush runtime (whichever mode was active) and end
            # active phase
            self.flush_runtime(self._session_mode)
            for _hvac_ot in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                self.host.observations.end_hvac(_hvac_ot)
            self._hvac_on_since = None
            self._thermostat_fan_only_on_since = None
            self._session_mode = None
            self._session_entity = None
            self.host.spawn(self.host.save_state())
        elif was_running and is_running and old_action != new_action:
            # heat_cool mode: hvac_action switched heating↔cooling mid-session
            if is_hvac_compressor_active(old_action) and is_hvac_compressor_active(new_action):
                _LOGGER.info(
                    "heat_cool mid-session switch %s → %s: abandoning current event",
                    old_action,
                    new_action,
                )
                for _hvac_ot in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                    self.host.observations.abandon(
                        _hvac_ot, "heat_cool mode switch mid-session", reason_code=REJECT_HVAC_MODE_SWITCH
                    )
                new_session_mode = "heat" if new_action == "heating" else "cool"
                self._glide_session_mode(new_session_mode)
                await self.host.observations.start_hvac(new_session_mode)
            elif (
                old_state.state != new_state.state
                and old_state.state in _RUNTIME_TRACKING
                and new_state.state in _RUNTIME_TRACKING
            ):
                # Issue #912: hvac_action distinguished old vs. new (e.g. "" vs. "fan")
                # but neither side is a running heat/cool action, so the inner branch
                # above didn't apply — this is a heat/cool <-> fan_only glide instead.
                self._glide_session_mode(new_state.state)
        elif (
            was_running
            and is_running
            and old_action == new_action
            and old_state.state != new_state.state
            and old_state.state in _RUNTIME_TRACKING
            and new_state.state in _RUNTIME_TRACKING
        ):
            # Issue #912: in-place mode change among tracked modes (heat/cool/fan_only)
            # where hvac_action gave no distinguishing signal at all on either side (both
            # sides fell back to state-based was_running/is_running detection above), so
            # no on/off edge was ever detected for this transition. Most common case: a
            # thermostat whose hvac_action doesn't reliably report during a post-heat-
            # cycle fan_only purge.
            self._glide_session_mode(new_state.state)

    def _glide_session_mode(self, new_mode: str) -> None:
        """Handle an in-place session-mode change with no intervening off-edge.

        Issue #912: a thermostat can move directly between heat/cool/fan_only
        (e.g. a post-heat-cycle fan_only purge) without ``hvac_action``/state
        ever passing through an "off" edge that the turn-on/turn-off branches
        would catch. Without this, the old mode's on-since timer keeps
        accumulating indefinitely under the wrong ``DailyRecord`` field — the
        most likely literal source of Issue #912's reported false runtime.
        No-ops if the mode didn't actually change.

        Observation continuity (Issue #912 follow-up): when the mode being left
        is ``"heat"`` or ``"cool"``, end its in-progress thermal observation the
        exact same way the real turn-off path does — by calling
        ``observations.end_hvac()`` for both HVAC observation types (mirrors
        the ``was_running and not is_running`` branch in
        ``_async_thermostat_changed``). That call commits (or rejects with a code) the run
        at this edge, using the indoor reading now — the glide is the off edge for
        the mode being left (Issue #1512). It is a no-op if the observation
        was already ended/abandoned elsewhere (e.g. the heat<->cool mid-session
        switch branch, which abandons explicitly before calling this). Gliding
        back INTO heat/cool later does not resume anything here — a fresh
        observation starts normally through the real turn-on path, exactly as
        if it were a new session; this method deliberately never calls
        ``observations.start_hvac()``.
        """
        old_mode = self._session_mode
        if old_mode == new_mode:
            return
        _LOGGER.info(
            "HVAC session mode glide %s -> %s (no off-edge) — splitting runtime tracking",
            old_mode,
            new_mode,
        )
        self.flush_runtime(old_mode)
        if old_mode in _RUNTIME_TRACKING:
            # Issue #912 follow-up (Toolsmith regression find): flush_runtime()
            # resets on_since to `now` rather than `None` — correct for its other call
            # site (a same-mode periodic flush that keeps a session running), wrong here
            # since the OLD mode's session has actually ended. Left uncleared, the old
            # mode's live getter (e.g. hvac_runtime_today()) keeps adding elapsed
            # time on top of the already-flushed total for the rest of the new mode's
            # session — a milder recurrence of the exact false-runtime bug this issue
            # exists to fix, in the live getter instead of the persisted field. Mirrors
            # the explicit `self._hvac_on_since = None` the real turn-off path already
            # does after its own flush.
            old_on_since_attr, _ = _RUNTIME_TRACKING[old_mode]
            setattr(self, old_on_since_attr, None)
        if old_mode in ("heat", "cool"):
            for _hvac_ot in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                self.host.observations.end_hvac(_hvac_ot)
        self._session_mode = new_mode
        self._start_runtime_timer(new_mode)

    async def async_start_session_if_running(self, thermostat: _ThermostatNow) -> None:
        """Count a heating or cooling run that was already going when Home Assistant started."""
        # Issue #96 Root Cause D: Late-start thermal session for HVAC running at HA startup.
        # _hvac_on_since is only set via state transitions in _async_thermostat_changed.
        # If HA restarts mid-HVAC-session, no transition fires and thermal obs are skipped.
        if (
            thermostat.run_state is not None
            and is_hvac_compressor_active(thermostat.hvac_action)
            and self._hvac_on_since is None
            and not self._late_start_done
        ):
            self._late_start_done = True
            await self._async_start_late_session(thermostat.run_state, entity=thermostat.run_entity)

    async def _async_start_late_session(self, climate_state: Any, *, entity: str | None = None) -> None:
        """Late-start HVAC session when HA restarted mid-session (Issue #96).

        Sets session start from current time. The thermal observation covers only the
        post-restart portion, by design (Issue #1437): the part of the run before the
        restart is never learned from. In-flight observations are not persisted, and
        resuming one would fit a curve across the blind gap while HA was down, during
        which the thermostat kept running and CA cannot see whether the run stopped and
        restarted. A shorter clean observation beats a longer contaminated one.
        Called from _async_update_data() on first update if HVAC is already running.
        """
        action = climate_state.attributes.get("hvac_action", "").lower()
        # owner decision 2026-11-13: only a reported heating/cooling (or the fan_only session) is a session
        if action == "heating":
            session_mode = "heat"
        elif action == "cooling":
            session_mode = "cool"
        elif climate_state.state == "fan_only":
            session_mode = "fan_only"
        else:
            session_mode = None
        _LOGGER.warning(
            "Late-start HVAC session initialized: mode=%s (HVAC was running at HA startup — "
            "session duration will be shorter than actual)",
            session_mode,
        )
        # Issue #912: resolve session_mode before arming any timer so a restart mid
        # fan_only session reconciles into thermostat_fan_only_runtime_minutes, not
        # hvac_runtime_minutes — previously _hvac_on_since was set unconditionally here
        # regardless of mode.
        self._session_mode = session_mode
        _owner = entity if entity is not None else getattr(climate_state, "entity_id", None)
        self._session_entity = _owner if isinstance(_owner, str) else None  # Issue #1546
        if session_mode in _RUNTIME_TRACKING:
            self._start_runtime_timer(session_mode)
        if session_mode in ("heat", "cool"):
            self.host.cycles.start_midrun(session_mode, climate_state)
            await self.host.observations.start_hvac(session_mode)

    def _session_still_running(self) -> bool:
        """Whether the thermostat's current state shows the tracked session running (Issue #1241).

        Applies the session-edge rule of ``_async_thermostat_changed`` to the live state, so a session
        is kept only when an edge with this state on both sides would keep it running. An unreadable
        thermostat counts as not running.
        """
        _owner = self._session_entity  # Issue #1546: the source whose run the session is
        state = self.host.hass.states.get(
            _owner if _owner and self.host.sources.router is not None else self.host.controlled_thermostat()
        )
        if state is None:
            return False
        ae = self.host.engine
        return thermostat_reports_running(
            state.state,
            str(state.attributes.get("hvac_action", "")).lower(),
            ca_ventilating=bool(ae.fan_owner.active or ae._natural_vent_active),
        )

    # ---- when it last ran ----

    def note_equipment_activity(self, *actions: Any, now: datetime | None = None) -> None:
        """Stamp "heating/cooling equipment was active" for the direction(s) in ``actions``.

        The per-direction runtime signal the comfort stall alert needs (Issue #1048 change 9).
        ``hvac_runtime_minutes`` sums heat and cool and is only flushed at session end, so it
        cannot answer "has heating run recently?"; this records the last equipment-active
        ``hvac_action`` per direction instead. Only ``hvac_action`` counts (a thermostat
        mode of heat/cool says nothing about the equipment).
        """
        for action in actions:
            direction = {"heating": "heat", "cooling": "cool"}.get(action.lower()) if isinstance(action, str) else None
            if direction is None:
                continue
            if self.equipment_last_active is None:
                self.equipment_last_active = {}
            stamp = now or dt_util.now()
            self.equipment_last_active[direction] = stamp
            # Issue #1073 (S4): ONE "last ran" source. This event-driven stamp (every thermostat
            # hvac_action event) also feeds the engine's persisted ISO fields, which the 30-min
            # cycle writer in _async_update_data() otherwise only refreshes at cycle grain. The
            # engine's minutes_since_equipment_ran() reads those fields (restored after restart).
            ae = getattr(self.host, "engine", None)
            if ae is not None:
                ae.heat_or_cool.note_equipment_ran(direction, stamp)
                # Issue #1194 (a): the thermostat starting after an offset raise is the loop's actuation feedback.
                ae.steering.note_remote_offset_actuation(direction, stamp)
        # Issue #1872 (review B#5): the heating-run record (recent-heating start guard) is fed from this hook, for the
        # whole zone: with two sources what any of them does (zone_hvac_action), else the reported action (the first
        # argument is the new one). Only hvac_action counts.
        ae = getattr(self.host, "engine", None)
        if ae is not None and actions:
            zone = ae.zone_hvac_action() if self.host.sources.router is not None else actions[0]
            if isinstance(zone, str) and zone:
                ae.radiator.note_heating_state(zone.lower() == "heating", now or dt_util.now())

    def note_equipment_running(self, hvac_mode: str, hvac_action: str) -> None:
        """Mention a heat_cool thermostat, and stamp when heating, cooling and the fan were last seen running."""
        # Issue #968: CA never commands heat_cool (no write call site does), so this is
        # visibility only, not an error — CA's comfort-band/classification logic doesn't
        # actively drive a dual-setpoint band, and this is useful diagnostic context when
        # the entity's live mode is externally set to heat_cool (e.g. by the user or
        # another automation). Rate-limited like other state-observation logs in this file.
        if (
            hvac_mode == "heat_cool"
            and self.host.engine
            and not self.host.engine._recent_duplicate("heat_cool_mode_observed", (hvac_mode,), window_seconds=3600)
        ):
            _LOGGER.info(
                "Thermostat is in heat_cool mode — CA does not actively drive a dual-setpoint "
                "band and will not participate until the mode changes"
            )
        # Issue #835: track last-heating/last-cooling timestamps for the
        # hvac_fan_restrict_mode guard in fan_owner.activate() — the only per-cycle
        # ground-truth read of hvac_action, so this piggybacks on it rather than
        # polling separately.
        # Issue #843: same piggyback pattern, extended to fan/nat-vent activity
        # for the comfort-family FSM's recency-gated deadband. Issue #1443: the engine owns and
        # persists these stamps; this cycle only reports what it read.
        if self.host.engine:
            self.host.engine.heat_or_cool.note_cycle_activity(hvac_action, dt_util.now())
            if self.host.sources.router is not None:  # Issue #1546: each source's heating / cooling is stamped
                for _src in self.host.sources.states():
                    _act = str(_src.attributes.get("hvac_action", "") or "")
                    if _act and _act.lower() != str(hvac_action).lower():
                        self.host.engine.heat_or_cool.note_cycle_activity(_act, dt_util.now())

    def _note_thermostat_action(self, old_action: str, new_action: str, *, entity: str | None = None) -> None:
        """Note a heating/cooling report (for the no-report notice), and stamp each start and stop (Issue #1512).

        Issue #1546: the no-report watch is the main thermostat's (its learning); a second source's reports (``entity``
        another thermostat) never count as the main one reporting."""
        _main = self.host.config.get("climate_entity")
        _other_source = isinstance(entity, str) and entity != _main and self.host.sources.router is not None
        if not _other_source and (is_hvac_compressor_active(old_action) or is_hvac_compressor_active(new_action)):
            self.host.thermostat.note_run_reported()
        if is_hvac_compressor_active(old_action) and not is_hvac_compressor_active(new_action):
            self._last_stop_ts = dt_util.now().timestamp()
        if is_hvac_compressor_active(new_action) and not is_hvac_compressor_active(old_action):
            self.last_compressor_start_ts = dt_util.now().timestamp()
        # the blower period now starting is linked to the stop just before it (kept for the whole period)
        if new_action == "fan" and old_action != "fan":
            self.overrun_fan_linked = is_hvac_compressor_active(old_action) or self.blower_overrun_recent()
        elif new_action != "fan":
            self.overrun_fan_linked = False

    def blower_overrun_recent(self) -> bool:
        """The burner/compressor stopped within ``BLOWER_OVERRUN_LINK_S``: a ``fan`` now is the run's overrun."""
        ts = self._last_stop_ts
        if not isinstance(ts, int | float) or isinstance(ts, bool):
            return False
        return 0.0 <= dt_util.now().timestamp() - float(ts) <= BLOWER_OVERRUN_LINK_S

    # ---- the Analysis columns ----

    def yesterday(self) -> dict | None:
        """Return yesterday's learning record, if available."""
        yesterday_str = (dt_util.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        return self.host.learning.get_record_by_date(yesterday_str)

    def so_far(self) -> dict[str, Any]:
        """Today so far, for the Analysis "Today" column (internal degrees F, like the daily records).

        The record's ``windows_recommended`` latches "recommended at any point today" (compliance credit, #1211 O5)
        and its high/low, average and observed extremes fill only at end of day; this says what holds NOW: the live
        window answer, the forecast's own answer, the window periods the plan still holds for today, and the outdoor
        extremes and indoor average seen so far. Never raises (a failure drops the block)."""
        try:
            c = self.host.classification
            out: dict[str, Any] = {
                "windows_recommended_now": bool(c.windows_recommended) if c else None,
                "forecast_windows_recommended": bool(c.forecast_windows_recommended) if c else None,
                "day_type": c.day_type if c else None,
            }
            tl = self.host.shown_plan()
            today = dt_util.now().date()
            periods = (
                [(a, b) for a, b in timeline_windows(tl, today).periods if a is not None] if tl is not None else []
            )
            out["plan_windows"] = [[a.time().isoformat(), b.time().isoformat() if b else None] for a, b in periods]
            outs = [t for _, t in (self.host.outdoor_samples() or [])]
            ins = [t for _, t in (self.host.indoor_samples() or [])]
            out["observed_high_f"] = round(max(outs), 1) if outs else None
            out["observed_low_f"] = round(min(outs), 1) if outs else None
            out["avg_indoor_f"] = round(sum(ins) / len(ins), 1) if ins else None
            return out
        except Exception:  # noqa: BLE001 - display only
            _LOGGER.debug("today so far (Analysis) failed", exc_info=True)
            return {}
