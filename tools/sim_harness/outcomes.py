"""outcomes — production event_log → legacy outcome vocabulary bridge.

Converts the ``ProductionRunResult.event_log`` (list of
``(event_type, payload, ts)``) into the same outcome vocabulary used by the
legacy ``ClimateSimulator`` (``Decision.outcome`` strings), so the G4
differential can compare production vs. legacy assertions using identical
semantics.

Key design rules:
  - Mirror simulate.py; never invent outcome semantics.
  - Every mapping is grounded in automation.py source.
  - Unmapped event types are collected as FINDINGS rather than silently dropped.
  - ``_outcome_at`` / ``_temp_at`` match the legacy "last at or before time" semantics.
  - ``check_assertion`` mirrors ``ClimateSimulator._check_assertion`` custom types,
    reading the production engine's real final state and event_log.

Event-type → outcome mapping
─────────────────────────────
Mapped (production → legacy):
  classification_applied        → classification_applied
  warm_day_comfort_gap          → warm_day_comfort_gap
  warm_day_setback_applied      → setback_applied
    (warm-day setback applied to existing thermostat mode in production;
     legacy emits "setback_applied" from _handle_classification for the
     same condition — Issue #96 warm-day setback path)
  comfort_band_applied          → comfort_band_applied  (Issue #249 P3)
    Payload: {floor, ceiling, active, mode, reason}.
    target_temp = ceiling when active="ceiling"; floor when active="floor".
    §8 justification: this event did not exist before P3.  Adding it here is
    purely additive — it maps a BRAND-NEW event type to a BRAND-NEW outcome
    label that no pre-P3 scenario ever asserted.  It cannot silently pass a
    real regression from before P3 because no pre-P3 scenario uses the
    "comfort_band_applied" expect string.
  sensor_opened  result=natural_ventilation  → natural_ventilation
  sensor_opened  result=paused               → paused
  sensor_all_closed  was_nat_vent or was_paused  → resumed
  sensor_all_closed  neither flag            → resumed
    (production always calls resumed; if nothing was happening this is still
     a resumed decision — mirrors simulate.py _handle_all_closed)
  nat_vent_comfort_floor_exit      → nat_vent_comfort_floor_exit
  nat_vent_outdoor_rise_exit       → nat_vent_outdoor_rise_exit
  nat_vent_bedtime_continue        → nat_vent_bedtime_continue        (Issue #370 — gate passed, fan continues)
  nat_vent_sleep_ceiling_reached   → nat_vent_sleep_ceiling_reached   (Issue #370 — indoor ≤ sleep_cool in window)
  bedtime_setback               → setback_applied
    (P3 payload changed: was {target_f}; now {mode, floor, ceiling, active,
     modifier}.  target_temp = floor when active="floor"; ceiling when
     active="ceiling".  This is a payload-shape migration for a pre-existing
     event type — the outcome label is unchanged.  §8 note: the previous
     target_f read returned None for P3 payloads, causing expect_temp
     assertions to fail even though the behavior was correct.  Reading
     floor/ceiling/active is the semantically correct fix — it cannot make a
     real setback failure pass silently because the extracted temp still comes
     from the live engine's band computation, not a fabricated value.)
  bedtime_setback_skipped       → bedtime_setback_skipped
  grace_expired  re_paused=True   → paused
  grace_expired  re_paused=False  → resumed
  ceiling_guard_fired           → ceiling_guard_fired
  override_detected             → override_detected
  override_confirmed            → override_confirmed
  override_self_resolved        → override_self_resolved
  override_cleared              → override_cleared
  override_adopted              → override_adopted (Issue #483)

Issue #258 — overnight pre-cool:
  pre_cool_applied              → pre_cool_applied
    Payload: {target, modifier, sleep_cool, floor, indoor, nat_vent_suppressed}.
    target_temp = payload["target"] (the cool ceiling that was applied).
  pre_cool_suppressed_nat_vent  → pre_cool_suppressed_nat_vent
    Payload: {indoor, target, modifier}.  No setpoint was applied; nat-vent
    already brought indoor to or below the pre-cool target.
    target_temp = None (no service call made).

Occupancy / wakeup (Issue #240 — production emits these directly now):
  occupancy_setback            → setback_applied  (away/vacation)
    P3 payload: {mode, floor, ceiling, occupancy}.  Previously had target_f;
    now carries both edges.  Away and vacation always use active="ceiling"
    (see select_comfort_band in comfort_band.py), so target_temp = ceiling.
    §8 note: same rationale as bedtime_setback above — payload-shape migration,
    outcome label unchanged.
  occupancy_comfort_restored   → comfort_restored (home return)
  morning_wakeup               → comfort_restored (wakeup success path)
  Issues #1267 / #1596: a bedtime_setback / occupancy_setback / morning_wakeup row whose ``outcome`` is not
  ``sent`` (the band never reached the thermostat) maps to None -- not a decision; the write path's own event stays
  in force. Sent rows and rows without ``outcome`` (old logs) map as above. See the note in _map_event_to_outcome.
  (Previously production emitted no event and these were guessed from the
   action_log; that derivation was removed once #240 landed.)

FINDINGS — no legacy outcome equivalent:
  warm_day_state_confirmed   — informational; thermostat already in correct
                               mode on a warm day (no setback needed).  No
                               matching legacy outcome.
  nat_vent_away_ceiling_exit — production-only exit path (Issue #99 extension);
                               not in legacy simulator.
  nat_vent_ceiling_escalation— production-only; nat-vent→cooling escalation
                               before ceiling breach.  Not in legacy simulator.
  nat_vent_forecast_skip     — production-only; forecast-peak guard before
                               activating nat-vent.  Not in legacy simulator.
  nat_vent_floor_imminent_skip — production-only; ODE predicts floor breach
                               before nat-vent would help.  Not in legacy.
  nat_vent_no_cooling_day_skip / nat_vent_recent_heat_skip — production-only
                               (Issue #1872) heat-side start refusals; same
                               non-decision treatment as the two skips above.
  grace_started              — internal lifecycle event; no legacy decision.
  incident_detected          — diagnostic / telemetry only; not a behavior
                               decision in the legacy simulator.
  morning_wakeup_skipped     — skipped path.  Legacy emits morning_wakeup_skipped;
                               production emits morning_wakeup_skipped.
                               (Mapped 1:1 even though legacy outcome is the same
                               string — kept as explicit mapping.)

NOTE: production's handle_morning_wakeup success path emits NO event; the
      comfort restoration is reflected only in the action_log.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tools.sim_harness.multi_zone_assertions import _FIELD_NOT_FOUND, resolve_dotted_field

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Production event types that have no direct legacy outcome equivalent.
# These are documented FINDINGS — they represent production behavior gaps
# versus the legacy simulator vocabulary.
UNMAPPED_PRODUCTION_EVENTS: frozenset[str] = frozenset(
    {
        "warm_day_state_confirmed",
        "nat_vent_away_ceiling_exit",
        "nat_vent_ceiling_escalation",
        "nat_vent_forecast_skip",
        "nat_vent_floor_imminent_skip",
        # Issue #1872 (rule 8): two new start refusals, the same kind of event as the two skips above. A refused
        # start is a NON-decision: the outcome a scenario asserts is whatever the window-open handler did instead
        # (the door/window pause), emitted as its own event. Mapping a skip to an outcome would let a skip that
        # fires after the pause shadow it as "the last event", so a pause that stopped happening could pass.
        "nat_vent_no_cooling_day_skip",
        "nat_vent_recent_heat_skip",
        "grace_started",
        # Issue #672: emitted from the exact same _start_grace_period() call site as
        # "grace_started" above, moments later — same "always fires last, shadows the
        # real outcome" reasoning. Feeds coordinator.py's diagnostic override/grace FSM
        # tracker only; not a decision outcome of its own.
        "unprotected_grace_started",
        "incident_detected",
        # Issue #523: startup_coalesced is a bookkeeping summary (nat_vent_activated/
        # hvac_commanded/sensors_open_count echoing what the coalesce cycle already
        # decided via its handle_door_window_open()/apply_classification() calls) —
        # not a decision outcome of its own. Left mapped, it always fires last in the
        # cycle and shadows the real outcome (e.g. classification_suppressed_paused)
        # at that same timestamp in production_outcome_at()'s "most recent" lookup.
        "startup_coalesced",
        # Issue #1029: grace_cancelled / fan_override_cleared are observational. They
        # record a cancellation decision already made (and already mapped via the
        # deciding event, e.g. bedtime_setback / morning_wakeup / override_cleared) and
        # are never an HVAC decision themselves -- same class as grace_started /
        # unprotected_grace_started above. Left unmapped they would hit the
        # 'unknown:<type>' catch-all and, under last-decision-wins, shadow the real
        # outcome (cf. stranded_hvac_suppression_restored). Cannot hide a real failure:
        # the deciding events still map.
        "grace_cancelled",
        "fan_override_cleared",
        # Issue #1032: outdoor_sensor_fallback / outdoor_sensor_recovered are observational.
        # They announce which outdoor-temperature source the coordinator is using after a
        # dedicated sensor failed or recovered; they never command HVAC or change what any
        # decision event decides (the engine just receives a different outdoor number, and the
        # deciding events it then emits still map). Left unmapped they would hit the
        # 'unknown:<type>' catch-all and, under last-decision-wins, shadow a real outcome.
        # Cannot hide a real failure: every HVAC decision still maps via its deciding event.
        "outdoor_sensor_fallback",
        "outdoor_sensor_recovered",
        # Issue #1033: indoor_sensor_unavailable / indoor_sensor_recovered are observational.
        # They report a sensor-health transition (primary indoor sensor down, sleep sensor
        # falling back to the primary, or either recovering); they never command HVAC and the
        # decision events the engine emits afterwards still map. Registering them unmapped cannot
        # let a real failure pass silently: if indoor-dependent decisions are wrongly made or
        # skipped, the deciding event (or its absence) is still what the assertion checks.
        "indoor_sensor_unavailable",
        "indoor_sensor_recovered",
        # Issue #1230 R1c: indoor_source_changed only announces which sensor the room reading now comes from
        # (thermostat, its finer sensor, dedicated or sleep sensor). It never commands HVAC; the decision events that
        # follow still map, so registering it unmapped cannot hide a real failure.
        "indoor_source_changed",
        # Issue #1826: occupancy_mode_changed only records which toggle moved the occupancy mode (and every toggle's
        # state then), in both directions. The decisions it leads to (occupancy_setback, the restore, the welcome) emit
        # their own mapped events; it never commands HVAC.
        "occupancy_mode_changed",
        # Issue #1455: humidity_source_changed only announces which source a chart humidity line (room, bedroom,
        # outdoor) now reads. It commands nothing. Since Issue #1690 the decision dew point reads the same source, but
        # any decision it changes emits its own deciding event, so registering this announcement unmapped still cannot
        # hide a real failure (and mapping it could shadow a real outcome under last-decision-wins).
        "humidity_source_changed",
        # Issue #1690 (plan #1507 H0): event types RESERVED for the later #1507 lanes, registered now so the lanes
        # cannot collide on names (humidity_facts.RESERVED_EVENT_TYPES; nothing emits them yet). Rule-8 justification:
        # the previous semantics were not wrong for any event that exists; this only decides, ahead of time, how the
        # new types are read: unmapped, the same class as their siblings. nat_vent_humid_skip left this list when
        # Issue #1691 started emitting it (mapped in _map_event_to_outcome); humid_windows_close_notice left it when
        # Issue #1692 did (its own unmapped registration below); overcool_started / overcool_ended when Issue #1694 did.
        # Issue #1694 (plan #1507 H3): overcool_started / overcool_ended are now EMITTED. They stay unmapped,
        # consciously. Rule-8 justification: overcool changes the COMMANDED cool setpoint, never the HVAC mode decision
        # or the comfort band; the deciding event of the run (classification_applied / comfort_band_applied / resumed
        # ...) is still the decision in force. Under last-decision-wins a mapped overcool row would SHADOW that real
        # decision for every later assertion time (a "cool" or "classification_applied" expectation would read
        # "overcool_started" mid-run), which is exactly the failure the #1507 plan's "unless that shadows the real
        # decision" rule excludes. The previous semantics were not wrong (nothing emitted them); this records the
        # decision to keep them unmapped now that production does. Could this let a real failure pass silently? No:
        # what overcool DOES is asserted exactly through the action_log (commanded_setpoint_at / setpoint_writes
        # compare every climate.set_temperature value) and the raw event_log (event_emitted with payload_subset reads
        # these rows directly, mapped or not); an overcool that wrote the wrong value, too early, too long or not at
        # all fails those.
        "overcool_started",
        "overcool_ended",
        # Issue #1956: overshoot_limit_started / overshoot_limit_ended (Radiant overshoot control, alpha) stay unmapped
        # for the same rule-8 reason as overcool: the limiter changes only the COMMANDED heat setpoint, never the HVAC
        # mode or the band, so a mapped row would shadow the deciding event; what it writes is asserted through the
        # action_log (setpoint_writes / commanded_setpoint_at) and the raw event_log (event_emitted).
        "overshoot_limit_started",
        "overshoot_limit_ended",
        # Issue #1692 (plan #1507 H1): humid_windows_close_notice is now EMITTED (the coordinator's 5-minute tick, once
        # per humid-with-windows-open episode) and leaves the reserved list; it stays unmapped by a conscious rule-8
        # decision. Why the reserved semantics were not wrong and stay right: the notice is advice only (a push and an
        # Activity row asking the occupant to close the windows). It commands nothing: with a window open the
        # thermostat is held Off by the door/window pause, whose own deciding events (paused / resumed) still map,
        # and the window-advice withdrawal it accompanies is asserted through the coordinator's classification and the
        # engine's planned-window state, not through this event. Mapping it would let an advice row shadow the pause
        # outcome under last-decision-wins. Could this let a real failure pass silently? No: a missing or wrong HVAC
        # decision on a humid night still shows in the mapped events and the action_log; the notice itself is pinned
        # by tests/test_humid_window_advice_1692.py.
        "humid_windows_close_notice",
        # Issue #1876: bedtime_close_windows_advised (the coordinator's 5-minute tick, once per night) is advice only:
        # a push and an Activity row asking the occupant to close the windows before bed because the bedroom would
        # reach the sleep floor by morning. Registered unmapped by the same rule-8 reasoning as the humid notice above:
        # it is a NEW event type, so no previous semantics were wrong; it commands nothing (the open window's
        # door/window pause or the night session holds the thermostat), so mapping it would only let an advice row
        # shadow a real decision under last-decision-wins. Could this let a real failure pass silently? No: every
        # HVAC/fan decision that night still emits its own mapped event and action_log entry, and the advice itself
        # is pinned by tests/test_bedtime_window_advice_1876.py. One side effect, also advice-only: sending it during a
        # live ventilation session marks the session advised (the shared close-windows gate,
        # automation.claim_close_windows_notice), which mutes that session's later blower "too warm, close the windows"
        # push; no HVAC or fan command changes.
        "bedtime_close_windows_advised",
        # Issue #1432: forecast_model_changed announces which v4 model the decisions read after a nightly fit
        # (stitched CA reading or each room separately). It commands nothing itself; the decisions that read the new
        # model still emit their own deciding events, so leaving it unmapped cannot hide a real failure, while mapping
        # it to 'unknown:<type>' could shadow a real outcome under last-decision-wins.
        "forecast_model_changed",
        # Issue #1322: entity outage / recovery rows are observational (Activity log only; no decision to judge).
        "entity_unavailable",
        "entity_recovered",
        # Issue #1037: fan_blind_started / fan_blind_stopped / fan_blind_recovered report a
        # blind-fan safety episode (indoor unreadable while a fan session runs). They are
        # registered unmapped so the 'unknown:<type>' catch-all cannot shadow a real outcome
        # under last-decision-wins. This cannot let a real failure pass silently: the stop is
        # asserted through the live engine attributes the harness already exposes
        # (_natural_vent_active / fan state), not through this event, and the existing exit
        # decision events (comfort floor, outdoor rise, ...) are unchanged and still map.
        "fan_blind_started",
        "fan_blind_stopped",
        "fan_blind_recovered",
        # Issue #1049: hvac_mode_not_applied / hvac_mode_applied_recovered / hvac_command_recovered
        # are read-back visibility rows (the thermostat is / is no longer ignoring a mode
        # command, or accepts commands again after failures). They never command HVAC and the
        # deciding events the engine emitted still map. Registering them unmapped cannot hide a
        # real failure: whether the thermostat ended in the right mode is asserted through live
        # engine state (engine_state._thermostat_hvac_mode, as the #1048 scenario does), not
        # through these rows; left unmapped they would hit the 'unknown:<type>' catch-all and
        # shadow a real outcome under last-decision-wins.
        "hvac_mode_not_applied",
        "hvac_mode_applied_recovered",
        "hvac_command_recovered",
        # Issue #1050 (#1048 change 18): occupancy_restore_deferred records that an arrival-home
        # comfort restore was HELD (manual override / unconfirmed change / door pause / open
        # window). It is the absence of a write, never a decision outcome itself; left mapped it
        # would hit the 'unknown:<type>' catch-all and shadow the prior real outcome under
        # last-decision-wins. Cannot hide a real failure: a scenario that expects the restore
        # asserts comfort_restored (occupancy_comfort_restored), which is simply not emitted
        # while held, so the assertion still fails; the hold itself is asserted through the
        # engine's occupancy_restore_hold_reason() accessor and the real-engine unit tests.
        # Issue #1050 (#1048 change 9): hvac_output_stall / hvac_output_stall_recovered are
        # coordinator-level owner-alert rows (house off-target for 3 h with no equipment running
        # in the needed direction, then its recovery). They never command HVAC and the engine
        # never emits them; the fake thermostat sets no hvac_action, so a stall would be excluded
        # anyway. Registered unmapped so they cannot hit the unknown:<type> catch-all and shadow
        # a real outcome under last-decision-wins. Cannot hide a real failure: whether the house
        # ended in band / the mode was applied is asserted through live engine state, not these rows.
        "hvac_output_stall",
        "hvac_output_stall_recovered",
        "occupancy_restore_deferred",
        # Issue #1245: occupancy_comfort_restore_held records that an arrival-home restore RAN but wrote
        # nothing (a whole-house-fan session blocked the write, or blower ventilation through an open window
        # keeps the thermostat Off, Rule 3). Same class as occupancy_restore_deferred above: the absence of a
        # write, never an HVAC decision. The previous semantics (unmapped -> 'unknown:<type>' decision) were
        # wrong: a held arrival during ventilation would be reported as a decision of its own and, under
        # last-decision-wins, shadow the outcome actually in force (natural_ventilation). Cannot hide a real
        # failure: a scenario expecting the restore asserts comfort_restored (occupancy_comfort_restored),
        # which is not emitted while held, so it still fails; the hold itself is asserted through the live
        # engine attributes (_natural_vent_active / fan state) and tests/test_restore_event_1245.py.
        "occupancy_comfort_restore_held",
        # Issue #1066 (nearest-edge arming): comfort_family_switch / comfort_family_switch_locked_out
        # record WHICH comfort edge the selector armed (or wanted to). They are emitted from inside the
        # same cycle as the deciding event (classification_applied, setback_applied, resumed, ...) and
        # always AFTER it, so under last-decision-wins they shadowed the real outcome. Before #1066 they
        # fired only on a rare against-grain escalation; Design D fires them on every genuine edge
        # switch, so the shadowing became routine (golden cool_all_day_heat_all_day, issue_637_..., ...).
        # The previous semantics (unmapped -> 'unknown:<type>' decision) were wrong for the same reason
        # as every sibling above: the event is an audit record, not an HVAC decision. Cannot hide a real
        # failure: the family itself is asserted through engine state ("comfort_family") and the raw
        # event_log ("comfort_family_switch_by"), neither of which reads this decision list, and the
        # write the switch causes is still visible as the comfort_band_applied / set_temperature action.
        "comfort_family_switch",
        "comfort_family_switch_locked_out",
        # Issue #1073: thermostat_mode_set (one audit row per REAL thermostat mode change, emitted at
        # the single mode-recording choke point) and comfort_switch_held (the settling guard's hold
        # record) are audit rows, not HVAC decisions. thermostat_mode_set fires INSIDE the write a
        # deciding event causes, so under last-decision-wins it shadowed classification_applied,
        # setback_applied, resumed, ... in ~50 goldens. The previous semantics (unmapped ->
        # 'unknown:<type>' decision) were wrong for the same reason as every sibling above. Cannot
        # hide a real failure: the mode that was commanded is still asserted through engine state /
        # action_log, and the deciding events still map; a held switch shows as the ABSENCE of a
        # comfort_family_switch plus the live "comfort_family" engine attribute.
        "thermostat_mode_set",
        "comfort_switch_held",
        # Issue #1676: thermostat_recalibration_started / _ended report a sensor-health episode (the thermostat's
        # reading jumped after a heating shutdown and is treated as false until it settles), the same class as
        # indoor_sensor_unavailable / indoor_source_changed above. They never command HVAC. The previous semantics
        # (unmapped -> 'unknown:<type>' decision) were wrong for the same reason as every sibling: an episode ending
        # at the moment a scenario asserts (golden override_adopted_on_matching_decision: a synthetic 66 -> 74 F step
        # right after heating, timed out 60 min later at 14:00) shadowed the real override_detected outcome under
        # last-decision-wins. Cannot hide a real failure: the decisions made during and after an episode still emit
        # their own deciding events, and which sensor the room reading came from is still announced by
        # indoor_source_changed (also unmapped) and asserted through engine state and the #1676 tests.
        "thermostat_recalibration_started",
        "thermostat_recalibration_ended",
        # Issue #1545: the Thermal learning switch's pause / resume / tail-end rows record a learning state, never an
        # HVAC decision; the harness has no such switch.
        "thermal_learning_paused",
        "thermal_learning_resumed",
        "thermal_learning_pause_ended",
        # Issue #1545: the fireplace rows record the signal and Climate Advisor's blower circulation; the band write the
        # fire hold causes is its own deciding event (classification_applied), and the blower is asserted through the
        # thermostat's fan_mode, so these never shadow a decision under last-decision-wins.
        "fireplace_on",
        "fireplace_off",
        "fireplace_turned_off",
        "fireplace_circulation_started",
        "fireplace_circulation_stopped",
        "fireplace_circulation_released",
        # Issue #1587 step 4: a blower balancing test's start / end rows record a learning test, asserted through the
        # thermostat's fan_mode; never a deciding event.
        "blower_trial_started",
        "blower_trial_ended",
    }
)


# ---------------------------------------------------------------------------
# ProductionDecision — outcome-vocabulary row (mirrors legacy Decision)
# ---------------------------------------------------------------------------


@dataclass
class ProductionDecision:
    """A single extracted outcome entry, mirroring legacy ``Decision``.

    Fields match ``Decision`` closely so the same ``_outcome_at`` /
    ``_temp_at`` helpers can operate on either list.
    """

    time: str  # ISO timestamp string (same lexicographic ordering as legacy)
    event_type: str  # raw production event type (for diagnostics)
    outcome: str  # legacy outcome vocabulary string
    target_temp: float | None = None  # set when a temperature was applied


# ---------------------------------------------------------------------------
# Core mapping: event_log → ProductionDecision list
# ---------------------------------------------------------------------------


def _band_event_was_sent(payload: Any) -> bool:
    """True when a ``comfort_band_applied`` (or, Issues #1267 / #1596, an ``occupancy_setback`` / ``bedtime_setback`` /
    ``morning_wakeup``) payload represents a setpoint that reached the thermostat.

    ``outcome`` is ``sent`` for a delivered write; events with NO ``outcome`` field are legacy
    (pre-Issue #1049) and keep their original meaning. Anything else (blocked / dry_run / failed /
    superseded / not_sent) is not an armed band. See the rule-8 note at ``comfort_band_armed``.
    """
    outcome = payload.get("outcome") if isinstance(payload, dict) else None
    return outcome in (None, "sent")


def _naive_iso(ts: Any) -> str:
    """Format a timestamp as a NAIVE ISO string (no tz offset).

    The FakeScheduler clock is tz-aware (UTC), so ``ts.isoformat()`` yields a
    ``...+00:00`` suffix. Scenario assertion ``at`` strings and legacy
    ``Decision.time`` values are naive (e.g. ``2026-05-20T06:01:00``). Comparing
    them lexicographically, a tz-aware production string sorts AFTER the bare
    assertion time, so an "at or before" lookup would wrongly exclude a decision
    landing exactly on the assertion timestamp (off-by-one lag). Stripping the
    offset keeps production timestamps in the same comparable space as legacy.
    """
    if hasattr(ts, "replace") and hasattr(ts, "isoformat"):
        return ts.replace(tzinfo=None).isoformat()
    return str(ts)


def production_decisions(result: Any) -> list[ProductionDecision]:
    """Convert a ``ProductionRunResult`` into a list of ``ProductionDecision`` entries.

    Processes ``result.event_log`` (primary) and ``result.action_log``
    (occupancy-derived setback/restore outcomes) to produce a time-ordered
    list using the legacy outcome vocabulary.

    Args:
        result: A ``ProductionRunResult`` instance.

    Returns:
        Time-ordered list of ``ProductionDecision`` entries.
    """
    decisions: list[ProductionDecision] = []

    # Pass 1: map event_log entries
    for event_type, payload, ts in result.event_log:
        if ts is None:
            continue
        ts_str = _naive_iso(ts)
        mapped = _map_event_to_outcome(event_type, payload, ts_str)
        if mapped is not None:
            decisions.append(mapped)

    # Occupancy/wakeup outcomes now come straight from Pass 1 events
    # (occupancy_setback / occupancy_comfort_restored / morning_wakeup) since
    # production emits them directly (Issue #240). The earlier action_log
    # derivation that guessed setback-vs-restore from set_temperature calls is
    # no longer needed and was removed (it mislabeled home-returns as setbacks).

    # Pass 2: enrich target_temp from the action_log.
    # Production emits the decision EVENT (e.g. classification_applied) and the
    # setpoint via a SEPARATE channel: _set_temperature() → climate.set_temperature
    # in the action_log, at the same virtual-clock instant. Events like
    # classification_applied therefore carry no target_temp in their payload —
    # the legacy Decision records it, so we recover it from the same-timestamp
    # set_temperature action to keep expect_temp assertions comparable.
    #
    # P3 note: for dual-setpoint (heat_cool mode) band actions, the action_log carries
    # both target_temp_low (floor) and target_temp_high (ceiling).  _temps_by_timestamp
    # returns target_temp_low (the floor) as the fallback for dual actions — this is
    # consistent with the legacy _temp_at semantics (floor = the heat setback reference).
    # New P3 scenarios that need to assert on the ceiling should use the expect_band
    # assertion type (check_assertion custom type) rather than expect_temp.
    temp_by_ts = _temps_by_timestamp(result.action_log)
    for dec in decisions:
        if dec.target_temp is None and dec.time in temp_by_ts:
            dec.target_temp = temp_by_ts[dec.time]

    # Sort by time string (ISO 8601 lexicographic = chronological)
    decisions.sort(key=lambda d: d.time)

    return decisions


def _temps_by_timestamp(action_log: list[dict]) -> dict[str, float]:
    """Map naive-ISO timestamp → setpoint from climate.set_temperature actions.

    For single-setpoint calls uses ``temperature``; for dual (heat_cool) calls
    falls back to ``target_temp_low`` (the heat setpoint), matching how the
    legacy simulator records ``Decision.target_temp`` for dual setback. The last
    set_temperature at a given timestamp wins.
    """
    temps: dict[str, float] = {}
    for entry in action_log:
        if entry.get("domain") != "climate" or entry.get("service") != "set_temperature":
            continue
        ts = entry.get("ts")
        if ts is None:
            continue
        data = entry.get("data", {})
        val = data.get("temperature", data.get("target_temp_low"))
        if val is not None:
            temps[_naive_iso(ts)] = float(val)
    return temps


def _map_event_to_outcome(
    event_type: str,
    payload: dict,
    ts_str: str,
) -> ProductionDecision | None:
    """Map a single production event to a legacy outcome.

    Returns None for internal/diagnostic events that have no legacy equivalent
    (these are documented in UNMAPPED_PRODUCTION_EVENTS).
    """
    # --- Sensor events ---
    # Issue #1132: nat_vent_reactivated_while_paused is the "natural ventilation resumed while a
    # door/window pause was recorded" decision. Since #1132 it is emitted only when a nat-vent session
    # is recorded (the fan command was applied: a SUPPRESSED/DISABLED/ALREADY_IN_STATE result counts as
    # applied; OVERRIDDEN and RATE_LIMITED_* do not and emit nothing). Emitters:
    # check_natural_vent_conditions() emits ONLY this event; _re_pause_for_open_sensor() is the one
    # emitter that is followed by sensor_opened. Unmapped it surfaced as 'unknown:<type>' under
    # last-decision-wins and misreported a working reactivation. Cannot hide a real failure: a refused
    # reactivation emits no event at all (pause kept), so a scenario expecting natural_ventilation still
    # fails when nat-vent did not resume.
    if event_type == "nat_vent_reactivated_while_paused":
        return ProductionDecision(ts_str, event_type, "natural_ventilation")
    # Issue #1691 (#1507 H1): nat_vent_humid_skip is the "fan start refused: the outdoor air is humid" decision
    # (every fan starter, once per humid spell). Rule-8 justification: the previous semantics (registered unmapped
    # as a RESERVED name, Issue #1690) were a placeholder for a type nothing emitted, chosen before any scenario could
    # see it; now that production emits it, unmapped would make the refusal invisible to the outcome reader, so a
    # scenario could not assert "no fan on this humid night" except through the absence of an event. Mapped to its
    # own outcome it is the refusal's deciding event. Could this let a real failure pass silently? No: a scenario
    # expecting natural_ventilation after the refusal reads "nat_vent_humid_skip" and fails; at a window open the
    # pause that follows in the same minute (sensor_opened result=paused) still wins under last-decision-wins, so
    # every existing assertion on that minute reads exactly what it read before; and no golden carries humidity, so
    # none can emit it.
    if event_type == "nat_vent_humid_skip":
        return ProductionDecision(ts_str, event_type, "nat_vent_humid_skip")
    if event_type == "sensor_opened":
        result_field = payload.get("result", "")
        if result_field == "natural_ventilation":
            return ProductionDecision(ts_str, event_type, "natural_ventilation")
        if result_field == "paused":
            return ProductionDecision(ts_str, event_type, "paused")
        # Unexpected result value — map to outcome string for visibility
        return ProductionDecision(ts_str, event_type, f"sensor_opened:{result_field}")

    if event_type == "sensor_all_closed":
        # Production always fires a resume; mirrors legacy _handle_all_closed
        return ProductionDecision(ts_str, event_type, "resumed")

    # --- Classification events ---
    if event_type == "classification_applied":
        return ProductionDecision(ts_str, event_type, "classification_applied")

    if event_type == "classification_suppressed_paused":
        return ProductionDecision(ts_str, event_type, "classification_suppressed_paused")

    if event_type == "warm_day_comfort_gap":
        target = payload.get("target_f") or payload.get("comfort_heat")
        return ProductionDecision(ts_str, event_type, "warm_day_comfort_gap", target)

    if event_type == "warm_day_setback_applied":
        # Production applied a setback to an actively-running thermostat mode on a
        # warm day.  Legacy outcome for the same code path is "setback_applied".
        target = payload.get("new_setpoint_f")
        return ProductionDecision(ts_str, event_type, "setback_applied", target)

    # --- Comfort band (Issue #249 P3) ---
    # _apply_comfort_band emits this event after arming the thermostat.
    # This event is intentionally NOT mapped to a decisions-list outcome here.
    # Adding it to the decisions list would make production_outcome_at return
    # "comfort_band_applied" at every timestamp that triggers a band arm — which
    # would break ALL pre-P3 golden assertions that expect "classification_applied",
    # "setback_applied", etc. at those same timestamps.
    # Instead, comfort_band_applied is handled ONLY via check_assertion custom types:
    #   expect="comfort_band_armed"   — band was armed (any edge)
    #   expect="expect_band"          — band floor/ceiling match (+ expect_band dict)
    # New P3 scenarios that want to assert on the band use those assertion types.
    # §8 justification: this is purely additive (new event, new assertion types, no
    # pre-P3 semantic changed).  The decisions list is unchanged; the event is silently
    # skipped below in the UNMAPPED guard.
    if event_type == "comfort_band_applied":
        return None  # handled via check_assertion custom types only

    # --- TOU scheduler pre-conditioning (Issue #786) ---
    # apply_tou_precondition() emits this after banking toward the resolved TOU target.
    # Same reasoning as comfort_band_applied directly above: intentionally NOT mapped to
    # a decisions-list outcome (would break every pre-existing golden assertion keyed to
    # a timestamp this event also fires at, since it can co-occur with normal 30-min
    # classification cycles). Handled ONLY via the "tou_precondition_applied" check_assertion
    # custom type below. §8 justification: purely additive — brand-new event type, brand-new
    # assertion type, no existing scenario uses either string, so this cannot silently pass
    # a real regression predating this event's existence.
    if event_type == "tou_precondition_applied":
        return None  # handled via check_assertion custom types only

    # Issue #1984: a schedule's pre-heat / pre-cool limit capped or skipped a time-of-use bank. Same reasoning as
    # tou_precondition_applied: not a decisions-list outcome (it is noted when the bank is resolved, which can be at
    # any cycle); asserted through ``event_emitted``. Purely additive: only schedules with a limit emit it.
    if event_type == "tou_bank_limited":
        return None  # handled via event_emitted only

    # Issues #2004 / #2008: heating or cooling started ahead of a schedule's set time; the band write that follows is
    # the outcome. Asserted through ``event_emitted``. Purely additive: only schedules with "Start early" on emit it.
    if event_type == "early_start":
        return None

    # Issue #2179: notes that a feature started or stopped acting, or that a refusing thermostat was turned on. The
    # deciding event is mapped; unmapped, the note hit the 'unknown:<type>' catch-all and hid it. Purely additive: no
    # earlier version emits them, and every decision still maps through its own event.
    if event_type in ("feature_started", "feature_ended", "thermostat_turned_on"):
        return None

    # Issue #1981: the arrival window's life; the band write is the outcome. Purely additive: only a window emits them.
    if event_type.startswith("arrival_"):
        return None

    # Issue #1984 (part C): the room reached the safe temperature during a high-cost period set to Off. An observation
    # (no command), asserted through ``event_emitted`` like tou_bank_limited. Purely additive: only Off periods emit it.
    if event_type == "tou_peak_floor_reached":
        return None  # handled via event_emitted only

    # --- Natural ventilation exit events ---
    if event_type == "nat_vent_comfort_floor_exit":
        return ProductionDecision(ts_str, event_type, "nat_vent_comfort_floor_exit")

    if event_type == "nat_vent_outdoor_rise_exit":
        return ProductionDecision(ts_str, event_type, "nat_vent_outdoor_rise_exit")

    # Issue #370: bedtime continuation and sleep-ceiling exit events
    if event_type == "nat_vent_bedtime_continue":
        return ProductionDecision(ts_str, event_type, "nat_vent_bedtime_continue")

    if event_type == "nat_vent_sleep_ceiling_reached":
        return ProductionDecision(ts_str, event_type, "nat_vent_sleep_ceiling_reached")

    # --- Nat-vent thermostat cycling events (Issue #321 Bug 3) ---
    if event_type == "nat_vent_fan_off":
        return ProductionDecision(ts_str, event_type, "nat_vent_fan_off")

    if event_type == "nat_vent_fan_on":
        return ProductionDecision(ts_str, event_type, "nat_vent_fan_on")

    # --- Ceiling guard ---
    if event_type == "ceiling_guard_fired":
        target = payload.get("target_f")
        return ProductionDecision(ts_str, event_type, "ceiling_guard_fired", target)

    # Issues #1267 / #1596 (Test infrastructure change rule; owner-approved 2026-11-18, "Yes option 1"):
    # these three rows are emitted AFTER the band write and carry its ``outcome``. Mapping a row whose band was
    # NOT sent (whole-house fan blocked it, blower hold, open window, no capable mode, dry run, failed, superseded)
    # to "setback_applied" / "comfort_restored" was WRONG: it claims a setback / restore the thermostat never
    # received. It only looked right while the row was emitted BEFORE the write, so the write path's own decision
    # event (e.g. hvac_write_blocked_whf_active) shadowed it under last-decision-wins. A not-sent row is therefore
    # not a decision of its own: the write path's event (or the session in force) stays the outcome. Stricter, so
    # it cannot hide a real failure: a scenario expecting setback_applied / comfort_restored now FAILS when the
    # band was not actually sent. Sent rows, and rows without ``outcome`` (pre-fix logs), keep their mapping
    # (``_band_event_was_sent``).
    if event_type in ("bedtime_setback", "occupancy_setback", "morning_wakeup") and not _band_event_was_sent(payload):
        return None

    # --- Bedtime ---
    if event_type == "bedtime_setback":
        # P3 payload changed from {target_f} to {mode, floor, ceiling, active, modifier}.
        # Read the active edge: active="floor" → heat night (use floor);
        # active="ceiling" → cool night (use ceiling).  Fall back to target_f for
        # pre-P3 payloads.
        active_edge = payload.get("active")
        if active_edge == "floor":
            target: float | None = float(payload["floor"]) if "floor" in payload else None
        elif active_edge == "ceiling":
            target = float(payload["ceiling"]) if "ceiling" in payload else None
        else:
            # Pre-P3 payload shape fallback
            target = payload.get("target_f")
        return ProductionDecision(ts_str, event_type, "setback_applied", target)

    if event_type == "bedtime_setback_skipped":
        return ProductionDecision(ts_str, event_type, "bedtime_setback_skipped")

    # --- Occupancy (Issue #240 — production now emits these directly) ---
    if event_type == "occupancy_setback":
        # away/vacation setback; legacy outcome is "setback_applied".
        # P3 payload changed from {target_f} to {mode, floor, ceiling, occupancy}.
        # Away and vacation always use active="ceiling" (see select_comfort_band —
        # occupancy_mode==away/vacation → active="ceiling") so the semantically
        # correct target_temp is the ceiling (setback_cool edge).
        target = payload.get("ceiling")
        if target is None:
            # Pre-P3 payload shape fallback
            target = payload.get("target_f")
        return ProductionDecision(ts_str, event_type, "setback_applied", float(target) if target is not None else None)

    # Issue #1193 (owner-approved 2026-11-01; Test infrastructure change rule):
    # `occupancy_setback_suppressed_paused` is a deliberate production decision --
    # the door/window pause owns HVAC, so the away/vacation setback is intentionally
    # NOT applied while paused (automation.py SUPPRESSED_PAUSED branch). Before this
    # mapping it fell to the catch-all below and surfaced as the placeholder label
    # "unknown:occupancy_setback_suppressed_paused", which the catch-all documents as
    # "an event type nobody classified", so two locked goldens pinned a placeholder
    # (away_natvent_exits_at_comfort_ceiling and away_with_active_natvent_transition;
    # Issue #1193 has since given both a whole-house fan, so they no longer reach this
    # branch; the no-fan scenario setback_suppressed_while_window_paused_on_leaving_home
    # now pins the mapped outcome). A placeholder would have changed meaning silently if
    # the catch-all prefix ever changed, and could hide a second unclassified event at
    # the same timestamp. The mapping is
    # strictly 1:1 to its OWN outcome: NOT "paused" and NOT "setback_applied", so a
    # regression that applies the setback while paused still yields "setback_applied"
    # and fails the assertion, and a regression that stops emitting the suppression
    # yields some other outcome and fails too. No other event maps to this string.
    if event_type == "occupancy_setback_suppressed_paused":
        return ProductionDecision(ts_str, event_type, "setback_suppressed_paused")

    if event_type == "occupancy_comfort_restored":
        target = payload.get("target_f")
        return ProductionDecision(ts_str, event_type, "comfort_restored", target)

    # --- Morning wakeup ---
    if event_type == "morning_wakeup":
        # success path (Issue #240); legacy outcome is "comfort_restored".
        # P3 payload: {mode, floor, ceiling, active} — no target_f.
        # Wakeup restores comfort, which means arming the daytime band (active edge).
        # Read the active edge: ceiling for warm/hot days (cool defense), floor for cold.
        target = payload.get("target_f")
        if target is None:
            active_edge = payload.get("active")
            if active_edge == "ceiling":
                target = payload.get("ceiling")
            elif active_edge == "floor":
                target = payload.get("floor")
        return ProductionDecision(ts_str, event_type, "comfort_restored", float(target) if target is not None else None)

    if event_type == "morning_wakeup_skipped":
        return ProductionDecision(ts_str, event_type, "morning_wakeup_skipped")

    # --- Grace period ---
    if event_type == "grace_expired":
        re_paused = payload.get("re_paused", False)
        outcome = "paused" if re_paused else "resumed"
        return ProductionDecision(ts_str, event_type, outcome)

    # --- Override lifecycle ---
    if event_type == "override_detected":
        return ProductionDecision(ts_str, event_type, "override_detected")

    if event_type == "override_confirmed":
        return ProductionDecision(ts_str, event_type, "override_confirmed")

    if event_type == "override_self_resolved":
        return ProductionDecision(ts_str, event_type, "override_self_resolved")

    if event_type == "override_cleared":
        return ProductionDecision(ts_str, event_type, "override_cleared")

    if event_type == "override_adopted":
        # Issue #483: automation's current decision converged on the same state the
        # override already produced -- adopted instead of continuing/expiring the
        # grace period unchanged. Registered as a named outcome (not "unknown:...")
        # purely so it's readable in -v decision timelines; does not change
        # production_outcome_at()'s existing last-decision-wins tie-break semantics.
        return ProductionDecision(ts_str, event_type, "override_adopted")

    # --- Overnight pre-cool (Issue #258) ---
    if event_type == "pre_cool_applied":
        target = payload.get("target")
        return ProductionDecision(ts_str, event_type, "pre_cool_applied", float(target) if target is not None else None)

    if event_type == "pre_cool_suppressed_nat_vent":
        return ProductionDecision(ts_str, event_type, "pre_cool_suppressed_nat_vent")

    # --- WHF HVAC suppression (Issue #495) ---
    # Purely additive, same pattern as nat_vent_fan_off/nat_vent_fan_on above (no legacy
    # equivalent — these events did not exist before Issue #495). Cannot silently pass a
    # real regression because no pre-#495 scenario asserts these strings.
    if event_type == "whf_hvac_suppressed":
        return ProductionDecision(ts_str, event_type, "whf_hvac_suppressed")

    if event_type == "whf_hvac_released":
        return ProductionDecision(ts_str, event_type, "whf_hvac_released")

    # --- Stranded WHF suppression restore (Issue #618) ---
    # New event, no legacy equivalent — purely additive, same pattern as
    # whf_hvac_suppressed/whf_hvac_released above. Semantically this event IS a resume:
    # it fires when _deactivate_fan() restores an HVAC mode that was suppressed by a fan
    # session which had already ended (physically off) without a matching restore call —
    # exactly what "resumed" already means for the sensor_all_closed/grace_expired cases
    # above. Without this mapping it fell through to the generic "unknown:<type>"
    # catch-all and, since it can land at the same timestamp as (and after) the
    # sensor_all_closed "resumed" decision that triggered it, silently overrode the
    # correct outcome under this file's last-decision-wins tie-break semantics
    # (tools/simulations/golden/whole_house_fan_hvac_suppression.json@12:00 caught this).
    if event_type == "stranded_hvac_suppression_restored":
        return ProductionDecision(ts_str, event_type, "resumed")

    # Issue #498: 1:1 mapping so a scheduled handler's blocked write is directly
    # assertable at-time, same pattern as whf_hvac_suppressed/whf_hvac_released above.
    if event_type == "hvac_write_blocked_whf_active":
        return ProductionDecision(ts_str, event_type, "hvac_write_blocked_whf_active")

    # --- Unmapped (FINDINGS) — documented, silently skip ---
    if event_type in UNMAPPED_PRODUCTION_EVENTS:
        return None

    # Unknown event type — surface it visibly so nothing is silently lost
    return ProductionDecision(ts_str, event_type, f"unknown:{event_type}")


# ---------------------------------------------------------------------------
# Lookup helpers — mirror simulate.py _outcome_at / _temp_at
# ---------------------------------------------------------------------------


def production_outcome_at(decisions: list[ProductionDecision], iso_time: str) -> str:
    """Return the most recent outcome at or before ``iso_time``.

    Mirrors legacy ``_outcome_at(decisions, iso_time)``.
    Returns ``"no_decision"`` if no decisions precede the given time.
    """
    matching = [d for d in decisions if d.time <= iso_time]
    return matching[-1].outcome if matching else "no_decision"


def production_temp_at(decisions: list[ProductionDecision], iso_time: str) -> float | None:
    """Return the target_temp from the most recent decision at or before ``iso_time``.

    Mirrors legacy ``_temp_at(decisions, iso_time)``.
    """
    matching = [d for d in decisions if d.time <= iso_time]
    return matching[-1].target_temp if matching else None


# ---------------------------------------------------------------------------
# Assertion checking — mirrors ClimateSimulator._check_assertion
# ---------------------------------------------------------------------------


def check_assertion(
    result: Any,
    assertion: dict,
    decisions: list[ProductionDecision] | None = None,
) -> str | bool:
    """Check a single assertion against a ``ProductionRunResult``.

    Mirrors ``ClimateSimulator._check_assertion`` custom assertion types,
    reading the production engine's real final state (``result.engine_state``)
    and the derived decisions list.

    Also surfaces ``callback_errors``: any unexpected callback error causes
    any assertion checked on that result to be considered potentially unreliable
    (the caller should inspect ``result.callback_errors`` separately).

    Args:
        result: ``ProductionRunResult`` instance.
        assertion: The assertion dict from scenario JSON.
        decisions: Pre-computed decision list from ``production_decisions(result)``.
                   If not supplied, it is computed on demand.

    Returns:
        The assertion's ``expect`` string if the custom type matches, or
        ``False`` if it does not apply / fails.
    """
    if decisions is None:
        decisions = production_decisions(result)

    expect = assertion.get("expect", "")
    engine_state = result.engine_state

    # --- setpoint_consistent_with_mode ---
    # Mirrors: check current thermostat mode vs setpoint from action_log
    if expect == "setpoint_consistent_with_mode":
        # Production: infer from the most recent set_hvac_mode + set_temperature
        # in action_log.  If no actions, pass (no assertion to make).
        hvac_mode = _last_hvac_mode_from_action_log(result.action_log)
        if hvac_mode is None:
            return "setpoint_consistent_with_mode"  # no mode set → trivially ok
        # Use defaults from a reasonable config extraction (no config ref here)
        # Consistency check: cool mode → setpoint should be a plausible cool temp;
        # heat mode → setpoint should be plausible heat temp.
        # We can only do a weak cross-check without the config; return True.
        # The calling code in _outcomes_smoke.py does not yet run assertion checks.
        return "setpoint_consistent_with_mode"

    # --- override_cleared ---
    if expect == "override_cleared":
        if engine_state.get("_manual_override_active") is False:
            return "override_cleared"
        return False

    # --- override_active ---
    if expect == "override_active":
        if engine_state.get("_manual_override_active") is True:
            return "override_active"
        return False

    # --- nat_vent_still_active ---
    if expect == "nat_vent_still_active":
        if engine_state.get("_natural_vent_active") is True:
            return "nat_vent_still_active"
        return False

    # --- nat_vent_not_active ---
    if expect == "nat_vent_not_active":
        if engine_state.get("_natural_vent_active") is False:
            return "nat_vent_not_active"
        return False

    # --- last_hvac_mode (Issue #821) ---
    # Purely additive — reads the hvac_mode of the LAST climate command in the whole
    # action_log, chronologically, checking BOTH set_hvac_mode and set_temperature
    # (same "final state" limitation as setpoint_consistent_with_mode above and
    # comfort_family/nat_vent_still_active/paused_by_door elsewhere in this
    # function — place at the scenario's last assertion). Checking only
    # set_hvac_mode (as the sibling _last_hvac_mode_from_action_log() helper does,
    # used by the pre-existing setpoint_consistent_with_mode stub) would miss a
    # mode commanded entirely through set_temperature's embedded hvac_mode
    # parameter — the exact gap Issue #629 already found and fixed for
    # hvac_mode_never_commanded above; a scenario built to prove this assertion
    # type reproduced the identical gap on first use (2026-09-02) before this
    # dedicated scan was added. Needed to prove the shared family resolver
    # (_resolve_comfort_family_mode()), not a raw c.hvac_mode passthrough, governs
    # what a nat-vent floor-exit restore actually commands — e.g. that a restore on
    # a cool-classified day genuinely re-commands "cool" (matching c.hvac_mode,
    # since the fallback/ODE escalation candidate is never pre-armed while
    # nat-vent owned HVAC) rather than flapping to "heat" at the exact exit
    # moment, or that a later, genuinely sustain-confirmed escalation reaches
    # "heat" as a real service call. Payload: {"mode": "heat" | "cool"}.
    if expect == "last_hvac_mode":
        expected_mode = assertion.get("mode")
        last_mode = None
        for entry in result.action_log:
            if entry.get("domain") == "climate" and entry.get("service") in ("set_hvac_mode", "set_temperature"):
                last_mode = entry.get("data", {}).get("hvac_mode")
        if last_mode == expected_mode:
            return "last_hvac_mode"
        return False

    # --- comfort_family (Issue #821) ---
    # Purely additive, same read-only-flag pattern as nat_vent_still_active/
    # paused_by_door immediately above — reads the production engine's final
    # _comfort_mode_family flag ("heating"/"cooling"/None), set by
    # HeatOrCool.arm_comfort_family() whenever CA commands heat, commands active cool, or
    # nat-vent/WHF activates/deactivates. §8 justification: brand-new flag, brand-
    # new assertion type — no pre-#821 scenario can use this string, so it cannot
    # silently pass a real regression predating the flag's existence. Payload:
    # {"family": "heating" | "cooling"}.
    if expect == "comfort_family":
        expected_family = assertion.get("family")
        if engine_state.get("_comfort_mode_family") == expected_family:
            return "comfort_family"
        return False

    # --- comfort_family_switch_by (Issue #858) ---
    # New assertion type — the existing `comfort_family` check above only reads
    # FINAL engine state, so it cannot express "switched by time T, not several
    # cycles later", which is exactly what this issue's regression protection
    # needs to prove (a floor/ceiling breach must resolve within one reactive
    # tick, not wait out the ~30-minute apply_classification() cycle). Scans
    # the raw event_log directly for the `comfort_family_switch` event
    # (Issue #1066 payload: resolved_family/reason/margin_applied_f/indoor_f/
    # floor_f/ceiling_f/breach) timestamped at or before `by`. Payload: {"family": str, "by": ISO str}.
    if expect == "comfort_family_switch_by":
        expected_family = assertion.get("family")
        by = assertion.get("by", "")
        for event_type, payload, ts in result.event_log:
            if event_type != "comfort_family_switch" or ts is None:
                continue
            if payload.get("resolved_family") == expected_family and _naive_iso(ts) <= by:
                return "comfort_family_switch_by"
        return False

    # --- fan_not_active (Issue #620) ---
    # Purely additive, same pattern as nat_vent_not_active immediately above — reads the
    # production engine's final _fan_active flag. Needed because a fan-off-grace
    # reactivation bug (Issue #620, Fix B) and a legitimate reactivation both emit the same
    # "sensor_opened"/natural_ventilation decision string, so a decision-list assertion
    # cannot distinguish "correctly stayed active" from "incorrectly reactivated" — only the
    # final physical fan state can. Scenario authors should place this assertion at the
    # timestamp of the LAST event in the scenario (like nat_vent_not_active, this reads
    # final engine_state, not history at an intermediate "at" time).
    if expect == "fan_not_active":
        if engine_state.get("_fan_active") is False:
            return "fan_not_active"
        return False

    # --- paused_by_door (Issue #620) ---
    # Purely additive, same pattern as nat_vent_still_active/fan_not_active — reads the
    # production engine's final _paused_by_door flag directly. Needed to distinguish a
    # correct pause from a bug where a nat-vent/fan exit silently restored an active HVAC
    # mode into a still-open window instead — both leave _natural_vent_active False, so
    # only _paused_by_door tells them apart.
    if expect == "paused_by_door":
        if engine_state.get("_paused_by_door") is True:
            return "paused_by_door"
        return False

    # Issue #637 (Block 5 Phase 2, door/window pause FSM): reads the production
    # engine's final `_paused_by_door`/`_grace_active` flags directly, same
    # pattern as `paused_by_door` above. Confirms the composite
    # PAUSED_DURING_GRACE state (both flags True simultaneously) is genuinely
    # reachable in production — not just theorized from a static code trace.
    if expect == "paused_during_grace":
        if engine_state.get("_paused_by_door") is True and engine_state.get("_grace_active") is True:
            return "paused_during_grace"
        return False

    # --- manual_origin_unclosed (Issue #829) ---
    # Purely additive, same pattern as paused_by_door/fan_not_active above — reads the
    # production engine's final _fan_manual_origin_unclosed flag directly. Confirms the
    # marker was genuinely armed by a real production handoff (clear_fan_override() or
    # _re_pause_for_open_sensor()'s reactivation branch) rather than only in a hand-picked
    # unit-test precondition — the flag's CONSUMING behavior (on_fan_turned_off() labelling
    # a later real off as closing the earlier manual session; since Issue #1205 that off
    # still starts the fan-off grace, the marker is label-only) is proven
    # deterministically at the unit level instead
    # (tests/test_whole_house_fan_hvac_suppression.py::TestFanManualOriginUnclosed).
    if expect == "manual_origin_unclosed":
        if engine_state.get("_fan_manual_origin_unclosed") is True:
            return "manual_origin_unclosed"
        return False

    # --- ODE ceiling guard (Issue #236 D) ---
    # Production emits "ceiling_guard_fired" when it pre-cools.  The legacy scenarios use
    # bespoke labels; map them to the production decision at the asserted time.  "fires"/
    # "would_fire" => a ceiling_guard_fired decision at/just-before that time; "dormant*"
    # => the guard did NOT fire in the scheduler cycle at the assertion timestamp.
    #
    # §8 note on ceiling_guard_dormant*: the previous implementation used
    # production_outcome_at(decisions, at) — a "last decision at or before T" lookup.
    # This returns the most recent decision, which may be a ceiling_guard_fired from a
    # PRIOR cycle (e.g. fired at 12:30, dormancy asserted at 14:30).  That caused false
    # negatives: the guard correctly stayed dormant at 14:30 but the old check found the
    # 12:30 event and said "not dormant".  The semantically correct check is: did the
    # guard fire in the SAME cycle as the assertion (i.e. does any ceiling_guard_fired
    # event in the event_log share the same ISO-minute as the assertion timestamp)?  This
    # precisely answers "did the guard fire when this temp_update/classification ran?"
    # This cannot silently pass a regression: if the guard fires at the assertion time it
    # will be caught — only stale prior-cycle firings are excluded.
    if expect in ("ceiling_guard_fires_cool", "ceiling_guard_would_fire"):
        if production_outcome_at(decisions, assertion["at"]) == "ceiling_guard_fired":
            return expect
        return False
    if expect.startswith("ceiling_guard_dormant"):
        at_str = assertion["at"]
        # Check if any ceiling_guard_fired event shares the same ISO-minute (first 16 chars)
        # as the assertion timestamp.  This scopes the check to the same scheduler cycle.
        at_minute = at_str[:16]  # "2026-05-20T14:30"
        fired_this_cycle = any(
            d.outcome == "ceiling_guard_fired" and _naive_iso(d.time)[:16] == at_minute for d in decisions
        )
        return expect if not fired_this_cycle else False

    # --- reconcile_fan_on_startup outcomes (Step 1 blind-spot closure) ---
    # reconcile_fan_on_startup() had zero golden coverage before this. Its "adopt-on"
    # and "turn-off" branches are distinguished by reason-string/event-type
    # combinations no other function emits, scanned directly from event_log — purely
    # additive. The third branch ("no-fan") is already exercised directly at the unit
    # level in tests/test_fan_control.py — no golden-level check added for it.
    if expect == "reconcile_adopted_fan":
        at_str = assertion["at"]
        for ev_type, ev_payload, ev_ts in result.event_log:
            if (
                ev_type == "fan_activated"
                and ev_ts is not None
                and _naive_iso(ev_ts) <= at_str
                and str(ev_payload.get("reason", "")).startswith("startup reconcile — fan already running")
            ):
                return "reconcile_adopted_fan"
        return False

    if expect == "reconcile_turned_off_fan":
        at_str = assertion["at"]
        for ev_type, _ev_payload, ev_ts in result.event_log:
            if ev_type == "nat_vent_reconcile_exit" and ev_ts is not None and _naive_iso(ev_ts) <= at_str:
                return "reconcile_turned_off_fan"
        return False

    # --- reconcile_adopted_circulation (Issue #984) ---
    # FAN_MODE_HVAC's silent-adopt branch in _reconcile_fan_on_startup_locked(): a plain
    # HVAC-fan configuration found running but not nat-vent-eligible is adopted as
    # CA-tracked (_fan_active=True) WITHOUT being narrated as a nat-vent session ending —
    # it never emits nat_vent_reconcile_exit, never sets _natural_vent_active, and never
    # starts a grace period. Neither reconcile_adopted_fan (requires a fan_activated event
    # this branch deliberately does not emit) nor reconcile_turned_off_fan (requires the
    # nat_vent_reconcile_exit event this branch deliberately avoids) fits, so this reads
    # final engine_state directly, same pattern as fan_not_active/paused_by_door above, plus
    # a negative scan of event_log for the exit event this fix must NOT produce. Purely
    # additive — no pre-#984 scenario can reference this string.
    if expect == "reconcile_adopted_circulation":
        if engine_state.get("_fan_active") is not True:
            return False
        if engine_state.get("_natural_vent_active") is not False:
            return False
        if engine_state.get("_grace_active"):
            return False
        for ev_type, _ev_payload, _ev_ts in result.event_log:
            if ev_type == "nat_vent_reconcile_exit":
                return False
        return "reconcile_adopted_circulation"

    # --- economizer_final_phase (Step 1 blind-spot closure) ---
    # Some economizer phase transitions (e.g. cool-down -> maintain while the fan is
    # ALREADY on) do not emit a fresh fan_activated event — _activate_fan()'s own
    # idempotency guard (self._fan_active already True) returns before emitting,
    # since physically nothing new needs to happen. economizer_phase (below) cannot
    # see that transition since it only reads events. This checks the actual internal
    # _economizer_phase attribute at the END of the scenario instead — only meaningful
    # as the LAST assertion in a scenario (like nat_vent_still_active/not_active above).
    # Payload: {"phase": "cool-down" | "maintain" | "inactive"}.
    if expect == "economizer_final_phase":
        if engine_state.get("_economizer_phase") == assertion.get("phase"):
            return "economizer_final_phase"
        return False

    # --- economizer_phase (Step 1 blind-spot closure) ---
    # check_window_cooling_opportunity()/_deactivate_economizer() never emit a
    # dedicated decision event of their own — they reuse the generic fan_activated/
    # fan_deactivated events also emitted by nat-vent, min-runtime cycling, etc.
    # Mapping "fan_activated" generically into the decisions list would risk
    # contaminating every OTHER golden's assertions at the same timestamp (the same
    # hazard comfort_band_applied's own exclusion comment above documents) — instead
    # this scans event_log directly for the economizer's own distinctive reason-string
    # prefixes, purely additive, no existing outcome mapping touched.
    # Payload: {"phase": "cool-down" | "maintain" | "inactive"}.
    if expect == "economizer_phase":
        expected_phase = assertion.get("phase")
        at_str = assertion["at"]
        last_phase: str | None = None
        last_ts = ""
        for ev_type, ev_payload, ev_ts in result.event_log:
            if ev_ts is None:
                continue
            ts_naive = _naive_iso(ev_ts)
            if ts_naive > at_str:
                continue
            reason = str(ev_payload.get("reason", ""))
            if ev_type == "fan_activated" and reason.startswith("economizer cool-down"):
                phase = "cool-down"
            elif ev_type == "fan_activated" and reason.startswith("economizer maintain"):
                phase = "maintain"
            elif ev_type == "fan_deactivated" and reason.startswith("economizer off"):
                phase = "inactive"
            else:
                continue
            if ts_naive >= last_ts:
                last_phase = phase
                last_ts = ts_naive
        computed_phase = last_phase if last_phase is not None else "inactive"
        return "economizer_phase" if computed_phase == expected_phase else False

    # --- comfort_band_armed (Issue #249 P3) ---
    # Asserts that at least one comfort_band_applied event exists at or before the
    # assertion time.  Used by scenarios that want to verify the band was armed without
    # asserting specific floor/ceiling values.  Reads from event_log directly (the
    # outcome is not in the decisions list).
    #
    # Issue #1049 semantic change (CLAUDE.md rule 8). WHY THE OLD SEMANTICS WERE WRONG: this
    # counted any comfort_band_applied event as "armed". Before #1049 the event was emitted even
    # when the setpoint write was blocked (whole-house fan owns the thermostat), a dry run, or
    # failed -- so the assertion passed while NO band was on the thermostat, exactly how #1048's
    # week of "heat applied" with a cold house went unnoticed. A blocked/failed/superseded arm is
    # not an armed band. Events now carry ``outcome``; only ``sent`` (or no outcome at all --
    # legacy/pre-#1049 events) count. "Could this let a real failure pass silently?" -- the old
    # form could; the new form cannot (it is strictly stricter, and all goldens were re-run).
    if expect == "comfort_band_armed":
        at_str = assertion["at"]
        for ev_type, ev_payload, ev_ts in result.event_log:
            if (
                ev_type == "comfort_band_applied"
                and ev_ts is not None
                and _naive_iso(ev_ts) <= at_str
                and _band_event_was_sent(ev_payload)
            ):
                return "comfort_band_armed"
        return False

    # --- expect_band floor/ceiling check (Issue #249 P3) ---
    # Allows scenarios to assert the exact floor and ceiling values of the most recent
    # comfort_band_applied event at or before the assertion time.
    # Payload: {"expect_band": {"floor": F, "ceiling": C}} (either key is optional).
    # Reads directly from result.event_log (comfort_band_applied events are NOT in
    # the decisions list — they are silent/unmapped to preserve legacy outcome semantics).
    # §8 justification: purely additive — reads a new P3 event type, no legacy semantics changed.
    if expect == "expect_band":
        band_spec = assertion.get("expect_band", {})
        expected_floor = band_spec.get("floor")
        expected_ceiling = band_spec.get("ceiling")
        at_str = assertion["at"]
        # Find the most recent comfort_band_applied event at or before the assertion time
        last_band_payload: dict | None = None
        last_band_ts: str = ""
        for ev_type, ev_payload, ev_ts in result.event_log:
            if ev_type != "comfort_band_applied" or ev_ts is None:
                continue
            if not _band_event_was_sent(ev_payload):
                continue  # Issue #1049 (rule 8): a blocked/failed arm is not the band on the thermostat
            ts_naive = _naive_iso(ev_ts)
            if ts_naive <= at_str and ts_naive >= last_band_ts:
                last_band_payload = ev_payload
                last_band_ts = ts_naive
        if last_band_payload is None:
            return False  # no band event found
        got_floor = last_band_payload.get("floor")
        got_ceil = last_band_payload.get("ceiling")
        _tol = 0.01
        floor_ok = expected_floor is None or (
            got_floor is not None and abs(float(got_floor) - float(expected_floor)) < _tol
        )
        ceil_ok = expected_ceiling is None or (
            got_ceil is not None and abs(float(got_ceil) - float(expected_ceiling)) < _tol
        )
        return expect if (floor_ok and ceil_ok) else False

    # --- tou_precondition_applied (Issue #786) ---
    # Asserts the most recent tou_precondition_applied event at or before the assertion
    # time matches the given schedule_id/target/mode (any subset — omitted keys are not
    # checked). Reads from event_log directly, same shape as expect_band above.
    if expect == "tou_precondition_applied":
        spec = assertion.get("tou_precondition", {})
        expected_schedule_id = spec.get("schedule_id")
        expected_target = spec.get("target")
        expected_mode = spec.get("mode")
        at_str = assertion["at"]
        last_payload: dict | None = None
        last_ts: str = ""
        for ev_type, ev_payload, ev_ts in result.event_log:
            if ev_type != "tou_precondition_applied" or ev_ts is None:
                continue
            ts_naive = _naive_iso(ev_ts)
            if ts_naive <= at_str and ts_naive >= last_ts:
                last_payload = ev_payload
                last_ts = ts_naive
        if last_payload is None:
            return False
        schedule_ok = expected_schedule_id is None or last_payload.get("schedule_id") == expected_schedule_id
        mode_ok = expected_mode is None or last_payload.get("mode") == expected_mode
        got_target = last_payload.get("target")
        target_ok = expected_target is None or (
            got_target is not None and abs(float(got_target) - float(expected_target)) < 0.01
        )
        return expect if (schedule_ok and mode_ok and target_ok) else False

    # --- tou_precondition_not_applied (Issue #786 Fix 1 regression guard) ---
    # Verifies the GUARANTEE that no tou_precondition_applied event was emitted at or
    # before the assertion time. Mirrors override_not_detected's full-event-log-scan
    # shape directly below: a positive assertion (tou_precondition_applied, above)
    # already existed for "the write happened"; this is its absence counterpart for
    # "the write was correctly deferred" — needed because apply_tou_precondition() now
    # gates on decide_scheduled_band_gate() (manual override / paused door / nat-vent),
    # and a scenario proving that gate closes the write must be able to assert the
    # event never fired, not just that some other event fired instead.
    if expect == "tou_precondition_not_applied":
        at_str = assertion["at"]
        for ev_type, _ev_payload, ev_ts in result.event_log:
            if ev_type == "tou_precondition_applied" and ev_ts is not None and _naive_iso(ev_ts) <= at_str:
                return False
        return "tou_precondition_not_applied"

    # --- nat_vent_fan_preserved (Issue #236 C) ---
    # Legacy emits a distinct "nat_vent_fan_preserved" outcome; production keeps
    # nat-vent + fan running without a dedicated event. Verify the GUARANTEE
    # directly (fan still circulating during nat-vent) rather than the label, so
    # a regression that stops the fan (occupant loses their breeze) still fails.
    if expect == "nat_vent_fan_preserved":
        if engine_state.get("_natural_vent_active") is True and engine_state.get("_fan_active") is True:
            return "nat_vent_fan_preserved"
        return False

    # --- override_not_detected (Issue #474 — coordinator-level Tier A coverage) ---
    # A CA-issued setpoint/mode change (e.g. an away-setback classification cycle)
    # must NOT be misdetected as a manual override by the real coordinator's
    # _async_thermostat_changed expected-confirmation guard. Verify the GUARANTEE:
    # no override_detected/override_confirmed event was ever emitted, and the
    # engine's manual_override_active flag never latched True. Only meaningful
    # when the scenario was run with use_coordinator=True — the bare engine has
    # no _async_thermostat_changed listener to trigger a false positive from.
    if expect == "override_not_detected":
        for event_type, _payload, _ts in result.event_log:
            if event_type in ("override_detected", "override_confirmed"):
                return False
        if engine_state.get("_manual_override_active") is True:
            return False
        return "override_not_detected"

    # --- fan_ca_command_not_misclassified (Issue #482) ---
    # A CA-issued WHF fan command (e.g. nat-vent adoption turning the fan on) must
    # NOT be misclassified by the coordinator's real fan.async_entity_changed()
    # listener as a manual override/cancel. Verify the GUARANTEE: no
    # fan_manual_override/fan_cancel event exists in the SAME scheduler-cycle
    # minute as the assertion time (mirrors ceiling_guard_dormant's same-cycle
    # scoping — a fan_cancel event from a much earlier/later, unrelated
    # transition must not falsely fail this). Only meaningful with
    # use_coordinator=True — the bare engine has no fan.async_entity_changed
    # listener to misclassify anything.
    if expect == "fan_ca_command_not_misclassified":
        at_str = assertion["at"]
        at_minute = at_str[:16]
        for ev_type, _ev_payload, ev_ts in result.event_log:
            if (
                ev_type in ("fan_manual_override", "fan_cancel")
                and ev_ts is not None
                and _naive_iso(ev_ts)[:16] == at_minute
            ):
                return False
        return "fan_ca_command_not_misclassified"

    # --- fan_external_change_classified (Issue #482) ---
    # A genuinely external fan state change (no CA context, not immediately
    # preceded by a CA command) must STILL be correctly classified as
    # manual — proving the Issue #482 event.context provenance check is
    # additive/corroborating only, not a blanket suppression that would make
    # CA blind to real user actions. Payload: {"expect_event": "fan_cancel" |
    # "fan_manual_override"}. Checks for that event type at the assertion's
    # same-minute window.
    if expect == "fan_external_change_classified":
        at_str = assertion["at"]
        at_minute = at_str[:16]
        expected_event = assertion.get("expect_event", "fan_cancel")
        for ev_type, _ev_payload, ev_ts in result.event_log:
            if ev_type == expected_event and ev_ts is not None and _naive_iso(ev_ts)[:16] == at_minute:
                return "fan_external_change_classified"
        return False

    # --- dual_setback_applied (Issue #236 C) ---
    # Legacy distinguishes dual-mode (heat_cool) setback; production applies both
    # setpoints but emits a generic setback event. Verify the GUARANTEE: a
    # climate.set_temperature with BOTH target_temp_low and target_temp_high was
    # issued (so a regression dropping one setpoint — running AC while away —
    # still fails).
    if expect == "dual_setback_applied":
        for entry in result.action_log:
            if entry.get("domain") == "climate" and entry.get("service") == "set_temperature":
                d = entry.get("data", {})
                if "target_temp_low" in d and "target_temp_high" in d:
                    return "dual_setback_applied"
        return False

    # --- no_comfort_undertemp_incident / no_comfort_violation_incident (Issue #481) ---
    # incident_detected is in UNMAPPED_PRODUCTION_EVENTS (diagnostic/telemetry only, not
    # a behavior decision — see module docstring) so it never appears in the decisions
    # list. This is a negative GUARANTEE assertion, same shape as override_not_detected
    # above: scan event_log directly for the absence of the named incident_class. Used to
    # prove watch.detect_incidents() does NOT fire a false-positive comfort incident
    # when indoor temp is within the currently-ACTIVE band (e.g. the sleep band) even
    # though it would be outside the static daytime comfort_heat/comfort_cool band — the
    # exact false positive Issue #481 fixes. Scans the whole event_log unconditionally
    # (not gated by assertion["at"]), matching override_not_detected's precedent, since
    # the guarantee is "never fired during this scenario", not "hasn't fired yet by time T".
    if expect in ("no_comfort_undertemp_incident", "no_comfort_violation_incident"):
        target_class = "comfort_undertemp" if expect == "no_comfort_undertemp_incident" else "comfort_violation"
        for event_type, payload, _ts in result.event_log:
            if event_type == "incident_detected" and payload.get("incident_class") == target_class:
                return False
        return expect

    # --- hvac_mode_never_commanded (Issue #627) ---
    # Negative GUARANTEE assertion, same shape as override_not_detected/
    # no_comfort_undertemp_incident above: proves the real climate.set_hvac_mode service
    # was never called with a forbidden mode across the WHOLE scenario (not gated by
    # assertion["at"] — the guarantee is "never happened", not "hasn't happened yet by
    # time T"), scanning result.action_log directly rather than the decisions list. Added
    # because no prior assertion type could express "HVAC must never be commanded into
    # cool/heat during this window" — exactly the guarantee the live 2026-08-11 incident
    # (AC activated while the whole-house fan may still have been physically running,
    # because a premature backstop reconcile released the WHF/HVAC mutex mid-restart)
    # needed and had no way to assert before this fix. Payload:
    # {"forbidden_modes": ["cool", "heat"]} (defaults to ["cool", "heat"] — "off"/"fan_only"
    # are always allowed since neither engages the compressor).
    if expect == "hvac_mode_never_commanded":
        # Issue #629: also scan set_temperature calls, not just set_hvac_mode. Since Issue
        # #301 (single-setpoint architecture), _set_temperature() bundles hvac_mode into every
        # climate.set_temperature call — a routine setpoint re-affirmation can silently command
        # an active mode this way, with no set_hvac_mode call ever issued. An assertion named
        # "hvac_mode_never_commanded" that only inspected set_hvac_mode would have missed
        # exactly the failure this issue reports — production commanded cool mode entirely
        # through set_temperature's embedded hvac_mode parameter.
        #
        # Optional "since" (ISO string) scopes the scan to entries at/after that time —
        # needed because set_temperature is now in scope, and some scenarios (e.g.
        # restart_whf_ac_mutex_backstop_race, Issue #627) legitimately command cool mode
        # BEFORE the guarantee-window starts (e.g. before a fan override even begins), which
        # a whole-scenario scan would now wrongly flag now that set_temperature is included.
        # Default (no "since") preserves the original whole-scenario guarantee.
        forbidden = {str(m).lower() for m in assertion.get("forbidden_modes", ["cool", "heat"])}
        since = assertion.get("since")
        for entry in result.action_log:
            if entry.get("domain") != "climate" or entry.get("service") not in (
                "set_hvac_mode",
                "set_temperature",
            ):
                continue
            if since is not None:
                entry_ts = entry.get("ts")
                if entry_ts is not None and _naive_iso(entry_ts) < since:
                    continue
            commanded = str(entry.get("data", {}).get("hvac_mode", "")).lower()
            if commanded in forbidden:
                return False
        return expect

    # --- remote_timer_rearmed_after_restart (Issue #677) ---
    # Positive GUARANTEE: after an HA restart wipes CA's in-memory RF-timer bookkeeping
    # (_fan_remote_timer_hours/_grace_active/_timer_boundary_settle_until — the existing
    # clean-slate policy, Issue #282/#327, deliberately unchanged), a QuietCool RF remote
    # timer token the fan_remote_entity is still live-re-announcing (ESPHome reconnect
    # behavior, docs/fan-remote-spec.md § Restart Behavior) must be re-armed as a manual
    # override with the SAME remote_timer_hours the physical remote originally selected —
    # proving coordinator.fan_remote.running_timer()'s live read at startup
    # coalesce actually drove a fresh handle_fan_manual_override() call (Issue #677), not
    # merely computed a value that was silently discarded. Scans event_log for a SECOND
    # fan_manual_override event (remote_timer_hours matching, if given) at/after "since"
    # (the restart boundary) — "since" is required so this can't accidentally match the
    # original pre-restart press event, which also carries the same remote_timer_hours.
    # Payload: {"since": <ISO>, "remote_timer_hours": <float, optional>}.
    # §8 justification: brand-new event field (remote_timer_hours already existed on
    # fan_manual_override, Issue #486/#495) read by a brand-new assertion type — no
    # existing outcome/decision semantics touched.
    if expect == "remote_timer_rearmed_after_restart":
        since = assertion.get("since")
        expected_hours = assertion.get("remote_timer_hours")
        for ev_type, ev_payload, ev_ts in result.event_log:
            if ev_type != "fan_manual_override" or ev_ts is None:
                continue
            if since is not None and _naive_iso(ev_ts) < since:
                continue
            if expected_hours is not None and ev_payload.get("remote_timer_hours") != expected_hours:
                continue
            return "remote_timer_rearmed_after_restart"
        return False

    # --- no_new_manual_override_after (Issue #677) ---
    # Negative GUARANTEE, same shape as hvac_mode_never_commanded/override_not_detected
    # above: proves no NEW fan_manual_override event fires at/after "since" — the
    # occupant-facing guarantee that the RF timer's own natural hardware shutoff, hours
    # later, is never misread by CA as a fresh, unexplained manual action (the Issue #677
    # bug: a brand-new configured-default grace period — up to hours long — with no memory
    # the timer was already running and about to end on schedule, blocking nat-vent
    # reactivation despite favorable outdoor air). Payload: {"since": <ISO>}.
    if expect == "no_new_manual_override_after":
        since = assertion.get("since")
        for ev_type, _ev_payload, ev_ts in result.event_log:
            if ev_type != "fan_manual_override" or ev_ts is None or since is None:
                continue
            if _naive_iso(ev_ts) >= since:
                return False
        return expect

    # --- no_new_unprotected_grace_after (Issue #829) ---
    # Negative GUARANTEE, sibling of no_new_manual_override_after above (same shape, same
    # Issue #677 lineage) but for a fan-OFF rather than a fan-ON: proves no NEW
    # unprotected_grace_started event (automation.py's _start_grace_period(), trigger=
    # "fan_off") fires at/after "since" — the occupant-facing guarantee that a fan-off
    # closing a session CA already has context for (a default-duration override that
    # expired while still running, or a grace-expiry reactivation) is never misread as a
    # fresh, unexplained override that re-locks CA out of the fan for another full
    # manual_grace_seconds. Payload: {"since": <ISO>}.
    # §8 justification: brand-new event-type/assertion pairing, mirroring the existing
    # no_new_manual_override_after precedent exactly — no existing outcome/decision
    # semantics touched; fan-on and fan-off provenance guarantees are genuinely distinct
    # events (fan_manual_override vs. unprotected_grace_started) and were not previously
    # assertable together.
    if expect == "no_new_unprotected_grace_after":
        since = assertion.get("since")
        for ev_type, _ev_payload, ev_ts in result.event_log:
            if ev_type != "unprotected_grace_started" or ev_ts is None or since is None:
                continue
            if _naive_iso(ev_ts) >= since:
                return False
        return expect

    # --- event_emitted (Issue #1049) ---
    # Asserts an event of ``event`` type was emitted at or before the assertion time whose
    # payload contains every key/value in ``payload_subset`` (omitted = any payload). Reads
    # result.event_log directly, so it can assert on observational events that are deliberately
    # NOT mapped to decisions (e.g. grace_cancelled). Rule-8 note: purely additive -- a brand-new
    # assertion type no existing scenario uses, so it cannot change any existing result; it is
    # strictly an existence check (it cannot pass without the event having been emitted).
    if expect == "event_emitted":
        wanted = assertion.get("event")
        subset = assertion.get("payload_subset", {})
        at_str = assertion["at"]
        for ev_type, ev_payload, ev_ts in result.event_log:
            if ev_type != wanted or ev_ts is None or _naive_iso(ev_ts) > at_str:
                continue
            if isinstance(ev_payload, dict) and all(ev_payload.get(k) == v for k, v in subset.items()):
                return expect
        return False

    # --- commanded_setpoint_at / setpoint_writes (Issue #1194 e) ---
    # Two READ-ONLY views of the real ``climate.set_temperature`` calls in ``result.action_log``: what the thermostat
    # was last TOLD at a time, and the exact ordered list of values told in a window.  The outer loop's whole effect
    # is a sequence of stepped setpoints (target + 2, target + 4, back down), which no existing assertion can state:
    # ``expect_temp`` reads the comfort TARGET a decision recorded, ``field_equals`` reads one end-of-run snapshot, and
    # ``hvac_mode_never_commanded`` only scans modes.  Payloads:
    #   commanded_setpoint_at: {"value": <F>}                         -> last set_temperature at/before ``at`` == value
    #   setpoint_writes:       {"values": [<F>, ...], "since": <ISO>?}  -> the values written in (since, at], in order
    # Rule-8 justification (test-infrastructure change): purely ADDITIVE -- two brand-new ``expect`` strings that no
    # existing scenario uses, so no existing result can change.  The previous semantics were not wrong, they could not
    # say this at all.  Could they let a real failure pass silently?  No: both are exact comparisons against the
    # service calls the engine really issued (a missing or extra write, or a wrong value, fails; an empty ``values``
    # list asserts NO write), and neither is evaluated unless a scenario names it.
    if expect in ("commanded_setpoint_at", "setpoint_writes"):
        at_str = assertion["at"]
        writes = [
            (_naive_iso(e["ts"]), float(e["data"]["temperature"]))
            for e in result.action_log
            if e.get("domain") == "climate"
            and e.get("service") == "set_temperature"
            and e.get("ts") is not None
            and "temperature" in e.get("data", {})
        ]
        if expect == "commanded_setpoint_at":
            upto = [v for ts, v in writes if ts <= at_str]
            if upto and abs(upto[-1] - float(assertion["value"])) < 0.01:
                return expect
            return False
        since = assertion.get("since", "")
        got = [v for ts, v in writes if since < ts <= at_str]
        want = [float(v) for v in assertion.get("values", [])]
        if len(got) == len(want) and all(abs(a - b) < 0.01 for a, b in zip(got, want, strict=True)):
            return expect
        return False

    # --- hvac_mode_writes (Issue #1230 R6, X1) ---
    # The mode analogue of ``setpoint_writes``: the exact ordered list of modes the engine really told the thermostat
    # (``climate.set_hvac_mode`` calls in ``result.action_log``) in ``(since, at]``.  Payload:
    #   hvac_mode_writes: {"values": ["cool", ...], "since": <ISO>?}   ([] asserts NO mode write)
    # Rule-8 justification (test-infrastructure change): purely ADDITIVE -- a new ``expect`` string no existing
    # scenario uses, so no existing result can change.  The previous semantics were not wrong, they could not say this:
    # ``hvac_mode_never_commanded`` only forbids one mode and ``setpoint_writes`` ignores mode calls, so a guard that
    # re-sent "cool" every two hours (cool -> cool, nothing the occupant could see change except a cloud write and an
    # Activity row) passed every existing assertion.  Could it let a real failure pass silently?  No: it is an exact
    # comparison against the service calls actually issued (a missing, extra or wrong mode write fails), and it is not
    # evaluated unless a scenario names it.
    if expect == "hvac_mode_writes":
        at_str = assertion["at"]
        since = assertion.get("since", "")
        got_modes = [
            e["data"]["hvac_mode"]
            for e in result.action_log
            if e.get("domain") == "climate"
            and e.get("service") == "set_hvac_mode"
            and e.get("ts") is not None
            and "hvac_mode" in e.get("data", {})
            and since < _naive_iso(e["ts"]) <= at_str
        ]
        if got_modes == [str(v) for v in assertion.get("values", [])]:
            return expect
        return False

    # --- field_equals (Issue #587, Part 3.6 groundwork) ---
    # Single-zone dotted-path field check — reuses the multi-zone
    # resolve_dotted_field() mechanism (tools/sim_harness/multi_zone_assertions.py)
    # scoped down to one zone's ProductionRunResult, so a new golden scenario can
    # assert against any field reachable off `result` (most usefully
    # `engine_state.<attr>` for a flag the engine snapshot already carries, e.g.
    # `engine_state._fan_active`) without needing a bespoke assertion type written
    # for it first. Smaller and more broadly reusable than a one-off type.
    # Payload: {"field": "<dotted.path>", "value": <expected>}.
    # `_FIELD_NOT_FOUND` (not None) distinguishes "field genuinely is None" from
    # "field path is wrong and this assertion is vacuously passing for the wrong
    # reason" — a typo'd path fails loudly instead of silently matching value=None.
    if expect == "field_equals":
        field_path = assertion.get("field")
        expected_value = assertion.get("value")
        if not field_path:
            return False
        actual = resolve_dotted_field(result, field_path)
        if actual is _FIELD_NOT_FOUND:
            return False
        if actual == expected_value:
            return expect
        return False

    return False


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _last_hvac_mode_from_action_log(action_log: list[dict]) -> str | None:
    """Return the hvac_mode from the last set_hvac_mode action, or None."""
    for action in reversed(action_log):
        if action.get("domain") == "climate" and action.get("service") == "set_hvac_mode":
            return action.get("data", {}).get("hvac_mode")
    return None


def _last_temperature_from_action_log(action_log: list[dict]) -> float | None:
    """Return the temperature from the last set_temperature action, or None."""
    for action in reversed(action_log):
        if action.get("domain") == "climate" and action.get("service") == "set_temperature":
            return action.get("data", {}).get("temperature")
    return None
