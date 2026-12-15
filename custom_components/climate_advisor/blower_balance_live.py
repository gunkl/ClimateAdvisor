"""Blower balancing learning, live: watches the blower, measures each blower-only run, runs the tests (Issue #1587).

Occupant view: with **Blower Balancing Learning** on (the default) and rooms that balance, Climate Advisor learns
whether running the furnace blower on its own evens out the rooms, from every blower-only run (the thermostat's own
after-run fan, Fan Minimum Runtime, your own automations) and from short tests it runs while the home is away (or also
at home with **Blower Tests While Home** on). The verdicts show on the Rooms panel and in the ``blower_balance``
attribute of the zone's Fan Status sensor. This step only learns: running the blower to balance the rooms is step 5.
Rules and numbers: ``blower_learning.py``; spec: ``docs/rooms-spec.md`` (Release 5, step 4).

One ``BlowerBalanceLive`` per zone, owned by the coordinator (``coordinator._blower_balance_live()``). It steps on the
coordinator's 5-minute tick and on every change of the zone's thermostats; each step samples the zone (the spread, the
blower, heating/cooling, a window, the fireplace), feeds ``RunObserver`` and decides about a test. A test commands the
forced-air thermostat's blower through ``AutomationEngine.command_blower_trial`` (a fan-only command, like the
fireplace circulation) and ends after ``TRIAL_LENGTH_S`` or earlier when heating or cooling starts, a fire is lit,
someone comes home, a fan rule starts blocking the blower or the person changes the blower themselves (then it is
theirs and is left alone). Never raises into Home Assistant.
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
from .automation import _in_sleep_window
from .blower_learning import (
    AFTER_RUN_WINDOW_S,
    OCC_AWAY,
    OCC_HOME,
    OCC_VACATION,
    SOURCE_AFTER_RUN,
    SOURCE_MIN_RUNTIME,
    SOURCE_OTHER,
    SOURCE_TRIAL,
    TRIAL_LENGTH_S,
    VERDICT_MIN_RUNS,
    BlowerBalanceStore,
    RoomInput,
    RunObserver,
    Sample,
    TrialInputs,
    context_key,
    parse_context_key,
    relative_spread_f,
    season_of,
    since_bucket,
    trial_refusal,
    verdict_summary,
)
from .const import OCCUPANCY_AWAY, OCCUPANCY_VACATION
from .engine_inputs import decide, decide_sync
from .fan_mode_resolver import is_thermostat_fan_physically_active, resolve_fan_mode_command
from .room_tracker import read_room_temps_f
from .rooms import stored_rooms
from .time_utils import seconds_since

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

_HVAC_RUNNING = frozenset({"heating", "cooling", "preheating", "defrosting"})
# The person changing the blower during a test: a fan_mode other than the test's, this long after the test's command
# (its own echo arrives sooner).
_TRIAL_ECHO_S = 30.0


@dataclass
class _Trial:
    """A blower test in progress."""

    entity: str
    on_value: str
    started: datetime
    home: bool
    context: str


class BlowerBalanceLive:
    """The zone's blower balancing learning (see the module docstring)."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self._co = coordinator
        self.store = BlowerBalanceStore()
        self.observer = RunObserver()
        self.trial: _Trial | None = None
        self._end_cancel: Callable[[], None] | None = None
        self._hvac_was_running: bool | None = None
        self._last_refusal: str | None = None
        self._last_trial_result: str | None = None
        self._stepping = False
        self._again: str | None = None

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
            entity = engine.forced_air_thermostat()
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

    def _occupancy(self) -> str:
        mode = getattr(self._co, "_occupancy_mode", None)
        if mode == OCCUPANCY_VACATION:
            return OCC_VACATION
        if mode == OCCUPANCY_AWAY:
            return OCC_AWAY
        return OCC_HOME

    def _windows_open(self) -> bool:
        try:
            return bool(self._co._any_sensor_open())
        except Exception:  # noqa: BLE001 - no sensors resolved yet: closed
            return False

    def _fire(self) -> bool:
        try:
            return bool(self._co._fireplace_session().active)
        except Exception:  # noqa: BLE001 - no fireplace session: no fire
            return False

    def _main_f(self) -> float | None:
        try:
            value = self._co._get_indoor_temp_with_provenance().primary_value
        except Exception:  # noqa: BLE001 - an unreadable main sensor: no spread
            return None
        return float(value) if isinstance(value, (int, float)) else None

    def spread_f(self, occupancy: str) -> float | None:
        """The spread now (degF): every balancing room while away or on vacation, the in-use ones while home."""
        hass = self._co.hass
        rooms = self._rooms()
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

    def _blocked(self) -> str | None:
        """A fan rule or a Climate Advisor fan session that keeps the blower off now (pure reads)."""
        ae = self._co.automation_engine
        if getattr(self._co, "_startup_coalesce_active", False):
            return "starting up"
        if ae._fan_active or ae._natural_vent_active or ae.economizer_session_active:
            return "Climate Advisor's fan is running"
        if ae._fan_override_active:
            return "the occupant's fan override"
        if ae._fan_off_hold_active():
            return "the occupant's fan-off hold"
        if decide_sync(self._co, ae.humid_air_verdict).blocks:
            return "humid-air guard"
        if ae.outdoor_air_blocked():
            return "outdoor air not suitable"
        restriction = decide_sync(self._co, ae._hvac_fan_restriction_block_reason)
        if restriction:
            return f"HVAC fan restriction ({restriction})"
        return None

    # ------------------------------------------------------------------ lifecycle

    def restore(self, raw: object) -> None:
        self.store = BlowerBalanceStore.from_state(raw)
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
        """Whether the 5-minute tick should step (learning applies, a test runs or a blower-off is owed)."""
        return self.applies() or self.trial is not None or bool(self.store.off_pending)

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
            changed = await self._retry_off() or changed
        blower = self.blower_thermostat()
        if blower is None or not self.applies():
            if self.trial is not None:
                changed = await self._end_trial(now, "learning no longer applies") or changed
            if changed:
                self._save()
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
        if self.trial is not None:
            changed = await self._check_trial(now, blower, hvac_now, occupancy) or changed
        else:
            started = await self._maybe_start_trial(now, blower, hvac_now, blower_on, occupancy, spread, context)
            changed = started or changed
        if changed:
            self._save()

    def _run_source(self, context: str | None) -> str:
        """Who runs the blower, for a run starting now."""
        if self.trial is not None:
            return SOURCE_TRIAL
        if getattr(self._co.automation_engine, "_fan_min_runtime_active", False):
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
        away_since = getattr(self._co, "_occupancy_away_since", None)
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
        if not await decide(self._co, self._co.automation_engine.command_blower_trial, blower, True):
            return False
        home = occupancy == OCC_HOME
        self.trial = _Trial(entity=blower, on_value=on_value, started=now, home=home, context=context)
        self.store.trials_today += 1
        if home:
            self.store.home_trials_today += 1
        self.store.last_trial_at = now
        self.store.off_pending = blower  # until the test's blower-off is sent (survives a restart)
        self._co.automation_engine.set_blower_trial_state(running=True)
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

        @callback
        def _end(_now: Any) -> None:
            self._end_cancel = None
            self._co._spawn(self._async_end("finished"))

        self.cancel_timers()
        self._end_cancel = async_call_later(self._co.hass, TRIAL_LENGTH_S, self._co._zone_scoped_sync(_end))
        return True

    async def _async_end(self, why: str) -> None:
        try:
            if await self._end_trial(dt_util.utcnow(), why):
                self._save()
            await self.async_step("trial_end")
        except Exception:  # noqa: BLE001 - never breaks the timer
            _LOGGER.warning("Blower test end failed", exc_info=True)

    async def _check_trial(self, now: datetime, blower: str, hvac_now: bool, occupancy: str) -> bool:
        """End the test early when it may no longer run; release it when the person took the blower."""
        trial = self.trial
        if trial is None:
            return False
        state = self._co.hass.states.get(trial.entity)
        fan_mode = str(state.attributes.get("fan_mode") or "") if state is not None else ""
        settled = seconds_since(trial.started, now=now) >= _TRIAL_ECHO_S
        if state is not None and settled and fan_mode != trial.on_value:
            # the person (or their automation) changed the blower: theirs now, never stopped by Climate Advisor
            _LOGGER.info("Blower test released: the blower was changed outside Climate Advisor (fan_mode=%s)", fan_mode)
            self._finish(now, sent_off=True)
            return True
        why: str | None = None
        if blower != trial.entity:
            why = "the forced-air thermostat changed"
        elif hvac_now:
            why = "heating or cooling started"
        elif self._fire():
            why = "a fire was lit"
        elif occupancy == OCC_HOME and not trial.home and not self.settings().trials_when_home:
            why = "someone came home"
        elif self._co.automation_engine.dry_run is True:
            why = "observe only"
        else:
            blocked = self._blocked_for_running()
            if blocked:
                why = blocked
        if why is None:
            return False
        return await self._end_trial(now, why)

    def _blocked_for_running(self) -> str | None:
        ae = self._co.automation_engine
        if decide_sync(self._co, ae.humid_air_verdict).blocks:
            return "humid-air guard"
        if ae.outdoor_air_blocked():
            return "outdoor air not suitable"
        restriction = decide_sync(self._co, ae._hvac_fan_restriction_block_reason)
        if restriction:
            return f"HVAC fan restriction ({restriction})"
        if ae._fan_override_active:
            return "the occupant's fan override"
        return None

    async def _end_trial(self, now: datetime, why: str) -> bool:
        """Stop the test's blower (only while it still reads the test's value) and record its minutes."""
        trial = self.trial
        if trial is None:
            return False
        self.cancel_timers()
        state = self._co.hass.states.get(trial.entity)
        fan_mode = str(state.attributes.get("fan_mode") or "") if state is not None else ""
        sent = True
        if fan_mode == trial.on_value:
            sent = bool(await decide(self._co, self._co.automation_engine.command_blower_trial, trial.entity, False))
        _LOGGER.info(
            "Blower test ended: %s (context=%s, %.0f min)%s",
            why,
            trial.context,
            seconds_since(trial.started, now=now) / 60.0,
            "" if sent else " -- the blower-off could not be sent yet and is retried",
        )
        self._finish(now, sent_off=sent)
        self._co._emit_event("blower_trial_ended", {"context": trial.context, "why": why})
        return True

    def _finish(self, now: datetime, *, sent_off: bool) -> None:
        trial = self.trial
        if trial is None:
            return
        self.trial = None
        self.cancel_timers()
        self.store.off_pending = None if sent_off else trial.entity
        engine = self._co.automation_engine
        engine.set_blower_trial_state(running=False)
        engine.note_blower_trial_run(trial.started, now)

    async def _retry_off(self) -> bool:
        """Send the blower-off a test still owes (after a restart, or a refused off). True when it cleared."""
        entity = self.store.off_pending
        if entity is None or self.trial is not None:
            return False
        state = self._co.hass.states.get(entity)
        if state is None or state.state in ("unavailable", "unknown"):
            return False  # the thermostat is not loaded yet: retried at the next step
        on_value, _off = self._fan_values(entity)
        if str(state.attributes.get("fan_mode") or "") != on_value:
            self.store.off_pending = None
            _LOGGER.info("Blower test: the owed blower-off is no longer needed (the blower is not on)")
            return True
        if not await decide(self._co, self._co.automation_engine.command_blower_trial, entity, False):
            return False
        self.store.off_pending = None
        _LOGGER.info("Blower test: the owed blower-off is sent")
        return True

    # ------------------------------------------------------------------ what the surfaces show

    def view(self) -> dict[str, Any] | None:
        """The Rooms panel / Fan Status attribute view; None when the zone has no rooms or no forced-air thermostat.

        ``learning``: the switch. With it on: ``context`` (the situation now, or None), ``verdict_now`` (its verdict),
        ``verdicts`` (every situation: ``verdict``, ``runs``, ``mean_f``, ``vacation_only``), ``trial`` (the test
        running now, or None), ``trials_today``, ``runs_needed`` (runs before a verdict)."""
        if not self._rooms() or self.blower_thermostat() is None:
            return None
        if not self.settings().learning:
            return {"learning": False}
        now = dt_util.utcnow()  # UTC: every elapsed time below is real time across a DST change
        hvac_now, _mode = self._hvac_running()
        context = self._context(now, hvac_now)
        summary = verdict_summary(self.store)
        trial = self.trial
        return {
            "learning": True,
            "context": context,
            "verdict_now": summary[context]["verdict"] if context is not None and context in summary else None,
            "verdicts": summary,
            "trial": (
                {
                    "since": trial.started.isoformat(),
                    "until": (trial.started + timedelta(seconds=TRIAL_LENGTH_S)).isoformat(),
                    "context": trial.context,
                }
                if trial is not None
                else None
            ),
            "trials_today": self.store.trials_today,
            "runs_needed": VERDICT_MIN_RUNS,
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
        }

    def status(self) -> dict[str, Any] | None:
        """The Status card line while a test runs: ``{until}``; None otherwise."""
        trial = self.trial
        if trial is None:
            return None
        return {"until": (trial.started + timedelta(seconds=TRIAL_LENGTH_S)).isoformat()}
