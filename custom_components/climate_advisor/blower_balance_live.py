"""Blower balancing, live: watches the blower, measures each blower-only run, runs the tests and the balancing runs
(Issue #1587, steps 4 and 5).

Occupant view: with **Blower Balancing Learning** on (the default) and rooms that balance, Climate Advisor learns
whether running the furnace blower on its own evens out the rooms, from every blower-only run (the thermostat's own
after-run fan, Fan Minimum Runtime, your own automations, its own balancing runs) and from short tests it runs while
the home is away (or also at home with **Blower Tests While Home** on). The verdicts show on the Rooms panel and in the
``blower_balance`` attribute of the zone's Fan Status sensor. With **Blower Balancing Runs** on too (the default), while
someone is home and the verdict for the situation now is "helps", it runs the blower when the rooms drift apart (step
5), and ``binary_sensor.<zone>_blower_would_help_balance`` says when that would help, whatever the runs switch says.
Rules and numbers: ``blower_learning.py``; spec: ``docs/rooms-spec.md`` (Release 5, steps 4 and 5).

One ``BlowerBalanceLive`` per zone, owned by the coordinator (``coordinator._blower_balance_live()``). It steps on the
coordinator's 5-minute tick and on every change of the zone's thermostats; each step samples the zone (the spread, the
blower, heating/cooling, a window, the fireplace), feeds ``RunObserver`` and decides about a balancing run or a test
(one blower run at a time, ``self.run``). Either commands the forced-air thermostat's blower through
``fan_owner.command_blower_trial`` (a fan-only command, like the fireplace circulation). A test ends after
``TRIAL_LENGTH_S``, a balancing run once the spread is under ``balance_stop_f`` or after ``BALANCE_MAX_S``; both end
earlier when heating or cooling starts, a fire is lit, a fan rule starts blocking the blower or the person changes the
blower themselves (then it is theirs and is left alone). Never raises into Home Assistant.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import room_targets
from .blower_handoff import BlowerHandoff, OffStep
from .blower_learning import (
    AFTER_RUN_WINDOW_S,
    BALANCE_MAX_S,
    BLOCK_FAN_RESTRICTION,
    BLOCK_FIREPLACE,
    BLOCK_HUMID_AIR,
    BLOCK_OUTDOOR_AIR,
    OCC_AWAY,
    OCC_HOME,
    OCC_VACATION,
    SEASON_COOLING,
    SEASON_HEATING,
    SINCE_AFTER_RUN,
    SINCE_UNDER_30,
    SOURCE_AFTER_RUN,
    SOURCE_BALANCE,
    SOURCE_MIN_RUNTIME,
    SOURCE_OTHER,
    SOURCE_TRIAL,
    TRIAL_LENGTH_S,
    TRIAL_MAX_HOME_PER_DAY,
    VERDICT_MIN_RUNS,
    BalanceInputs,
    BlowerBalanceStore,
    RoomInput,
    RunObserver,
    Sample,
    TrialInputs,
    WouldHelp,
    balance_refusal,
    balance_stop_f,
    context_key,
    parse_context_key,
    relative_spread_f,
    season_of,
    since_bucket,
    tests_unfinished,
    trial_refusal,
    verdict_summary,
    would_help,
)
from .const import OCCUPANCY_AWAY, OCCUPANCY_VACATION
from .engine_inputs import decide, decide_sync
from .fan_mode_resolver import is_thermostat_fan_physically_active, resolve_fan_mode_command
from .room_tracker import read_room_temps_f
from .rooms import stored_rooms
from .schedule_times import _in_sleep_window
from .time_utils import seconds_since

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

_HVAC_RUNNING = frozenset({"heating", "cooling", "preheating", "defrosting"})

KIND_TRIAL = "trial"
KIND_BALANCE = "balance"
_KIND_NAMES = {KIND_TRIAL: "Blower test", KIND_BALANCE: "Blower balancing run"}
# The ``why`` values of those events that Activity words differently (every other one is an ordinary end).
WHY_RELEASED = "released"  # the person changed the blower
WHY_OFF_UNCONFIRMED = "off_unconfirmed"  # the thermostat never confirmed the blower-off


@dataclass
class _BlowerRun:
    """Climate Advisor's own blower run in progress: a test (``KIND_TRIAL``) or a balancing run (``KIND_BALANCE``)."""

    entity: str
    on_value: str
    started: datetime
    home: bool
    context: str
    kind: str = KIND_TRIAL

    @property
    def length_s(self) -> float:
        return BALANCE_MAX_S if self.kind == KIND_BALANCE else TRIAL_LENGTH_S

    @property
    def until(self) -> datetime:
        return self.started + timedelta(seconds=self.length_s)


class BlowerBalanceLive:
    """The zone's blower balancing learning (see the module docstring)."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self._co = coordinator
        self.store = BlowerBalanceStore()
        self.observer = RunObserver()
        self.run: _BlowerRun | None = None
        self._handoff = BlowerHandoff()  # whose blower it is, and the blower-off still owed
        self._end_cancel: Callable[[], None] | None = None
        self._hvac_was_running: bool | None = None
        self._last_refusal: str | None = None
        self._last_trial_result: str | None = None
        self._stepping = False
        self._again: str | None = None
        # step 5: when the last balancing run ended (in memory: after a restart the next run may start straight away),
        # whether the "would help" signal was on, and the entities listening to it
        self._last_balance_end: datetime | None = None
        self._help_on = False
        self._help_listeners: list[Callable[[], None]] = []
        self._balance_refusal: str | None = None

    @property
    def trial(self) -> _BlowerRun | None:
        """The blower test in progress (None while none runs, or while a balancing run runs)."""
        run = self.run
        return run if run is not None and run.kind == KIND_TRIAL else None

    @property
    def balancing(self) -> _BlowerRun | None:
        """The balancing run in progress, or None."""
        run = self.run
        return run if run is not None and run.kind == KIND_BALANCE else None

    # ------------------------------------------------------------------ settings and facts

    def _config(self) -> Mapping[str, Any]:
        config = getattr(self._co, "config", None)
        return config if isinstance(config, Mapping) else {}

    def settings(self) -> room_targets.BlowerSettings:
        return room_targets.blower_settings(self._config())

    def _rooms(self) -> list[dict[str, Any]]:
        return stored_rooms(self._config())

    def blower_thermostat(self) -> str | None:
        """The forced-air thermostat (with two thermostats, the forced-air one only), or None."""
        engine = getattr(self._co, "automation_engine", None)
        if engine is None:
            return None
        try:
            entity = engine.fan_owner.forced_air_thermostat()
        except Exception:  # noqa: BLE001 - a partly built engine: no blower
            return None
        return entity if isinstance(entity, str) and entity else None

    def _fan_values(self, entity: str) -> tuple[str | None, str | None]:
        """The thermostat's ``(on, off)`` fan_mode values, None for one it cannot express."""
        state = self._co.hass.states.get(entity)
        modes = list(state.attributes.get("fan_modes") or []) if state is not None else []
        profile = self._co.automation_engine._fan_profile_for(entity)
        return (
            resolve_fan_mode_command(modes, "on", profile=profile),
            resolve_fan_mode_command(modes, "off", profile=profile),
        )

    def applies(self) -> bool:
        """Learning applies: the switch is on, the zone has rooms and a forced-air thermostat."""
        return self.settings().learning and bool(self._rooms()) and self.blower_thermostat() is not None

    def _thermostats(self) -> list[str]:
        """Every thermostat of the zone (heating or cooling on any of them is not "idle")."""
        main = str(self._config().get("climate_entity") or "")
        out = [main] if main else []
        router = getattr(self._co.automation_engine, "source_router", None)
        for entity in getattr(router, "sources", ()) or ():
            if isinstance(entity, str) and entity and entity not in out:
                out.append(entity)
        blower = self.blower_thermostat()
        if blower is not None and blower not in out:
            out.append(blower)
        return out

    def _hvac_running(self) -> tuple[bool, str | None]:
        """``(running, mode)``: heating or cooling on any of the zone's thermostats, and which (heat / cool)."""
        for entity in self._thermostats():
            state = self._co.hass.states.get(entity)
            action = str(state.attributes.get("hvac_action") or "").lower() if state is not None else ""
            if action in _HVAC_RUNNING:
                return True, "cool" if action == "cooling" else "heat"
        return False, None

    def _blower_on(self, entity: str) -> bool:
        state = self._co.hass.states.get(entity)
        if state is None or state.state in ("unavailable", "unknown"):
            return False
        return is_thermostat_fan_physically_active(
            str(state.attributes.get("fan_mode") or ""),
            str(state.attributes.get("hvac_action") or ""),
            self._co.automation_engine._fan_profile_for(entity),
        )

    def _reads_on(self, entity: str, on_value: str | None) -> bool | None:
        """Whether the thermostat's fan mode reads the run's value; None while it cannot be read (a thermostat dropping
        out is not the person changing the blower)."""
        state = self._co.hass.states.get(entity)
        fan_mode = state.attributes.get("fan_mode") if state is not None else None
        if state is None or state.state in ("unavailable", "unknown") or not fan_mode:
            return None
        return str(fan_mode) == on_value

    def _occupancy(self) -> str:
        mode = getattr(self._co, "_occupancy_mode", None)
        if mode == OCCUPANCY_VACATION:
            return OCC_VACATION
        if mode == OCCUPANCY_AWAY:
            return OCC_AWAY
        return OCC_HOME

    def _windows_open(self) -> bool:
        try:
            return bool(self._co.openings.any_open())
        except Exception:  # noqa: BLE001 - no sensors resolved yet: closed
            return False

    def _fire(self) -> bool:
        try:
            return bool(self._co.fireplace.burning)
        except Exception:  # noqa: BLE001 - no fireplace known: no fire
            return False

    def _main_f(self) -> float | None:
        try:
            value = self._co.readings.indoor_reading().primary_value
        except Exception:  # noqa: BLE001 - an unreadable main sensor: no spread
            return None
        return float(value) if isinstance(value, (int, float)) else None

    def _fire_room_left_out(self) -> str | None:
        """Issue #1920: the fireplace room's id while the fire burns and its heat fades, else None."""
        try:
            room_id = self._co.fireplace.excluded_room_id()
        except Exception:  # noqa: BLE001 - no fireplace room known: every room counts
            return None
        return room_id if isinstance(room_id, str) and room_id else None

    def spread_f(self, occupancy: str) -> float | None:
        """The spread now (degF): every balancing room while away or on vacation, the in-use ones while home. The
        fireplace room is left out while the fire burns and its heat fades (Issue #1920), so a run measured then is
        judged on the other rooms only."""
        hass = self._co.hass
        left_out = self._fire_room_left_out()
        rooms = [room for room in self._rooms() if left_out is None or str(room["id"]) != left_out]
        unit = str(self._config().get("temp_unit", "fahrenheit"))
        temps = read_room_temps_f(hass, rooms, unit, dt_util.utcnow())

        def _state(entity: str | None) -> str | None:
            if not entity:
                return None
            live = hass.states.get(entity)
            return live.state if live is not None else None

        inputs = [
            RoomInput(
                temp_f=temps.get(str(room["id"])),
                offset_f=room_targets.room_target_offset_f(room),
                priority=room_targets.room_priority(room),
                in_use=room_targets.room_in_use(room, _state(room_targets.room_in_use_entity(room))),
                balancing=room_targets.balance_active(room, _state(room_targets.room_balance_entity(room))),
            )
            for room in rooms
        ]
        return relative_spread_f(self._main_f(), inputs, away=occupancy != OCC_HOME)

    def _context(self, now: datetime, hvac_now: bool) -> str | None:
        """The situation a blower run starting now belongs to (None: the season is unknown)."""
        blower = self.blower_thermostat()
        state = self._co.hass.states.get(blower) if blower else None
        season = season_of(state.state if state is not None else None, self.store.last_hvac_mode)
        if season is None:
            return None
        end = self.store.last_hvac_end
        after_run = bool(self._hvac_was_running) or (
            end is not None and seconds_since(end, now=now) <= AFTER_RUN_WINDOW_S
        )
        minutes = seconds_since(end, now=now) / 60.0 if end is not None else None
        if hvac_now:
            minutes = 0.0
        return context_key(season, self._windows_open(), since_bucket(minutes, after_run=after_run))

    def _shown_context(self, now: datetime, hvac_now: bool) -> str | None:
        """The situation now, for people to read (Issue #2177). None while heating or cooling runs: the blower runs
        with it, so no situation applies. "After-run fan" only while the blower really runs on; :meth:`_context`
        names the situation of a run that would start now, so it also says so while the blower is off."""
        if hvac_now:
            return None
        context = self._context(now, hvac_now)
        parsed = parse_context_key(context)
        blower = self.blower_thermostat()
        if parsed is None or parsed[2] != SINCE_AFTER_RUN or (blower is not None and self._blower_on(blower)):
            return context
        return context_key(parsed[0], self._windows_open(), SINCE_UNDER_30)

    def _blocked(self) -> str | None:
        """A fan rule or a Climate Advisor fan session that keeps the blower off now (pure reads)."""
        ae = self._co.automation_engine
        if getattr(self._co, "_startup_coalesce_active", False):
            return "starting up"
        if self.store.off_pending:
            return "the last run's blower-off is not confirmed yet"
        if ae.fan_owner.active or ae.natural_vent.active or ae.window_cooling.session_active:
            return "Climate Advisor's fan is running"
        if ae.fan_owner.override_active:
            return "the occupant's fan override"
        if ae.fan_owner.off_hold_active():
            return "the occupant's fan-off hold"
        if decide_sync(self._co, ae.fan_limits.humid_air_verdict).blocks:
            return "humid-air guard"
        if ae.fan_limits.outdoor_air_blocked():
            return "outdoor air not suitable"
        restriction = decide_sync(self._co, ae.fan_owner.hvac_fan_restriction_block_reason)
        if restriction:
            return f"HVAC fan restriction ({restriction})"
        return None

    def _safety_block(self) -> str | None:
        """A rule that keeps the blower off now, as a ``BLOCKS`` code (the "would help" signal's ``blocked_by``)."""
        ae = self._co.automation_engine
        if self._fire():
            return BLOCK_FIREPLACE
        if decide_sync(self._co, ae.fan_limits.humid_air_verdict).blocks:
            return BLOCK_HUMID_AIR
        if ae.fan_limits.outdoor_air_blocked():
            return BLOCK_OUTDOOR_AIR
        if decide_sync(self._co, ae.fan_owner.hvac_fan_restriction_block_reason):
            return BLOCK_FAN_RESTRICTION
        return None

    # ------------------------------------------------------------------ lifecycle

    def restore(self, raw: object) -> None:
        self.store = BlowerBalanceStore.from_state(raw)
        self._handoff = BlowerHandoff.restored()
        if self.store.off_pending:
            _LOGGER.info("Blower test: a blower-off is still owed to %s (sent first)", self.store.off_pending)

    def to_state(self) -> dict[str, Any]:
        return self.store.to_state()

    def subscribe(self) -> None:
        """Follow the zone's thermostats (a blower or heating/cooling edge is a sample). Nothing when learning does not
        apply and no blower-off is owed."""
        if not self.applies() and not self.store.off_pending:
            return
        entities = self._thermostats()
        if not entities:
            return
        self._co._unsub_listeners.append(
            async_track_state_change_event(self._co.hass, entities, self._co._zone_scoped(self._async_changed))
        )
        self._co._unsub_listeners.append(self.cancel_timers)

    def wanted(self) -> bool:
        """Whether the 5-minute tick should step (learning applies, a blower run runs or a blower-off is owed)."""
        return self.applies() or self.run is not None or bool(self.store.off_pending)

    def cancel_timers(self) -> None:
        if self._end_cancel is not None:
            self._end_cancel()
            self._end_cancel = None

    async def _async_changed(self, _event: Event) -> None:
        await self.async_step("thermostat")

    async def async_step(self, trigger: str) -> None:
        """One step (never raises)."""
        if self._stepping:
            self._again = trigger  # a change while a step awaits a command: stepped again right after it
            return
        self._stepping = True
        try:
            while trigger:
                self._again = None
                try:
                    await self._step(trigger)
                except Exception:  # noqa: BLE001 - the learning must never break a listener or the tick
                    _LOGGER.warning("Blower balancing step failed (trigger=%s)", trigger, exc_info=True)
                trigger = self._again or ""
        finally:
            self._stepping = False

    # ------------------------------------------------------------------ the step

    async def _step(self, trigger: str) -> None:
        now = dt_util.utcnow()  # UTC: every elapsed time below is real time across a DST change
        changed = False
        if self.store.off_pending:
            changed = await self._settle_off(now) or changed
        blower = self.blower_thermostat()
        if blower is None or not self.applies():
            if self.run is not None:
                changed = await self._end_run(now, "learning no longer applies") or changed
            if changed:
                self._save()
            self._notify_help()
            return
        hvac_now, hvac_mode = self._hvac_running()
        if hvac_now:
            self.store.last_hvac_mode = hvac_mode
            self.store.last_hvac_end = None
        elif self._hvac_was_running:
            self.store.last_hvac_end = now
            changed = True
        occupancy = self._occupancy()
        blower_on = self._blower_on(blower)
        left_out = self._fire_room_left_out()
        spread = self.spread_f(occupancy)
        context = self._context(now, hvac_now)
        self._hvac_was_running = hvac_now
        sample = Sample(
            at=now,
            spread_f=spread,
            blower=blower_on,
            hvac=hvac_now,
            windows_open=self._windows_open(),
            fire=self._fire(),
            left_out=left_out,
        )
        source = self._run_source(context)
        for measured in self.observer.observe(sample, context=context, source=source, occupancy=occupancy):
            self.store.add(measured.context, measured.result)
            changed = True
            verdict = self.store.verdict(measured.context)
            _LOGGER.info(
                "Blower run measured: context=%s source=%s occupancy=%s length_min=%.0f spread_f=%.2f->%.2f"
                " drift_f=%.2f (%s) improvement_f=%.2f verdict=%s runs=%d",
                measured.context,
                measured.result.source,
                measured.result.occupancy,
                measured.length_s / 60.0,
                measured.start_spread_f,
                measured.end_spread_f,
                measured.drift_f,
                measured.stretch,
                measured.result.improvement_f,
                verdict.code,
                verdict.runs,
            )
            if measured.result.source == SOURCE_TRIAL:
                self._last_trial_result = measured.context
        for why in self.observer.dropped:
            _LOGGER.info("Blower run not counted: %s (trigger=%s)", why, trigger)
        if self.run is not None:
            changed = await self._check_run(now, blower, hvac_now, occupancy, spread) or changed
        else:
            started = await self._maybe_start_balance(now, blower, hvac_now, blower_on, occupancy, spread, context)
            if not started:
                started = await self._maybe_start_trial(now, blower, hvac_now, blower_on, occupancy, spread, context)
            changed = started or changed
        if changed:
            self._save()
        self._notify_help()

    def _run_source(self, context: str | None) -> str:
        """Who runs the blower, for a run starting now."""
        if self.run is not None:
            return SOURCE_BALANCE if self.run.kind == KIND_BALANCE else SOURCE_TRIAL
        if getattr(self._co.automation_engine.fan_owner, "min_runtime_active", False):
            return SOURCE_MIN_RUNTIME
        parsed = parse_context_key(context)
        if parsed is not None and parsed[2] == "after_run":
            return SOURCE_AFTER_RUN
        return SOURCE_OTHER

    def _save(self) -> None:
        self._co._spawn(self._co._async_save_state())
        self._co.push_blower_balance_status()

    # ------------------------------------------------------------------ tests

    async def _maybe_start_trial(
        self,
        now: datetime,
        blower: str,
        hvac_now: bool,
        blower_on: bool,
        occupancy: str,
        spread: float | None,
        context: str | None,
    ) -> bool:
        settings = self.settings()
        self.store.roll_day(dt_util.as_local(now).date().isoformat())
        on_value, off_value = self._fan_values(blower)
        end = self.store.last_hvac_end
        hvac_idle_s = seconds_since(end, now=now) if end is not None and not hvac_now else None
        try:
            asleep = _in_sleep_window(dt_util.as_local(now), dict(self._config()))
        except Exception:  # noqa: BLE001 - no schedule: awake
            asleep = False
        away_since = self._co.occupancy.away_since
        inputs = TrialInputs(
            now=now,
            learning_on=settings.learning,
            blower_usable=on_value is not None and off_value is not None,
            automation_on=self._co.automation_engine.dry_run is not True,
            occupancy=occupancy,
            away_since=away_since if isinstance(away_since, datetime) else None,
            trials_when_home=settings.trials_when_home,
            in_sleep_window=asleep,
            hvac_running=hvac_now,
            blower_on=blower_on,
            hvac_idle_s=hvac_idle_s,
            fire=self._fire(),
            blocked=self._blocked(),
            spread_f=spread,
            context=context,
            context_verdict=self.store.verdict(context) if context is not None else None,
            trials_today=self.store.trials_today,
            home_trials_today=self.store.home_trials_today,
            last_trial_at=self.store.last_trial_at,
        )
        refusal = trial_refusal(inputs)
        if refusal is not None:
            if refusal != self._last_refusal:
                _LOGGER.debug("Blower test not started: %s (context=%s spread_f=%s)", refusal, context, spread)
            self._last_refusal = refusal
            return False
        self._last_refusal = None
        assert on_value is not None and context is not None  # trial_refusal checked both
        if not await decide(self._co, self._co.automation_engine.fan_owner.command_blower_trial, blower, True):
            return False
        home = occupancy == OCC_HOME
        self.run = _BlowerRun(entity=blower, on_value=on_value, started=now, home=home, context=context)
        self._handoff = BlowerHandoff(started=now)
        self._handoff.taken_over(self._reads_on(blower, on_value), now)  # a thermostat that reports at once
        self.store.trials_today += 1
        if home:
            self.store.home_trials_today += 1
        self.store.last_trial_at = now
        self.store.off_pending = blower  # until the test's blower-off is sent (survives a restart)
        self._co.automation_engine.fan_owner.set_blower_trial_state(running=True)
        _LOGGER.info(
            "Blower test started: context=%s occupancy=%s spread_f=%.2f thermostat=%s (trial %d today, %d min)",
            context,
            occupancy,
            spread if spread is not None else float("nan"),
            blower,
            self.store.trials_today,
            round(TRIAL_LENGTH_S / 60),
        )
        self._co._emit_event(
            "blower_trial_started",
            {"context": context, "occupancy": occupancy, "spread_f": round(spread, 2) if spread is not None else None},
        )
        self._arm_end(TRIAL_LENGTH_S)
        return True

    def _arm_end(self, delay_s: float) -> None:
        """The run's end timer (a test's 15 minutes, a balancing run's 30 at most)."""

        @callback
        def _end(_now: Any) -> None:
            self._end_cancel = None
            self._co._spawn(self._async_end("finished"))

        self.cancel_timers()
        self._end_cancel = async_call_later(self._co.hass, delay_s, self._co._zone_scoped_sync(_end))

    # ------------------------------------------------------------------ balancing runs (step 5)

    async def _maybe_start_balance(
        self,
        now: datetime,
        blower: str,
        hvac_now: bool,
        blower_on: bool,
        occupancy: str,
        spread: float | None,
        context: str | None,
    ) -> bool:
        """Start a balancing run when ``balance_refusal`` allows one (see ``blower_learning``)."""
        settings = self.settings()
        on_value, off_value = self._fan_values(blower)
        end = self.store.last_hvac_end
        inputs = BalanceInputs(
            now=now,
            learning_on=settings.learning,
            runs_on=settings.runs,
            blower_usable=on_value is not None and off_value is not None,
            automation_on=self._co.automation_engine.dry_run is not True,
            occupancy=occupancy,
            fire=self._fire(),
            blocked=self._blocked(),
            hvac_running=hvac_now,
            blower_on=blower_on,
            hvac_idle_s=seconds_since(end, now=now) if end is not None and not hvac_now else None,
            spread_f=spread,
            start_spread_f=settings.start_spread_f,
            context=context,
            context_verdict=self.store.verdict(context) if context is not None else None,
            last_balance_end=self._last_balance_end,
        )
        refusal = balance_refusal(inputs)
        if refusal is not None:
            if refusal != self._balance_refusal:
                _LOGGER.debug("Blower balancing run not started: %s (context=%s spread_f=%s)", refusal, context, spread)
            self._balance_refusal = refusal
            return False
        self._balance_refusal = None
        assert on_value is not None and context is not None and spread is not None  # balance_refusal checked them
        if not await decide(self._co, self._co.automation_engine.fan_owner.command_blower_trial, blower, True):
            return False
        self.run = _BlowerRun(
            entity=blower, on_value=on_value, started=now, home=True, context=context, kind=KIND_BALANCE
        )
        self._handoff = BlowerHandoff(started=now)
        self._handoff.taken_over(self._reads_on(blower, on_value), now)  # a thermostat that reports at once
        self.store.off_pending = blower  # until the run's blower-off is sent (survives a restart)
        self._co.automation_engine.fan_owner.set_blower_trial_state(running=True)
        _LOGGER.info(
            "Blower balancing run started: context=%s spread_f=%.2f start_spread_f=%.2f stop_under_f=%.2f"
            " thermostat=%s (at most %d min)",
            context,
            spread,
            settings.start_spread_f,
            balance_stop_f(settings.start_spread_f),
            blower,
            round(BALANCE_MAX_S / 60),
        )
        self._co._emit_event("blower_balance_started", {"context": context, "spread_f": round(spread, 2)})
        self._arm_end(BALANCE_MAX_S)
        return True

    async def _async_end(self, why: str) -> None:
        try:
            if await self._end_run(dt_util.utcnow(), why):
                self._save()
            await self.async_step("trial_end")
        except Exception:  # noqa: BLE001 - never breaks the timer
            _LOGGER.warning("Blower run end failed", exc_info=True)

    async def _check_run(
        self, now: datetime, blower: str, hvac_now: bool, occupancy: str, spread: float | None = None
    ) -> bool:
        """End the run early when it may no longer run (a balancing run also once the rooms evened out); release it
        when the person took the blower."""
        run = self.run
        if run is None:
            return False
        balance = run.kind == KIND_BALANCE
        if self._handoff.taken_over(self._reads_on(run.entity, run.on_value), now):
            self._release(now, run)
            return True
        settings = self.settings()
        why: str | None = None
        if blower != run.entity:
            why = "the forced-air thermostat changed"
        elif hvac_now:
            why = "heating or cooling started"
        elif self._fire():
            why = "a fire was lit"
        elif balance and occupancy != OCC_HOME:
            why = "everyone left"
        elif not balance and occupancy == OCC_HOME and not run.home and not settings.trials_when_home:
            why = "someone came home"
        elif self._co.automation_engine.dry_run is True:
            why = "observe only"
        elif balance and not settings.runs:
            why = "balancing runs turned off"
        elif balance and spread is not None and spread < balance_stop_f(settings.start_spread_f):
            why = "the rooms evened out"
        else:
            blocked = self._blocked_for_running()
            if blocked:
                why = blocked
        if why is None:
            return False
        return await self._end_run(now, why)

    def _blocked_for_running(self) -> str | None:
        ae = self._co.automation_engine
        if decide_sync(self._co, ae.fan_limits.humid_air_verdict).blocks:
            return "humid-air guard"
        if ae.fan_limits.outdoor_air_blocked():
            return "outdoor air not suitable"
        restriction = decide_sync(self._co, ae.fan_owner.hvac_fan_restriction_block_reason)
        if restriction:
            return f"HVAC fan restriction ({restriction})"
        if ae.fan_owner.override_active:
            return "the occupant's fan override"
        return None

    def _emit_ended(self, run: _BlowerRun, why: str) -> None:
        if run.kind == KIND_BALANCE:
            self._co._emit_event("blower_balance_ended", {"context": run.context, "why": why})
        else:
            self._co._emit_event("blower_trial_ended", {"context": run.context, "why": why})

    def _release(self, now: datetime, run: _BlowerRun) -> None:
        """The person (or their automation) changed the blower: theirs now, never stopped by Climate Advisor."""
        state = self._co.hass.states.get(run.entity)
        _LOGGER.info(
            "%s released: the blower was changed outside Climate Advisor (fan_mode=%s)",
            _KIND_NAMES[run.kind],
            state.attributes.get("fan_mode") if state is not None else None,
        )
        self._finish(now, owed=False)
        self._emit_ended(run, WHY_RELEASED)

    async def _end_run(self, now: datetime, why: str) -> bool:
        """Stop the run's blower and record its minutes. The blower-off is always sent (a reading that is not on may be
        an old one), unless the person took the blower, and stays owed until the thermostat confirms it."""
        run = self.run
        if run is None:
            return False
        self.cancel_timers()
        if self._handoff.taken_over(self._reads_on(run.entity, run.on_value), now):
            self._release(now, run)
            return True
        sent = bool(
            await decide(self._co, self._co.automation_engine.fan_owner.command_blower_trial, run.entity, False)
        )
        if sent:
            self._handoff.off_sent(now)
        _LOGGER.info(
            "%s ended: %s (context=%s, %.0f min)%s",
            _KIND_NAMES[run.kind],
            why,
            run.context,
            seconds_since(run.started, now=now) / 60.0,
            "" if sent else " -- the blower-off could not be sent yet and is retried",
        )
        self._finish(now, owed=True)
        self._emit_ended(run, why)
        return True

    def _finish(self, now: datetime, *, owed: bool) -> None:
        run = self.run
        if run is None:
            return
        self.run = None
        self.cancel_timers()
        self.store.off_pending = run.entity if owed else None
        if run.kind == KIND_BALANCE:
            self._last_balance_end = now
        engine = self._co.automation_engine
        engine.fan_owner.set_blower_trial_state(running=False)
        engine.fan_owner.note_blower_trial_run(
            run.started, now
        )  # test and balancing minutes count toward Fan Minimum Runtime

    async def _settle_off(self, now: datetime) -> bool:
        """The owed blower-off, until the thermostat confirms it (``BlowerHandoff``). True when anything changed."""
        entity = self.store.off_pending
        if entity is None or self.run is not None:
            return False
        step = self._handoff.off_step(self._reads_on(entity, self._fan_values(entity)[0]), now)
        if step is OffStep.WAIT:
            return False
        if step is OffStep.SEND:
            if not await decide(self._co, self._co.automation_engine.fan_owner.command_blower_trial, entity, False):
                return False
            self._handoff.off_sent(now)
            _LOGGER.info("Blower balancing: the owed blower-off is sent (time %d)", self._handoff.sends)
            return True
        self.store.off_pending = None
        if step is OffStep.DONE:
            _LOGGER.info("Blower balancing: the blower-off has settled")
            return True
        _LOGGER.warning(
            "Blower balancing: %s still reads its fan on after %d blower-offs; left as it is",
            entity,
            self._handoff.sends,
        )
        self._co._emit_event("blower_balance_ended", {"context": None, "why": WHY_OFF_UNCONFIRMED})
        return True

    # ------------------------------------------------------------------ what the surfaces show

    def view(self) -> dict[str, Any] | None:
        """The Rooms panel / Fan Status attribute view; None when the zone has no rooms or no forced-air thermostat.

        ``learning``: the switch. With it on: ``hvac_running`` (``heating`` / ``cooling`` while it runs, else None),
        ``context`` (the situation now, or None; None while heating or cooling runs), ``verdict_now`` (its verdict),
        ``verdicts`` (every situation: ``verdict``, ``runs``, ``mean_f``, ``vacation_only``), ``trial`` (the test
        running now, or None), ``trials_today``, ``runs_needed`` (runs before a verdict); step 5: ``runs`` (the
        **Blower Balancing Runs** switch), ``balancing`` (the balancing run now, ``{since, until, context}``, or None)
        and ``would_help`` (the "blower would help balance" signal, or None when it cannot be worked out).
        ``home_tests``: the **Blower Tests While Home** switch; ``home_tests_hint``: how many tests a day turning it on
        would add, while this season's learning is unfinished and tests can run (None: no hint to show)."""
        if not self._rooms() or self.blower_thermostat() is None:
            return None
        if not self.settings().learning:
            return {"learning": False}
        now = dt_util.utcnow()  # UTC: every elapsed time below is real time across a DST change
        hvac_now, mode = self._hvac_running()
        context = self._shown_context(now, hvac_now)
        summary = verdict_summary(self.store)
        trial = self.trial
        balancing = self.balancing
        helped = self.would_help()
        settings = self.settings()
        parsed = parse_context_key(self._context(now, hvac_now))
        hint = (
            not settings.trials_when_home
            and self._co.automation_engine.dry_run is not True
            and tests_unfinished(self.store, parsed[0] if parsed is not None else None)
        )
        return {
            "learning": True,
            "hvac_running": (SEASON_COOLING if mode == "cool" else SEASON_HEATING) if hvac_now else None,
            "context": context,
            "verdict_now": summary[context]["verdict"] if context is not None and context in summary else None,
            "verdicts": summary,
            "trial": (
                {
                    "since": trial.started.isoformat(),
                    "until": trial.until.isoformat(),
                    "context": trial.context,
                }
                if trial is not None
                else None
            ),
            "trials_today": self.store.trials_today,
            "runs_needed": VERDICT_MIN_RUNS,
            "runs": settings.runs,
            "home_tests": settings.trials_when_home,
            "home_tests_hint": TRIAL_MAX_HOME_PER_DAY if hint else None,
            "balancing": (
                {
                    "since": balancing.started.isoformat(),
                    "until": balancing.until.isoformat(),
                    "context": balancing.context,
                }
                if balancing is not None
                else None
            ),
            "would_help": helped.on if helped is not None else None,
        }

    def attribute(self) -> dict[str, Any] | None:
        """The Fan Status sensor's ``blower_balance`` attribute: the summary only (no times)."""
        view = self.view()
        if view is None:
            return None
        if not view.get("learning"):
            return {"learning": False}
        return {
            "learning": True,
            "context": view["context"],
            "verdict_now": view["verdict_now"],
            "verdicts": {key: item["verdict"] for key, item in view["verdicts"].items()},
            "testing": view["trial"] is not None,
            "balancing": view["balancing"] is not None,
        }

    def status(self) -> dict[str, Any] | None:
        """The Status card line while a test runs: ``{until}``; None otherwise."""
        trial = self.trial
        if trial is None:
            return None
        return {"until": trial.until.isoformat()}

    def balance_status(self) -> dict[str, Any] | None:
        """The Status card line while a balancing run runs: ``{since, until}`` (until: the 30 minutes at most); None
        otherwise."""
        run = self.balancing
        if run is None:
            return None
        return {"since": run.started.isoformat(), "until": run.until.isoformat()}

    # ------------------------------------------------------------------ the "blower would help balance" signal

    def would_help(self) -> WouldHelp | None:
        """The signal now; None (the entity is unavailable) when learning does not apply or the forced-air thermostat
        cannot turn its blower on and back off. Pure reads."""
        if not self.applies():
            return None
        blower = self.blower_thermostat()
        if blower is None:
            return None
        on_value, off_value = self._fan_values(blower)
        if on_value is None or off_value is None:
            return None
        now = dt_util.utcnow()
        hvac_now, _mode = self._hvac_running()
        # Issue #2177: no situation while heating or cooling runs, so the signal is off: the blower is on with it
        context = None if hvac_now else self._context(now, hvac_now)
        return would_help(
            occupancy=self._occupancy(),
            context=context,
            verdict=self.store.verdict(context) if context is not None else None,
            spread_f=self.spread_f(OCC_HOME),
            start_spread_f=self.settings().start_spread_f,
            blocked_by=self._safety_block(),
            running=self.balancing is not None,
            was_on=self._help_on,
        )

    def add_help_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after each step (the entity re-reads and writes only a change); returns the remover."""
        self._help_listeners.append(listener)

        def _remove() -> None:
            if listener in self._help_listeners:
                self._help_listeners.remove(listener)

        return _remove

    def _notify_help(self) -> None:
        """Remember whether the signal is on (its hysteresis) and tell the listening entities."""
        try:
            helped = self.would_help()
        except Exception:  # noqa: BLE001 - a display signal never breaks the step
            _LOGGER.debug("blower would-help signal unavailable", exc_info=True)
            helped = None
        on = bool(helped is not None and helped.on)
        if on != self._help_on:
            _LOGGER.info(
                "Blower would help balance: %s (context=%s spread_f=%s blocked_by=%s)",
                "on" if on else "off",
                helped.context if helped is not None else None,
                round(helped.spread_f, 2) if helped is not None and helped.spread_f is not None else None,
                helped.blocked_by if helped is not None else None,
            )
        self._help_on = on
        for listener in list(self._help_listeners):
            listener()
