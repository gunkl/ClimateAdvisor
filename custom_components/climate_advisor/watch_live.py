"""What Climate Advisor checks about itself in the running zone: household promises, hard invariants and incidents.

Occupant view: when the house does not get what Climate Advisor promises (the AC and the whole-house fan run at once,
the fan runs in a closed house, the comfort range is not kept), it is noticed, written down and, for the serious ones,
announced.

Everything here only watches. It never commands the equipment: the fixes stay in the engine.

* Household promises (Issue #1128): readings, commands and events go into a journal in memory, and the pure checks in
  ``invariant_watchdog`` judge it every five minutes. A restart is a clean slate: no history, no false alarm. How often
  each promise was missed is saved (``promise_stats``, 30 days).
* Hard invariants (Issue #749): checked on ground truth in every planning cycle.
* Incidents: patterns in the Activity events and comfort misses, for later review.

The promise layer is synchronous, in memory and wrapped: a fault in it must never abort a thermostat listener, a command
or an update cycle. The coordinator calls each step at a fixed place, because evidence is taken before anything acts on
it.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from homeassistant.util import dt as dt_util

from . import i18n
from .const import (
    AC_WHF_OVERLAP_TOLERANCE_S,
    COMFORT_DEVIATION_FLOOR_F,
    COMFORT_SWING_TOLERANCE_MAX_F,
    CONF_FAN_MODE,
    FAN_MODE_DISABLED,
)
from .fan_status import is_ca_fan_running
from .hvac_action import is_hvac_action_active
from .hvac_command_result import hvac_outcome_label
from .incident_payload import build_incident_payload
from .invariant_watchdog import (
    LEVEL_ALERT,
    PROMISES,
    SCOPE_HOME,
    PromiseConfig,
    run_invariant_checks,
    run_promise_checks,
    run_promise_excused,
)
from .promise_journal import (
    PROMISE_STATS_WINDOW_DAYS,
    Command,
    PromiseJournal,
    Reading,
    bump_promise_excused,
    bump_promise_stats,
    engine_comfort_target_f,
    prune_promise_stats,
    sanitize_promise_stats,
)
from .safety_hold import SafetyHold
from .swing import swing_tolerance, thermostat_holds_direction
from .temperature import read_state_temp_f, to_fahrenheit
from .thermostat_profile import fan_command_starts_blower
from .whf_safety_decision import house_is_sealed
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .comfort_stall_live import ComfortStallLive
    from .coordinator import ClimateAdvisorCoordinator, _ThermostatNow
    from .remote_offset import RemoteLoopComfortView

_LOGGER = logging.getLogger(__name__)


# Issue #1341: promise key -> the Debug tab's label (catalog key).
_PROMISE_LABEL_KEYS: Final[dict[str, str]] = {
    "settling_flip": "status.promise.settling_flip",
    "ac_whf_mutex": "status.promise.ac_whf_mutex",
    "observe_only_silence": "status.promise.observe_only_silence",
    "override_respected": "status.promise.override_respected",
    "no_blind_fan_start": "status.promise.no_blind_fan_start",
    "blind_fan_continue": "status.promise.blind_fan_continue",
    "mode_flip_rate": "status.promise.mode_flip_rate",
    "comfort_kept": "status.promise.comfort_kept",
    "whf_sealed": "status.promise.whf_sealed",
    "heat_cool_settles": "status.promise.heat_cool_settles",
}


# The Analysis tab's list of misses (status payload ``promise_summary.misses``) is capped: the status is polled.
PROMISE_SUMMARY_MAX_MISSES: Final[int] = 200


def _promise_miss_rows(promise: str, entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Every miss of one promise's (pruned) stats entry, for the Analysis tab's list (display-safe: times, counts and
    the ``notify.promise_*`` sentence only). A day with more misses than records is listed once, without a time."""
    out: list[dict[str, Any]] = []
    recorded: dict[str, int] = {}
    for item in entry.get("misses") or []:
        ts = item.get("ts") if isinstance(item, dict) else None
        if not isinstance(ts, str):
            continue
        day = ts[:10]
        with contextlib.suppress(ValueError, TypeError):
            day = datetime.fromisoformat(ts).astimezone(dt_util.now().tzinfo).date().isoformat()
        recorded[day] = recorded.get(day, 0) + 1
        out.append({"promise": promise, "ts": ts, "date": day, "count": 1, "msg": item.get("msg")})
    for day, count in (entry.get("days") or {}).items():
        untimed = count - recorded.get(day, 0) if isinstance(count, int) else 0
        if untimed > 0:
            out.append({"promise": promise, "ts": None, "date": day, "count": untimed, "msg": None})
    return out


class WatchHost(ZoneHost):
    """What only this part asks of its zone: the evidence it judges."""

    # ---- the equipment and the house ----

    @property
    def automation_enabled(self) -> bool:
        return bool(self._c._automation_enabled)

    def fan_runs(self) -> bool | None:
        """Whether the whole-house fan physically runs (None: not known)."""
        return self._c.fan.physical_state()

    def fan_profile(self) -> Any:
        """What the fan modes of the thermostat in use do."""
        return self._c.thermostat.fan_profile()

    def contacts_open(self) -> bool | None:
        """Whether a monitored door or window counts as open; None without sensors."""
        if not self._c.openings.sensors:
            return None
        # Issue #1177: the enforcer's own reading (``whf_safety.sensor_readings``) and verdict
        # (``house_is_sealed``), so the whf_sealed promise can never disagree with it -- including for a
        # MISSING sensor, which gets the same 60 s from start-up instead of counting closed at once.
        return not house_is_sealed(self._c.whf_safety.sensor_readings()[0])

    def acting_occupancy(self) -> str | None:
        """The occupancy mode Climate Advisor acts on now."""
        return self._c._promise_occupancy()

    # ---- what was said and planned ----

    @property
    def event_log(self) -> list[dict[str, Any]]:
        """The Activity events, oldest first. Read only."""
        return self._c._event_log

    @property
    def last_cycle(self) -> dict[str, Any]:
        """The values the last planning cycle published."""
        return self._c.data or {}

    @property
    def comfort_stall(self) -> ComfortStallLive:
        return self._c.comfort_stall

    # ---- comfort ----

    def comfort_band_now(self) -> tuple[float | None, float | None]:
        """The (heat, cool) comfort edges in force now: asleep, awake or away."""
        return self._c.target_band.comfort_band_now()

    def tolerates_deviation(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """Whether a reading outside the comfort range is expected behaviour, not a comfort failure."""
        return self._c.comfort_score.tolerates(indoor, comfort_heat, comfort_cool)

    def learned_swings(self) -> tuple[float | None, float | None]:
        """The thermostat's learned swing for heating and cooling, in F."""
        return self._c.swing.learned()

    def remote_loop_view(self) -> RemoteLoopComfortView | None:
        """What the loop that steers by a remote sensor does now."""
        return self._c.comfort_score.remote_loop_view()

    def indoor_source_role(self, entity: str, reading: Any) -> str | None:
        """What the sensor behind the room reading is (bedroom sensor, thermostat, ...)."""
        return self._c.sensor_health.source_role(entity, reading)


class WatchLive(ZonePart):
    """One zone's promise journal and counters, the invariant check and the incident scan. Event loop only."""

    state_key = "promise_stats"
    host: WatchHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = WatchHost(coordinator)
        self._journal = PromiseJournal()  # in memory only
        self._stats: dict[str, dict[str, Any]] = {}  # saved, capped, validated
        self._armed_logged = False

    # Per-promise counters live across days (the "two quiet weeks" evidence, Issue #1128).
    def restore(self, raw: Any) -> None:
        # Issue #1490: only the last 30 days are kept; pre-#1490 lifetime totals are discarded here.
        self._stats = sanitize_promise_stats(raw, {p.key for p in PROMISES}, dt_util.now())

    def save(self) -> dict[str, Any]:
        """Always written, also when empty. Capped (<= number of promises) and type-validated again on load."""
        return {"promise_stats": dict(self._stats)}

    @property
    def stats(self) -> dict[str, dict[str, Any]]:
        """How often each promise was missed or excused in the last 30 days. Read only."""
        return self._stats

    # ---- hard invariants (Issue #749) ----

    def check_invariants(self, *, hvac_action: str | None) -> list:
        """Check hard system invariants and alert on any violation (Issue #749).

        Detect-and-alert only — never issues a corrective command. The automation
        engine's own command-layer fixes (e.g. ``fan_owner.deactivate()``) are the sole
        enforcement path for the invariants checked here; see invariant_watchdog.py's
        module docstring for the full rationale. Reads ground truth directly
        (``hvac_action`` from the caller, ``fan.physical_state()`` here) rather than
        any derived/session-blended status — see Issue #739/#748.
        """
        violations = [
            v
            for v in run_invariant_checks(
                hvac_action=hvac_action,
                whf_physically_on=self.host.fan_runs(),
                fan_mode=self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            )
            if v.name != "ac_whf_mutex" or self._overlap_confirmed()
        ]
        for violation in violations:
            _LOGGER.critical("Hard invariant violated: %s — %s", violation.name, violation.detail)
            # Issue #1128 (K4): one dedup slot PER invariant, so two interleaved violations cannot thrash.
            if self.host.engine is None or self.host.engine._recent_duplicate(
                f"invariant_violation:{violation.name}", (violation.name,), window_seconds=300
            ):
                continue
            self.host.emit_event(
                "invariant_violation",
                {
                    "invariant": violation.name,
                    "detail": violation.detail,
                    "detail_msg": violation.detail_msg.to_wire() if violation.detail_msg is not None else None,
                },
            )
            self.host.notify(
                i18n.Msg("notify.title.invariant_violated"),
                i18n.Msg("notify.invariant_violated", detail=violation.detail_msg or violation.detail),
                "invariant_violation",
            )
        return violations

    def _overlap_confirmed(self) -> bool:
        """True when the AC/fan overlap has lasted at least ``AC_WHF_OVERLAP_TOLERANCE_S`` (Issue #1144).

        Asks the same P2 judge the household-promise layer uses (one authoritative definition of the
        mutex), over the journal with a current reading recorded first. Fails toward alerting: if the
        journal cannot answer, the instantaneous violation stands.
        """
        try:
            self.record_reading()
            window = self._journal.window(dt_util.now())
            cfg = PromiseConfig.from_config(
                self.host.config, p2_min_overlap_s=AC_WHF_OVERLAP_TOLERANCE_S, p2_excuse_observe_only=False
            )
            return any(h.promise == "ac_whf_mutex" for h in run_promise_checks(window, cfg, scope=SCOPE_HOME))
        except Exception:
            _LOGGER.debug(
                "AC/WHF overlap confirmation unavailable; alerting on the instantaneous reading", exc_info=True
            )
            return True

    # ---- household promises (Issue #1128) ----

    def _reading_now(self, now: datetime) -> Reading:
        """One ground-truth observation for the journal (all temperatures internal degF)."""
        unit = self.host.config.get("temp_unit", "fahrenheit")
        cs = self.host.hass.states.get(self.host.controlled_thermostat())
        mode = cs.state if cs is not None and cs.state not in ("unavailable", "unknown", "") else None
        attrs = cs.attributes if cs is not None else {}
        action = attrs.get("hvac_action") or None
        classification = self.host.classification
        service = self.host.zone_service()
        return Reading(
            ts=now,
            hvac_mode=mode,
            hvac_action=str(action) if action else None,
            indoor_f=self.host.indoor_temp(),
            outdoor_f=self.host.outdoor_temp,
            forecast_high_f=classification.today_high if classification is not None else None,
            setpoint_f=read_state_temp_f(cs, "temperature", unit) if cs is not None else None,
            setpoint_low_f=read_state_temp_f(cs, "target_temp_low", unit) if cs is not None else None,
            setpoint_high_f=read_state_temp_f(cs, "target_temp_high", unit) if cs is not None else None,
            comfort_target_f=self._comfort_target(),
            fan_on=self.host.fan_runs(),
            contacts_open=self.host.contacts_open(),
            automation_enabled=bool(self.host.automation_enabled),
            occupancy=self.host.acting_occupancy(),
            # Issue #1544: P7 judges the DEFENDED view (a side the safety release runs now is judged).
            serves_heat=service.defends("heat"),
            serves_cool=service.defends("cool"),
            fireplace_hold=self.host.fireplace.hold_in_force(),
            tou_peak_adjusted=self.peak_adjusted(),
            zone_hvac_action=self._zone_hvac_action(),
        )

    def _zone_hvac_action(self) -> str | None:
        """Issue #1546: with a second thermostat, what the zone's equipment does, for the AC / whole-house-fan mutex
        promise only (every other check reads the lead's mode, action and setpoint). None for one thermostat."""
        if self.host.sources.router is None:
            return None
        return self.host.engine.zone_hvac_action()

    def peak_adjusted(self) -> bool | None:
        """Issue #1984: whether a "Lower" (or, part C, "Off") high-cost period, or a zone this one is linked with
        (Issue #1986), changes the band in force now, for the comfort-kept promise (None: no engine or
        classification)."""
        if getattr(self.host, "engine", None) is None or getattr(self.host, "classification", None) is None:
            return None
        # Issue #1986: heating or cooling left to a linked zone is the occupant's choice too, held at the safe limits
        linked = getattr(self.host.engine, "_linked_hold", None)
        if isinstance(linked, SafetyHold) and (linked.heat or linked.cool):
            return True
        mode = getattr(self.host.classification, "hvac_mode", None)
        return mode in ("heat", "cool") and self.host.peak_holds(mode)

    def _comfort_target(self) -> float | None:
        """The comfort target behind the setpoint while the remote loop holds an offset, for P7 (Issue #1678)."""
        return engine_comfort_target_f(getattr(self.host, "engine", None))

    def record_reading(self) -> None:
        try:
            self._journal.record_reading(self._reading_now(dt_util.now()))
        except Exception:
            _LOGGER.debug("Household promise reading skipped", exc_info=True)

    def record_event(self, now: datetime, event_type: str, data: dict) -> None:
        try:
            self._journal.on_event(now, event_type, data)
        except Exception:
            _LOGGER.debug("Household promise event skipped: type=%s", event_type, exc_info=True)

    def observe_command(self, domain: str, service: str, data: dict[str, Any], kind: str) -> None:
        """Journal one command CA is about to send (engine choke point and the fan reconcile path)."""
        try:
            unit = self.host.config.get("temp_unit", "fahrenheit")
            temp = data.get("temperature")
            setpoint_f = to_fahrenheit(float(temp), unit) if isinstance(temp, (int, float)) else None
            if domain == "climate":
                target, mode = "thermostat", data.get("hvac_mode") or data.get("fan_mode")
                # Issue #1556: a fan_mode command's effect comes from this thermostat's profile ("Low" is fan ON on a
                # T6 Pro), so the promise checks see a fan start whatever the vendor calls it.
                fan_on = (
                    fan_command_starts_blower(data.get("fan_mode"), self.host.fan_profile())
                    if service == "set_fan_mode"
                    else None
                )
            else:
                target, mode, fan_on = "fan", None, service == "turn_on" if service in ("turn_on", "turn_off") else None
            self._journal.record_command(
                Command(
                    ts=dt_util.now(),
                    target=target,
                    service=service,
                    mode=str(mode) if mode is not None else None,
                    setpoint_f=setpoint_f,
                    fan_on=fan_on,
                    origin="ca",
                    automation_enabled=bool(self.host.automation_enabled),
                    indoor_f=self.host.indoor_temp(),
                    cause=getattr(self.host.engine, "_mode_change_reason", None),
                )
            )
        except Exception:
            _LOGGER.debug("Household promise command skipped: kind=%s service=%s", kind, service, exc_info=True)

    def summary(self) -> dict[str, Any] | None:
        """Compact, display-safe digest of the household-promise counters (Issue #1128 I8).

        Counts per promise and the last-hit time only -- no evidence, entity ids or settings.
        Issue #1490: counts cover the last ``PROMISE_STATS_WINDOW_DAYS`` (30) days; the stats are pruned
        here first. ``None`` when nothing missed in that window, so the Debug tab shows nothing.

        ``misses`` lists every miss in the window for the Analysis tab, newest first: ``{promise, ts, msg}`` where
        ``msg`` is the occupant sentence (a ``notify.promise_*`` message wire, or None). A miss counted before each
        miss was recorded (an older version) is listed by day: ``{promise, date, count, ts: None, msg: None}``.
        """
        stats = self._stats
        if not isinstance(stats, dict) or not stats:
            return None
        prune_promise_stats(stats, dt_util.now())
        rows = []
        misses: list[dict[str, Any]] = []
        for spec in PROMISES:
            entry = stats.get(spec.key)
            if not isinstance(entry, dict):
                continue
            hits = entry.get("hits")
            if not isinstance(hits, int) or isinstance(hits, bool) or hits <= 0:
                continue
            misses.extend(_promise_miss_rows(spec.key, entry))
            last = entry.get("last_ts")
            _label_key = _PROMISE_LABEL_KEYS.get(spec.key)
            _label_msg = (
                i18n.Msg(_label_key, n=spec.label)
                if _label_key
                else i18n.Msg("status.promise.other", n=spec.label, promise=spec.key.replace("_", " "))
            )
            rows.append(
                {
                    "promise": spec.key,
                    "label": i18n.render(_label_msg, i18n.hass_language(getattr(self.host, "hass", None))),
                    "label_msg": _label_msg.to_wire(),
                    "hits": hits,
                    "last_hit": last if isinstance(last, str) else None,
                }
            )
        if not rows:
            return None
        misses.sort(key=lambda m: (m["date"], m["ts"] or ""), reverse=True)
        return {
            "promises": rows,
            "total_hits": sum(r["hits"] for r in rows),
            "window_days": PROMISE_STATS_WINDOW_DAYS,
            # the newest PROMISE_SUMMARY_MAX_MISSES; an older one is counted in ``misses_not_listed``
            "misses": misses[:PROMISE_SUMMARY_MAX_MISSES],
            "misses_not_listed": sum(m["count"] for m in misses[PROMISE_SUMMARY_MAX_MISSES:]),
        }

    def tick(self) -> None:
        """5-minute heartbeat: record a reading, then evaluate (never raises)."""
        try:
            self.record_reading()
            self._evaluate()
        except Exception:
            _LOGGER.warning("Household promise evaluation failed; will retry next tick", exc_info=True)

    def _evaluate(self) -> list:
        """Run the home-scope promise checks and report each NEW hit (Issue #1128).

        Promise 2 (the AC/WHF mutex) keeps its existing alerting path in ``check_invariants``
        and is skipped here. Promise 9 (whf_sealed, Issue #1144) ALERTS: a WARNING, an
        ``invariant_violation`` event and one notification per episode. Every other promise is
        LOG-ONLY today: a WARNING line and an ``invariant_violation`` event with ``severity="log"``
        -- no notification, no Status line.
        Promotion to alert is a one-line ``home_level`` change in ``invariant_watchdog.PROMISES``.
        """
        journal = self._journal
        if not self._armed_logged:
            self._armed_logged = True
            _LOGGER.info(
                "Household promises armed: alert=%s log=%s",
                ",".join(p.key for p in PROMISES if p.home_level == LEVEL_ALERT),
                ",".join(p.key for p in PROMISES if p.home_level == "log"),
            )
        now = dt_util.now()
        window = journal.window(now)
        cfg = PromiseConfig.from_config(self.host.config, p2_min_overlap_s=AC_WHF_OVERLAP_TOLERANCE_S)
        hits = run_promise_checks(window, cfg, scope=SCOPE_HOME)
        # Issue #1260: time a promise did not count under a named exception, counted apart from hits.
        excused_changed = False
        try:  # bookkeeping only: a failure here must never stop the hits below (P9 alerts) from being reported
            for ex in run_promise_excused(window, cfg, scope=SCOPE_HOME):
                new_run, added = journal.excused_progress(ex.key, ex.intervals)
                if new_run or added > 0:
                    bump_promise_excused(self._stats, ex.promise, ex.excused_by, ex.ts, added, new_run=new_run, now=now)
                    if new_run:
                        excused_changed = True  # persist when a run opens; its growth rides along with later saves
                        _LOGGER.info(
                            "Household promise excused: promise=%s excused_by=%s side=%s",
                            ex.promise,
                            ex.excused_by,
                            dict(ex.evidence).get("side"),
                        )
        except Exception:
            _LOGGER.warning("Household promise excused-time bookkeeping failed", exc_info=True)
        reported = []
        for hit in hits:
            if hit.promise == "ac_whf_mutex":
                continue  # existing alert path (state promise, 300 s dedup per invariant)
            if not journal.is_new(hit.key):
                _LOGGER.debug("Household promise already reported: promise=%s key=%s", hit.promise, hit.key)
                continue
            spec = next(p for p in PROMISES if p.key == hit.promise)
            evidence = " ".join(f"{k}={v}" for k, v in hit.evidence)
            _LOGGER.warning(
                "Household promise missed (%s): promise=%s %s",
                "alert" if spec.home_level == LEVEL_ALERT else "log only",
                hit.promise,
                evidence,
            )
            bump_promise_stats(
                self._stats, hit.promise, hit.ts, now, hit.msg.to_wire() if hit.msg is not None else None
            )
            self.host.emit_event(
                "invariant_violation",
                {
                    "invariant": hit.promise,
                    "detail": hit.detail,
                    "detail_msg": hit.msg.to_wire() if hit.msg is not None else None,
                    "promise": spec.label,
                    "severity": spec.home_level,
                    "episode_ts": hit.ts.isoformat(),
                },
            )
            if spec.home_level == LEVEL_ALERT:
                # Issue #1144: promise 9 (whf_sealed) alerts. Promise 2 has its own path above. The journal's
                # is_new() dedup already limits this to one alert per episode.
                self.host.notify(
                    i18n.Msg("notify.title.whf_sealed_promise"),
                    i18n.Msg("notify.whf_sealed_promise", detail=hit.msg or hit.detail),
                    "invariant_violation",
                )
            reported.append(hit)
        if reported or excused_changed:
            self.host.spawn(self.host.save_state())
        return reported

    # ---- incidents ----

    def _emit_incident(
        self,
        incident_class: str,
        incident_id: str,
        extra: dict | None = None,
        *,
        comfort_heat: float | None = None,
        comfort_cool: float | None = None,
    ) -> None:
        """Emit an incident_detected event into the event log.

        ``comfort_heat``/``comfort_cool`` default to the currently-active band (Issue #481,
        via ``target_band.comfort_band_now()``) rather than the static daytime config values,
        so the persisted incident record reflects the band that was actually active — not
        always the flat daytime numbers — for anyone reviewing incident history later. Callers
        that already resolved the active band (e.g. ``detect_incidents()``) may pass
        it explicitly to avoid re-resolving it.
        """
        # One incident, one record: detect_incidents() re-scans the last 35 minutes of the event log
        # on every coordinator refresh, so an override/occupancy incident (id = the triggering event's time)
        # was re-emitted on each refresh while it stayed in that window (Issue #1144: the safety enforcer's
        # extra refreshes made the repeat adjacent in the log). Same class + id already logged -> skip.
        if any(
            e.get("type") == "incident_detected"
            and e.get("incident_class") == incident_class
            and e.get("incident_id") == incident_id
            for e in self.host.event_log[-100:]
        ):
            return
        if comfort_heat is None or comfort_cool is None:
            _resolved_heat, _resolved_cool = self.host.comfort_band_now()
            comfort_heat = _resolved_heat if comfort_heat is None else comfort_heat
            comfort_cool = _resolved_cool if comfort_cool is None else comfort_cool
        # Issue #1049: one shared payload builder (incident_payload.py) for this emitter and
        # the engine's — no second _emit_incident.
        payload = build_incident_payload(
            incident_class,
            incident_id,
            comfort_heat=comfort_heat,
            comfort_cool=comfort_cool,
            occupancy_mode=(self.host.engine._occupancy_mode if self.host.engine else None),
            extra=extra,
        )
        self.host.emit_event("incident_detected", payload)

    def _thermostat_context(self) -> dict[str, Any]:
        """What the thermostat is doing and what Climate Advisor last tried (Issue #1049, change 8).

        Added to comfort incidents so "house too cold/hot" says whether the thermostat was
        Off, in the wrong mode, or idle, and what CA last asked of it. Temperatures stay
        internal Fahrenheit (renderers convert).
        """
        ae: AutomationEngine | None = self.host.engine  # None on a partially built coordinator (tests)
        ctx: dict[str, Any] = {}
        if ae is None:
            return ctx
        state = self.host.hass.states.get(ae.climate_entity)
        if state is not None:
            ctx["thermostat_mode"] = getattr(state, "state", None)
            attrs = getattr(state, "attributes", None)
            if isinstance(attrs, dict):
                ctx["thermostat_action"] = attrs.get("hvac_action")
        mode = getattr(ae, "_last_commanded_hvac_mode", None)
        if isinstance(mode, str):
            ctx["last_commanded_mode"] = mode
            setpoint = getattr(ae, "_pending_setpoint_single", None)
            if isinstance(setpoint, (int, float)) and not isinstance(setpoint, bool):
                ctx["last_commanded_setpoint_f"] = float(setpoint)
            rec = getattr(ae, "_hvac_write_record", None)
            ctx["last_command_result"] = hvac_outcome_label(getattr(rec, "result", None))
        return ctx

    def _hysteresis_context(self, direction: str) -> dict[str, Any]:
        """Why a comfort incident fired despite the swing tolerance: the tolerance used for ``direction``.

        ``direction`` is ``"heat"`` (under-temperature) or ``"cool"`` (over-temperature). Recorded in the
        incident payload (Issue #1258): ``swing_tolerance_f`` (degF delta, floored at 0.5, capped at 2.5), its source
        (``learned`` / ``default``, with `` (capped)`` when the cap bit) and whether the thermostat mode let it
        apply at all. Issue #1678: ``tolerance_f`` / ``tolerance_kind`` name the tolerance that judged the reading:
        ``remote_loop`` (the loop's measured swing + one sensor step, capped at 2.5), ``thermostat_swing`` or
        ``fixed`` (0.5 F, the thermostat mode does not hold this side).
        """
        swing_heat, swing_cool = self.host.learned_swings()
        tol, source = swing_tolerance(swing_heat if direction == "heat" else swing_cool)
        applied = thermostat_holds_direction(direction, self.host.thermostat_mode())
        view = self.host.remote_loop_view()
        if view is not None and view.mode == direction and applied:
            kind = "remote_loop"
            used = min(view.swing_f + view.sensor_step_f, COMFORT_SWING_TOLERANCE_MAX_F)
        elif applied:
            kind, used = "thermostat_swing", tol
        else:
            kind, used = "fixed", COMFORT_DEVIATION_FLOOR_F
        return {
            "swing_tolerance_f": round(tol, 3),
            "swing_tolerance_source": source,
            "swing_tolerance_applied": applied,
            "tolerance_f": round(used, 3),
            "tolerance_kind": kind,
        }

    def _indoor_context(self) -> dict[str, Any]:
        """Which sensor the comfort incident judged, and the comfort target behind the setpoint (Issue #1678).

        ``indoor_source_name`` (the sensor's friendly name, as the Activity table's source-change rows already show
        it), ``indoor_source_role`` (``sleep_sensor`` / ``finer_sensor`` / ``thermostat`` / ``dedicated_sensor``) and,
        while the remote-sensor loop holds an offset, ``comfort_target_f`` (the target; ``last_commanded_setpoint_f``
        is the raised value the thermostat was told). ``indoor_primary_f`` (Issue #1826) is the primary source's
        reading (the thermostat, its finer companion sensor or the dedicated sensor; never the bedroom sensor), so a
        report can show what the primary source itself said.
        """
        ctx: dict[str, Any] = {}
        try:
            reading = self.host.indoor_reading()
            primary = getattr(reading, "primary_value", None)
            if isinstance(primary, (int, float)) and not isinstance(primary, bool):
                ctx["indoor_primary_f"] = round(float(primary), 2)  # Issue #1826: the thermostat's own reading
            entity = getattr(reading, "source_entity", None)
            if isinstance(entity, str) and entity:
                role = self.host.indoor_source_role(entity, reading)
                name = self.host.friendly_name(entity)
                if isinstance(role, str):
                    ctx["indoor_source_role"] = role
                if isinstance(name, str):
                    ctx["indoor_source_name"] = name
        except Exception:  # noqa: BLE001 - payload context must never block the incident
            pass
        getter = getattr(getattr(getattr(self.host, "engine", None), "steering", None), "remote_comfort_target_f", None)
        target = getter() if callable(getter) else None
        if isinstance(target, (int, float)) and not isinstance(target, bool):
            ctx["comfort_target_f"] = float(target)
        return ctx

    def detect_incidents(self) -> None:
        """Scan recent event_log and state for noteworthy production incidents.

        Emits incident_detected events for patterns that should trigger
        auto-scenario generation in the simulation feedback loop.
        """
        now = dt_util.now()
        recent_events = [
            e for e in self.host.event_log[-20:] if e.get("time", "") >= (now - timedelta(minutes=35)).isoformat()
        ]
        event_types = [e.get("type") for e in recent_events]

        if "occupancy_change" in event_types or any(
            t in event_types for t in ["occupancy_away", "occupancy_home", "occupancy_vacation"]
        ):
            occ_event = next(
                (
                    e
                    for e in recent_events
                    if e.get("type") in ["occupancy_change", "occupancy_away", "occupancy_home", "occupancy_vacation"]
                ),
                None,
            )
            if occ_event:
                self._emit_incident(
                    "occupancy_transition",
                    occ_event.get("time", now.isoformat()),
                    extra={
                        "occupancy_mode": self.host.engine._occupancy_mode if self.host.engine else None,
                        "manual_override_active": (
                            self.host.engine._manual_override_active if self.host.engine else None
                        ),
                    },
                )

        override_events = [e for e in recent_events if e.get("type") == "override_detected"]
        automation_event_types = {
            "classification_applied",
            "classification_suppressed_paused",
            "warm_day_setback_applied",
            "warm_day_state_confirmed",
            "ceiling_guard_fired",
            "nat_vent_ceiling_escalation",
            "nat_vent_ac_assist_armed",
        }
        for ov_event in override_events:
            ov_time_str = ov_event.get("time", "")
            if not ov_time_str:
                continue
            try:
                ov_time = datetime.fromisoformat(ov_time_str)
            except ValueError, TypeError:
                continue
            preceding = [
                e for e in recent_events if e.get("type") in automation_event_types and e.get("time", "") < ov_time_str
            ]
            if preceding:
                last_auto = preceding[-1]
                try:
                    last_auto_time = datetime.fromisoformat(last_auto.get("time", ""))
                    gap_seconds = (ov_time - last_auto_time).total_seconds()
                    if gap_seconds < 60:
                        self._emit_incident(
                            "rapid_override_after_automation",
                            ov_time_str,
                            extra={
                                "automation_event_type": last_auto.get("type"),
                                "gap_seconds": round(gap_seconds),
                            },
                        )
                except ValueError, TypeError:
                    pass

        current_data = self.host.last_cycle
        # Issue #918: read indoor temp fresh via readings.indoor_temp() rather than the
        # 30-minute-stale self.data["indoor_temp"] cache. self.data["indoor_temp"] is only
        # refreshed once per coordinator update_interval (30 min), via
        # readings.indoor_reading(), which resolves _in_sleep_window() AT WRITE
        # TIME. comfort_band_now() below resolves _in_sleep_window() FRESH on
        # every call (Issue #481) — pairing a stale sleep/wake-aware indoor reading against
        # an already-fresh comfort band produced false comfort_undertemp/comfort_violation
        # incidents right at the sleep_time/wake_time boundary. readings.indoor_temp() is the
        # same fresh, sleep-window-aware resolver every other comfort-facing call site in
        # this file already uses — do not revert this back to a self.data read.
        indoor = self.host.indoor_temp()
        # Issue #481: resolve the currently-active band (sleep/away/vacation-aware) once,
        # instead of reading the static daytime comfort_heat/comfort_cool config directly —
        # used for both the violation-detection comparison below and the incident payload
        # stamped by _emit_incident() so a reviewer sees the band that was actually active.
        comfort_heat, comfort_cool = self.host.comfort_band_now()
        # Issue #1048 change 9: isolated -- a bug in the stall tracker must never abort the
        # incident scan (or the update cycle) that is detecting a different problem.
        try:
            self.host.comfort_stall.check(indoor, comfort_heat, comfort_cool, now)
        except Exception:
            _LOGGER.warning("Comfort stall tracking failed", exc_info=True)
        if (
            indoor
            and comfort_cool
            and indoor > comfort_cool + COMFORT_DEVIATION_FLOOR_F
            and not self.host.tolerates_deviation(indoor, comfort_heat or 0.0, comfort_cool)
        ):
            recent_violations = [
                e
                for e in self.host.event_log[-50:]
                if e.get("type") == "incident_detected"
                and e.get("incident_class") == "comfort_violation"
                and e.get("time", "") >= (now - timedelta(minutes=30)).isoformat()
            ]
            if not recent_violations:
                self._emit_incident(
                    "comfort_violation",
                    now.isoformat(),
                    extra={
                        "indoor_f": indoor,
                        "outdoor_f": current_data.get("outdoor_temp"),
                        "hvac_mode": current_data.get("hvac_mode"),
                        "nat_vent_active": (self.host.engine._natural_vent_active if self.host.engine else None),
                        **self._thermostat_context(),
                        **self._hysteresis_context("cool"),
                        **self._indoor_context(),
                    },
                    comfort_heat=comfort_heat,
                    comfort_cool=comfort_cool,
                )
        elif (
            indoor
            and comfort_heat
            and indoor < comfort_heat - COMFORT_DEVIATION_FLOOR_F
            and not self.host.tolerates_deviation(indoor, comfort_heat, comfort_cool or 999.0)
        ):
            recent_violations = [
                e
                for e in self.host.event_log[-50:]
                if e.get("type") == "incident_detected"
                and e.get("incident_class") == "comfort_undertemp"
                and e.get("time", "") >= (now - timedelta(minutes=30)).isoformat()
            ]
            if not recent_violations:
                self._emit_incident(
                    "comfort_undertemp",
                    now.isoformat(),
                    extra={
                        "indoor_f": indoor,
                        "outdoor_f": current_data.get("outdoor_temp"),
                        "hvac_mode": current_data.get("hvac_mode"),
                        "nat_vent_active": (self.host.engine._natural_vent_active if self.host.engine else None),
                        **self._thermostat_context(),
                        **self._hysteresis_context("heat"),
                        **self._indoor_context(),
                    },
                    comfort_heat=comfort_heat,
                    comfort_cool=comfort_cool,
                )

    # ---- a contradiction to report ----

    def report_running_while_off(self, thermostat: _ThermostatNow, fan_status: str) -> None:
        """Record equipment that runs while the thermostat says Off, unless Climate Advisor's own fan explains it."""
        # Emit a structured warning event when the HVAC entity reports an active action
        # (heating/cooling/fan) while hvac_mode is "off".  This surfaces the contradiction
        # in the investigator event log so it is not invisible outside the AI narrative.
        # Suppress when Climate Advisor itself activated fan-only mode (natural ventilation).
        # Issue #1546: the zone action comes from whichever source runs, so it is judged against that source's mode
        # (the most active source), not the lead's: a source run by hand while the lead is off is no contradiction.
        _contradiction_mode = thermostat.hvac_mode
        if self.host.sources.router is not None:
            _contradiction_mode = str(getattr(self.host.engine.zone_guard_state(), "state", thermostat.hvac_mode) or "")
        if _contradiction_mode == "off" and is_hvac_action_active(thermostat.hvac_action):
            # Suppress when CA's own fan activity explains the reading (Issue #458 —
            # is_ca_fan_running() is the single source of truth for this, consolidating
            # what was a separate ad hoc flag check here). _natural_vent_active is kept
            # as an explicit extra condition — it covers the nat-vent-armed-but-idle
            # moment between cycles, a distinct state fan.status() reports as
            # "nat-vent (session active, fan idle)" (not one of the four active values,
            # since the physical fan genuinely isn't running then).
            #
            # Consolidating onto is_ca_fan_running() also fixes a second latent gap this
            # issue found: previously a manual fan override confirmed running via physical
            # state (fan_owner.override_active=True, fan_owner.active=False) was NOT suppressed
            # here, even though ai_skills_activity.py's independent check already treated
            # "running (manual override)" as expected — the two sites had silently
            # disagreed on this case.
            _ca_fan_running = self.host.engine._natural_vent_active or is_ca_fan_running(fan_status)
            _is_expected_fan = str(thermostat.hvac_action).lower() == "fan" and (
                _ca_fan_running or self.host.day_record.overrun_fan_linked  # #1512: Off mid-run, overrun
            )
            # Issue #591: migrated onto the shared AutomationEngine._recent_duplicate() helper,
            # keeping the original 30-minute window (event-only, no side-effecting action here —
            # Issue #591/#590 Finding C). Short-circuits before _recent_duplicate() when
            # _is_expected_fan is True so the expected-fan case never records a signature —
            # otherwise a real contradiction right after an expected-fan window ends could be
            # wrongly suppressed as "already recorded."
            _contradiction_sig = (_contradiction_mode, str(thermostat.hvac_action).lower())
            if not _is_expected_fan and not self.host.engine._recent_duplicate(
                "state_contradiction_warning", _contradiction_sig, window_seconds=1800
            ):
                self.host.emit_event(
                    "state_contradiction_warning",
                    {"hvac_mode": _contradiction_mode, "hvac_action": thermostat.hvac_action},
                )
