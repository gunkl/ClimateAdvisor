"""What the house is held to in the running zone: now, in each coming hour, and by what (Issues #514, #998, #1404).

Occupant view: the two temperatures the house is kept between, the band the chart draws ahead, and the number Status
calls the target, whether the thermostat, the fan or nothing at all is doing the work.

Read only: nothing here decides or commands anything. The engine decides the band in force (``_resolved_comfort_band``)
and every surface reads that answer from here. ``target_band`` is the pure half (the hourly schedule).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import i18n, linked_group_live
from .chart_setback import linked_band
from .comfort_band import ComfortBand, fallback_edges_without_classification, resolve_active_band
from .comfort_periods import comfort_setting, live_periods
from .const import (
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_SLEEP_HEAT,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    NAT_VENT_HYSTERESIS_F,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
)
from .current_hold import CurrentHold, hold_after_msg, hold_sentence_msg, tou_bank_band
from .fan_status import is_ca_fan_running
from .nat_vent_cycling import NatVentBand, nat_vent_band
from .pre_cool import compute_pre_cool_target
from .safety_hold import SafetyHold
from .schedule_times import _in_sleep_window
from .setpoint_combinations import BAND_LABELS, MIN_HEAT_COOL_GAP_F, WARN_BAND_INVERTED, narrow_band_findings
from .target_band import band_entry_at, compute_target_band_schedule
from .temperature import display_temp
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .readings_live import ReadingsLive

_LOGGER = logging.getLogger(__name__)


class TargetBandHost(ZoneHost):
    """What only this part asks of its zone. All of it is read."""

    @property
    def readings(self) -> ReadingsLive:
        return self._c.readings

    @property
    def automation_on(self) -> bool:
        """Automation is switched on (off: Climate Advisor only watches)."""
        return getattr(self._c, "_automation_enabled", True)

    @property
    def language(self) -> str:
        """The language of Home Assistant itself, for text that is not rendered by the dashboard."""
        return i18n.hass_language(getattr(self._c, "hass", None))

    # ---- what bends the band ----

    def band_model(self) -> dict[str, Any] | None:
        """The learned rates the band is worked out with."""
        predictions = self._c.predictions
        return predictions.control_thermal_model(predictions.thermal_model if self._c.automation_engine else None)

    def pre_cool_trigger_time(self) -> datetime | None:
        """When the next overnight pre-cool would start."""
        return self._c.pre_cool.trigger_time()

    def held_pre_cool_span(self, now: datetime) -> tuple[datetime, datetime, float] | None:
        """The overnight pre-cool the thermostat holds now: ``(since, wake-up, ceiling)``."""
        return self._c.pre_cool.held_span(now)

    def pre_cool_modifier(self, trigger: datetime) -> float | None:
        """How far the night of ``trigger`` may be pre-cooled."""
        return self._c.pre_cool.modifier_for_night(trigger)

    @property
    def arrival_restore_held(self) -> bool:
        """Somebody came home and the comfort temperatures still wait (as of this cycle; any thread)."""
        return self._c.occupancy.restore_held

    def coast_view(self) -> dict[str, Any] | None:
        """How the thermostat coasts on the radiators' stored heat now; None while it does not."""
        return el.coast_view_of(self._c)

    def linked_note(self) -> tuple[str, dict[str, Any]] | None:
        """What this zone does for the zones it is linked with."""
        runner = linked_group_live.runner_for(self._c)
        return runner.note(self._c) if runner is not None else None


class TargetBandLive(ZonePart):
    """What one zone is held to. The executor-side chart builder may call it; ``resolve`` is for the event loop."""

    host: TargetBandHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = TargetBandHost(coordinator)
        # Target-band single-choke-point resolution (Issue #514): resolved once per cycle by ``resolve()``, consumed by
        # the main-cycle and daily-briefing calls to _build_predicted_indoor_future() via band_schedule=.
        self.schedule: list[dict[str, Any]] | None = None

    # ---- what holds the house now ----

    def current_hold(self, now: datetime | None = None) -> CurrentHold | None:
        """What the house is held to right now: the ONE display resolver every surface reads (Issue #1404).

        Occupant view: while a time-of-use bank owns the thermostat the house is held to the bank target (what the
        thermostat is told), not the schedule band; when the bank ends at the high-cost period's start the schedule
        band returns. Returns the hold (``band``), the schedule band underneath (``schedule_band``: home, sleep, Away
        or Vacation, i.e. ``AutomationEngine._resolved_comfort_band()``), the bank (target, mode, end) and the band in
        force when it ends (``after_band``; Away/Vacation: the setback widened for the period). None before the first
        classification or when it cannot be resolved (callers then keep their own path).

        DISPLAY ONLY: no decision reads it. What the thermostat is told and when is decided by
        ``apply_classification()`` / ``apply_tou_precondition()`` / ``apply_tou_away_vacation_precondition()`` exactly
        as Issues #1393/#1395 left them; ``_resolved_comfort_band()`` (the decision band) is unchanged. Read-only, so
        the executor-side chart builder may call it.
        """
        c = self.host.classification
        ae = self.host.running_engine
        if c is None or ae is None:
            return None
        try:
            if now is None:
                now = dt_util.now()
            occ = self.host.occupancy_mode
            schedule = self.host.decide_sync(ae._resolved_comfort_band, c)
            bank = self.host.tou.bank_hold(now)
            if bank is None:
                fire = ae.fireplace_hold_active() is True  # Issue #1545: ``schedule`` is already the fire hold
                return CurrentHold(
                    band=schedule,
                    schedule_band=schedule,
                    occupancy_mode=occ,
                    family="heat" if fire else self._armed_family(now),
                    fireplace=fire,
                    safety_hold=self.safety_hold_now(now),  # Issue #1985
                    linked=self.linked_note(),  # Issue #1986
                )
            res = self.host.tou.phase
            away = occ in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
            after = self.band_at_period_start(c, bank.ends, float(res.expansion_f or 0.0) if away else 0.0)
            return CurrentHold(
                band=tou_bank_band(schedule, bank.target, bank.mode),
                schedule_band=schedule,
                bank=bank,
                after_band=after,
                occupancy_mode=occ,
                family=bank.mode,
            )
        except Exception:  # noqa: BLE001 - a display read must never break a surface
            _LOGGER.debug("current hold unavailable", exc_info=True)
            return None

    def current_hold_payload(self, now: datetime | None = None) -> dict[str, Any] | None:
        """The ``current_hold`` field of the status and timeline REST bodies (Issue #1404), display unit; None when
        no bank owns the thermostat (the schedule band is already ``ca_target_heat``/``ca_target_cool``)."""
        hold = self.current_hold(now)
        if hold is not None and hold.bank is None and hold.fireplace:
            return self.host.fireplace.hold_payload(hold)
        if hold is None or hold.bank is None:
            return None
        unit = self.host.config.get("temp_unit", "fahrenheit")
        after = hold.after_band or hold.schedule_band
        _lang = self.host.language
        _text_msg = hold_sentence_msg(hold, unit)
        _after_msg = hold_after_msg(hold, unit)
        _res = self.host.tou.phase
        return {
            "kind": "tou_bank",
            "mode": hold.bank.mode,
            "target": display_temp(hold.bank.target, unit),
            # Issue #1984: the target is the schedule's pre-heat / pre-cool limit, not the comfort-band edge.
            "limited": bool(
                _res is not None
                and getattr(_res, "limited", False) is True
                and getattr(_res, "schedule_id", None) == hold.bank.schedule_id
            ),
            "ends": hold.bank.ends.isoformat(),
            "schedule_id": hold.bank.schedule_id,
            "heat": display_temp(hold.band.floor, unit),
            "cool": display_temp(hold.band.ceiling, unit),
            "schedule_heat": display_temp(hold.schedule_band.floor, unit),
            "schedule_cool": display_temp(hold.schedule_band.ceiling, unit),
            "after_heat": display_temp(after.floor, unit),
            "after_cool": display_temp(after.ceiling, unit),
            # Issue #1341: the prose in the backend language, plus the same sentences as {key, params} wire messages.
            "text": i18n.render(_text_msg, _lang) if _text_msg is not None else None,
            "text_msg": _text_msg.to_wire() if _text_msg is not None else None,
            "after_text": i18n.render(_after_msg, _lang) if _after_msg is not None else "",
            "after_text_msg": _after_msg.to_wire() if _after_msg is not None else None,
        }

    def band_at_period_start(self, c: Any, at: datetime, expansion_f: float) -> ComfortBand:
        """The engine's band as a high-cost period starts at ``at``: widened by ``expansion_f`` (Away / Vacation), held
        by "When away: Off" (Issue #1985) or a Lower / Off period (Issue #1984), inside the safe temperatures."""
        occ = self.host.occupancy_mode
        return resolve_active_band(
            c,
            self.host.config,
            occupancy_mode=occ,
            now=at,
            tou_expansion_f=expansion_f,
            safety_hold=self.planned_safety_hold(occ, at),
            tou_peak=self.host.tou.peak_at(at),
        )

    def _armed_family(self, now: datetime) -> str | None:
        """The family the comfort-edge selector armed ("heat"/"cool"), for an occupied, awake home; else None.

        Issue #1404 (end-of-bank mirror): at a cool bank's end the band write can arm HEAT at the floor (the house sits
        there), so a surface keyed on the day's mode ("Cool at 76") contradicts the thermostat (heat 68). Read-only;
        None while asleep (the morning briefing is sent then and describes the day), away/vacation (the setback edge
        follows the day's mode) or when the selector has not resolved since the last non-selector mode change.
        """
        if self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) or _in_sleep_window(now, self.host.config):
            return None
        fam = self.host.engine.heat_or_cool.last_resolved_family
        return {"heating": "heat", "cooling": "cool"}.get(fam) if isinstance(fam, str) else None

    def linked_note(self) -> tuple[str, dict[str, Any]] | None:
        """What this zone does for the zones it is linked with (Issue #1986), for ``CurrentHold.linked``."""
        return self.host.linked_note()

    def safety_hold_now(self, now: datetime | None = None) -> SafetyHold | None:
        """The engine's ``safety_hold_now`` (Issue #1985), None for an engine without it (a test stub)."""
        fn = getattr(self.host.engine, "safety_hold_now", None)
        hold = fn(now) if callable(fn) else None
        return hold if isinstance(hold, SafetyHold) else None

    def planned_safety_hold(self, occupancy_mode: str, at: datetime | None = None) -> SafetyHold | None:
        """The engine's ``planned_safety_hold`` (Issue #1985), None for an engine without it (a test stub)."""
        fn = getattr(self.host.engine, "planned_safety_hold", None)
        hold = fn(occupancy_mode, at) if callable(fn) else None
        return hold if isinstance(hold, SafetyHold) else None

    def hold_at(self) -> Callable[[datetime, str], SafetyHold | None]:
        """``band_resolver_for``'s ``hold_at`` (Issue #1985): the planned hold for any instant and occupancy."""
        return lambda at, occupancy_mode: self.planned_safety_hold(occupancy_mode, at)

    # ---- the band ----

    def build(
        self,
        now: datetime,
        thermal_model: dict | None,
        hourly_forecast_override: list[dict] | None = None,
        *,
        with_tou_window: bool = True,
        with_tou_peaks: bool = True,
        occupancy_mode: str | None = None,
    ) -> list[dict]:
        """Compute the target-band schedule for *now* — the single shared implementation
        behind both ``get_chart_data()``'s own on-demand computation (which supplies its
        own live ``now`` and freshly-fetched ``thermal_model``) and the once-per-cycle
        cache built by ``resolve()`` below (Issue #514).

        Extracted verbatim from ``get_chart_data()`` (the canonical "call site A" per the
        Issue #514/#470 investigation) so there is exactly one place that builds the
        hourly-timestamp list, resolves the pre-cool trigger/target, and calls
        ``compute_target_band_schedule()`` — no second, independently-maintained copy of
        this block anywhere in the module.

        ``occupancy_mode`` (Issue #1425) overrides the zone's occupancy for a DISPLAY layer only (the home band drawn
        while the away timer has not applied the setback yet); every decision caller leaves it None.
        """
        _band_timestamps = []
        for _fc_entry in (
            hourly_forecast_override if hourly_forecast_override is not None else self.host.weather.hourly
        ) or []:
            _dt_str = _fc_entry.get("datetime") or _fc_entry.get("time")
            if not _dt_str:
                continue
            try:
                _dt_obj = datetime.fromisoformat(_dt_str)
                _band_timestamps.append(dt_util.as_local(_dt_obj) if _dt_obj.tzinfo else _dt_obj)
            except ValueError, TypeError:
                continue

        # Compute pre-cool band parameters for chart dip visualization
        _pc_trigger_h: float | None = None
        _pc_target: float | None = None
        # Issue #1378: eligibility is judged for the trigger's own night (after midnight that night wakes into
        # TODAY, not the classification's tomorrow), the same way the scheduler and the handler judge it.
        _pc_trigger_time = self.host.pre_cool_trigger_time() if self.host.classification else None
        _pc_held = self.host.held_pre_cool_span(now)
        if not self.host.zone_service().cool:
            _pc_trigger_time = _pc_held = None  # Issue #1544: no pre-cool dip drawn in a zone that cannot cool now
        if _pc_trigger_time is not None:
            _pc_modifier = self.host.pre_cool_modifier(_pc_trigger_time)
            if _pc_modifier is not None:
                _pc_local = dt_util.as_local(_pc_trigger_time)
                _pc_trigger_h = _pc_local.hour + _pc_local.minute / 60.0
                _pc_target = compute_pre_cool_target(self.host.config, _pc_modifier)

        band = list(
            compute_target_band_schedule(
                _band_timestamps,
                self.host.config,
                occupancy_mode if occupancy_mode is not None else self.host.occupancy_mode,
                now,
                thermal_model=thermal_model,
                classification=self.host.classification,
                pre_cool_trigger_h=_pc_trigger_h,
                pre_cool_target=_pc_target,
                pre_cool_from=_pc_trigger_time,
                pre_cool_held=_pc_held,
                tou_precondition_window=self.host.tou.bank_window() if with_tou_window else None,
                restore_hold=self.host.arrival_restore_held,
                tou_peaks=self.host.tou.peak_windows(now, timedelta(hours=48)) if with_tou_peaks else (),  # Issue #1984
            )
        )
        # Issue #1986: the hours this zone leaves its heating or cooling to a linked zone (forecast and chart alike)
        ae = self.host.running_engine
        if ae is None or not isinstance(getattr(ae, "_linked_hold", None), SafetyHold):
            return band
        return linked_band(band, now, ae._linked_hold, ae._linked_hold_ahead, self.host.config)

    def resolve(self) -> None:
        """Work out this cycle's band and keep it in ``schedule`` (Issue #514); the coordinator's
        ``_resolve_target_band_schedule()`` says when, and what comes before it."""
        self.schedule = self.build(dt_util.now(), self.host.band_model())

    def edges_now(self) -> tuple[float | None, float | None]:
        """Return this cycle's cached target-band lower/upper for the current instant
        (Issue #514).

        Reads ``self.schedule`` — resolved once per cycle by
        ``resolve()`` above — rather than recomputing the band.
        Per the Issue #514 design decision, ``chart_log`` entries persist an immutable
        per-cycle snapshot of "what was the target at time T"; that snapshot must come
        from the same single choke-point computation every other consumer reads this
        cycle, never a fresh independent recompute (that would just reintroduce the
        call-site-divergence bug class Phase 2 closed).

        The schedule is keyed by hourly forecast timestamps, not "now" itself, so this
        picks the latest entry at-or-before now (the hour bucket currently in effect),
        falling back to the earliest available entry if now precedes every entry (e.g.
        immediately after startup, before the first forecast hour has passed).

        Returns ``(None, None)`` if no schedule has been resolved yet (e.g. an
        event-driven chart_log write firing before the first cycle's
        ``resolve()`` call, or a partially-instantiated test
        coordinator) — callers persist that as a null-safe "unknown", never a guess.
        """
        schedule = self.schedule
        if not schedule:
            return None, None
        chosen = band_entry_at(schedule, dt_util.now())
        if live_periods(self.host.config) is not None:
            # Issue #2004: a comfort period can start or end inside the hour the cached entry covers.
            now = dt_util.now()
            model = self.host.band_model()
            chosen = next(iter(self.build(now, model, [{"datetime": now.isoformat()}])), chosen)
        return chosen.get("lower"), chosen.get("upper")

    def comfort_band_now(self) -> tuple[float | None, float | None]:
        """Resolve the currently-active (comfort_heat, comfort_cool) band.

        Issue #481: incident detection previously compared indoor temp against the static
        daytime ``comfort_heat``/``comfort_cool`` config values, even during the sleep window
        (or away/vacation setback) — producing false-positive ``comfort_undertemp`` incidents
        when indoor was correctly within the active sleep band but below the (inapplicable)
        daytime floor. Routes through ``select_comfort_band()`` — the same resolver
        ``api.py``'s ``ca_target_heat``/``ca_target_cool`` fields and ``automation.py``'s
        setpoint-writing handlers already use (Issue #402/#462) — instead of a third
        independent inline implementation of this branch.

        Falls back to the same sleep/day-only heuristic ``api.py`` uses when no classification
        is available yet (e.g. right after HA restart, before the first classification cycle
        completes), matching that precedent rather than inventing a new fallback.
        """
        classification = self.host.classification
        if classification is not None:
            # Issue #1054/#1080: one resolver -- the engine's -- for every read-only surface (the
            # engine is built unconditionally in __init__, so there is no engine-less branch).
            band = self.host.decide_sync(self.host.engine._resolved_comfort_band, classification)
            return band.floor, band.ceiling
        return fallback_edges_without_classification(dt_util.now(), self.host.config)

    # ---- what the house aims for ----

    def effective_target_now(
        self,
        *,
        hvac_mode: str | None,
        target_temp: float | None,
        fan_status: str,
    ) -> tuple[float | None, str | None]:
        """Issue #998: whatever temperature the house is actually being steered
        toward right now, regardless of which mechanism is doing the steering.

        Unlike ``nat_vent_target_now()`` (which is chart-only and goes ``None``
        the moment there's no formal nat-vent *session*), this is meant to always
        have an answer during normal operation. Priority:

        1. HVAC actively driving (mode not "off", a real commanded setpoint is
           present) — the thermostat's own setpoint.
        2. A CA-relevant fan mechanism is physically running — ground-truth aware
           via ``fan_status.is_ca_fan_running()``, the existing single source of
           truth for this exact distinction (covers a real nat-vent session, a
           manual RF-remote override, or an untracked-but-real run) — the
           nat-vent-style cycling target (``_fan_cycling_target()``), the same
           number the fan is actually cycling around regardless of *why* it's on.
        3. Otherwise (nothing actively running — windows open or closed, idle) —
           the passive comfort-band edge from ``comfort_band_now()``
           (the same resolver already used for incident detection and ``api.py``'s
           ``ca_target_heat``/``ca_target_cool`` fields), matching the day's active
           direction (heat → floor, else → ceiling) — what the house is
           structurally trying to stay within even with nothing running.

        Returns ``(value, source)`` where ``source`` is ``"hvac"``, ``"whf"``, or
        ``"passive"`` — lets a display pick the right label/color without
        re-deriving this same priority logic.
        """
        # Issue #1956 (alpha on only): while the heating is let to coast (overshoot limiter, bedtime early stop) the
        # house is aiming for the lowered heat target, also observe-only, so hardware CA does not drive can follow it.
        coast = self.host.coast_view()
        if coast is not None:
            return float(coast["heat_f"]), "hvac"
        if hvac_mode not in (None, "", "off") and target_temp is not None:
            return target_temp, "hvac"
        if is_ca_fan_running(fan_status):
            return self._fan_cycling_target(), "whf"
        _lower, _upper = self.comfort_band_now()
        _heat_direction = bool(self.host.classification and self.host.classification.hvac_mode == "heat")
        return (_lower if _heat_direction else _upper), "passive"

    def _fan_cycling_target(self) -> float:
        """This cycle's real nat-vent-style thermostatic cycling target — the same
        number ``automation.py``'s live ``natural_vent.nat_vent_temperature_check()`` cycles the
        fan around — computed unconditionally (Issue #998), independent of whether
        a formal nat-vent *session* is open. ``nat_vent_target_now()`` below wraps
        this with the ``natural_vent.active`` gate its own (chart-only) contract
        requires; ``effective_target_now()`` calls this directly for any
        physically-running fan mechanism (a manual override or untracked run
        included), since the cycling formula itself doesn't care why the fan is on.
        """
        return self._fan_cycling_band().target

    def _fan_cycling_band(self) -> NatVentBand:
        """The nat-vent band points in force now, from the one pure ``nat_vent_band()`` (Issue #1872)."""
        comfort_heat = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
        return nat_vent_band(
            comfort_heat_raw=comfort_heat,
            comfort_cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
            sleep_heat=float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat)),
            in_sleep_window=_in_sleep_window(dt_util.now(), self.host.config),
            hysteresis=float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
        )

    def nat_vent_target_now(self) -> float | None:
        """This cycle's real nat-vent thermostatic cycling target, or None if nat-vent is
        not currently active (Phase 3a, chart target-line).

        Uses the shared ``nat_vent_cycling.compute_nat_vent_target()`` helper (Phase 3a-pre
        DRY consolidation) — the same formula ``automation.py``'s live
        ``natural_vent.nat_vent_temperature_check()`` decision path uses — rather than re-deriving the
        comfort-midpoint/sleep-floor math a third time here. Only meaningful while
        ``automation_engine._natural_vent_active`` is True; callers persist ``None``
        otherwise, matching the field's documented semantics in ``chart_log.append()``.
        """
        if not (self.host.engine and self.host.engine.natural_vent.active):
            return None
        return self._fan_cycling_target()

    def nat_vent_cycling_band(self) -> dict[str, float | None]:
        """Return the WHF fan's on/off cycling band (Issue #400/#402).

        Mirrors automation.py's natural_vent.nat_vent_temperature_check() sleep-window branch exactly,
        so the dashboard always matches the fan's actual cycling behavior. This is the
        single source of truth for the cycling target/on_threshold/off_threshold — extracted
        (Issue #402 follow-up) so the debug state and the main status endpoint both call
        this instead of each recomputing the formula, which is exactly the "fix one
        duplicate implementation, miss the sibling" pattern that caused #400 and part of
        #402 in the first place.

        NOTE: despite the "target" name, these describe the WHF fan's on/off CYCLING
        midpoint — the range the fan hunts within while a nat-vent session is active. This
        is NOT a thermostat setpoint and is never written to the climate entity; do not
        confuse it with comfort_heat/comfort_cool or the armed comfort-band ceiling/floor.
        """
        # Issue #1872: target, on and off all read the one nat_vent_band() the live cycling uses (Phase 3a-pre had
        # routed only the target through the shared formula; the on/off points were still re-derived here).
        if self.nat_vent_target_now() is None:
            return {"nat_vent_target": None, "nat_vent_on_threshold": None, "nat_vent_off_threshold": None}
        band = self._fan_cycling_band()
        return {
            "nat_vent_target": band.target,
            "nat_vent_on_threshold": band.on,
            "nat_vent_off_threshold": band.off,
        }

    def observed_thermostat(self) -> tuple[str, float | None] | None:
        """Observe-only (automation off): the thermostat's live ``(mode, setpoint_f)`` for the display forecasts
        (Issue #1775), or None while automation is on (the plan applies). Setpoint is None unless heat or cool.
        A READ; display only."""
        if self.host.automation_on:
            return None
        entity = self.host.controlled_thermostat()
        climate = self.host.hass.states.get(entity)
        if climate is None:
            return None
        return str(climate.state), self.host.readings.setpoint_of(
            entity
        )  # mode and setpoint of one thermostat (the lead)

    def log_narrow_bands(self) -> None:
        """Name a narrow or inverted setpoint band as the cause of what follows from it (Issue #1514).

        Setup warns about these (``setpoint_combinations``, Issue #1347) and saves them on a second submit. What follows
        from them is expected (owner ruling 2026-11-10): heat and AC taking turns, and at night natural ventilation
        aiming at ``sleep_heat + hysteresis``, which a sleep band narrower than that puts outside the band. Logged once
        per start (a reload re-runs setup) so the cause is in the log next to the behaviour.
        """
        state = self.host.hass.states.get(self.host.config.get("climate_entity", ""))
        attrs: Mapping[str, Any] = (state.attributes or {}) if state is not None else {}
        modes = attrs.get("hvac_modes")
        supports_heat = supports_cool = None
        if isinstance(modes, (list, tuple)) and modes:
            supports_heat = any(m in modes for m in ("heat", "heat_cool", "auto"))
            supports_cool = any(m in modes for m in ("cool", "heat_cool", "auto"))
        values = {k: self.host.config.get(k) for k in BAND_LABELS} | {
            k: self.host.config.get(k) for k in ("comfort_cool", "setback_cool", "sleep_cool")
        }
        for field, key in narrow_band_findings(
            values, supports_heat=supports_heat, supports_cool=supports_cool
        ).items():
            label = BAND_LABELS.get(field, field)
            _LOGGER.warning(
                "Setpoint band '%s' is %s (setup warns under a %.0f F gap; it was saved after that warning). Expected "
                "while it is in force: the heat and AC may take turns%s",
                label,
                "inverted: heat at or above cool" if key == WARN_BAND_INVERTED else "narrow",
                MIN_HEAT_COOL_GAP_F,
                ", and overnight natural ventilation may aim outside the sleep band" if label == "sleep" else "",
            )
