<!-- Nav: ← [docs/00-PROJECT-INSTRUCTIONS.md] | → [scheduler.py | coordinator.py | automation.py#L3137 | config_flow.py | thermal_lead_time.py] | ↔ [docs/08-COMPUTATION-REFERENCE.md] -->

# Time-of-Use (TOU) Scheduler — Territory Spec (Tier 3)

> **Note (0.9.100, Issue #1762):** the classic dashboard (`frontend/index.html`) named in this document was removed (the file is now only a redirect to the dashboard); the dashboard is `new_dashboard.html` + `nd_*.js` (+ `chart_v2.js`). References to `index.html` below describe how the feature was built and tested and are kept as history.

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What does a `cost_period` schedule contain, and what does it deliberately NOT contain? | `id`, `name`, `days`, `start`, `end`, `cost_tag` (`"high"`/`"low"`), plus the optional `applies_to` (cooling/heating days, #1558), `condition_entity` (enable entity, #1565) and the pre-heat / pre-cool limits `preheat_max` / `precool_min` (absolute °F, blank = no limit, #1984). The #786 "no temperature field" rule was reversed for these limits by the owner on 2026-12-22. | [Scope](#scope), [Data Model](#data-model), [Pre-heat and pre-cool limits](#pre-heat-and-pre-cool-limits-issue-1984) |
| Can a schedule pre-heat (pre-cool) less than the whole comfort range (Issue #1984)? | Yes: "Pre-heat no higher than" / "Pre-cool no lower than" on each schedule cap the bank target (Home/Guest and Away/Vacation); the lead time is sized for the capped target. A limit at or below the heating temperature in force at the period start (at or above the cooling one) means no bank; recorded as `tou_bank_limited`. | [Pre-heat and pre-cool limits](#pre-heat-and-pre-cool-limits-issue-1984) |
| What happens DURING a high-cost period (Issue #1984 part B)? | Per schedule, "During the period" (`during_period`): Normal (default; the comfort range as usual, byte-identical to before), Lower or Off (part C). Lower: at home on a heating day the heating setpoint is lowered (on a cooling day the cooling setpoint raised) by the schedule's "Lower by" (`lower_by_f`, default 4 °F / 2.2 °C) for the whole period, never past the lowest (highest) safe temperature. Applied inside `select_comfort_band()` (band context `tou_peak_lower`), so every reader follows; an edge timer plus the 5-minute backstop put the normal range back on time. Off: heating off down to the lowest safe temperature (cooling up to the highest), the thermostat set there so it guards it itself; context `tou_peak_off`, any occupancy, never further in than the band it replaces. |  [During the period](#during-the-period-issue-1984-part-b) |
| Can a schedule apply only on cooling (or heating) days, or only while an entity is on (Issues #1558, #1565)? | Yes, per schedule: `applies_to` (`both`/`cool`/`heat`) and `condition_entity` (binary_sensor/input_boolean/switch; on = applies, off = skipped, missing/unavailable = applies + WARNING). One filter (`scheduler.filter_schedules()`) at the top of `tou.resolve()`; a state listener acts on an entity change at once. | [Applies-to and enable entity](#applies-to-and-enable-entity-issues-1558-1565) |
| Can the hours come from Home Assistant (Issue #891)? | Yes: `hours_entity`. A list's periods up to 30 minutes apart are joined and one still under 30 minutes is skipped. A change is acted on at once: a bank whose period moved or went ends (`tou._period_gone`), and the running period keeps the start it had when a source drops past hours (`keep_start`). An unreadable source raises an entity-health card |
| How is midnight/day-of-week resolved for a schedule spanning midnight? | Two explicit calendar-day membership tests (today's weekday for the pre-midnight portion, yesterday's for the post-midnight portion) — never a single numeric hour shift. | [Midnight & Day-of-Week Resolution](#midnight--day-of-week-resolution) |
| What temperature does pre-conditioning actually bank toward? | Whatever `resolve_comfort_heat()`/`resolve_comfort_cool()` (nat_vent_gate.py) already resolves for that moment — plain `comfort_heat`/`comfort_cool`, or the sleep-window value if the high-cost period's START falls inside the sleep window (`_in_sleep_window(schedule_start)`, `scheduler.py`; corrected 2026-11-15: it is not an overlap test), capped by the schedule's own pre-heat / pre-cool limit when it has one (Issue #1984). | [Banking Target Resolution](#banking-target-resolution) |
| Why does the "coast" phase after pre-conditioning need no dedicated code? | `_apply_comfort_band()` issues a single-setpoint *threshold* command; a real thermostat only acts once indoor crosses it. Confirmed by a prerequisite test before any implementation began — not assumed. | [Coast Phase — Confirmed, Not Assumed](#coast-phase--confirmed-not-assumed) |
| How is the pre-conditioning lead time computed? | `thermal_lead_time.compute_lead_minutes_from_rate()` — one formula shared by 4 call sites (this feature, adaptive pre-heat, ODE ceiling guard, warm-day briefing), each with its own bounds/fallback. | [Lead-Time Computation](#lead-time-computation) |
| Where does the chart's Target Band show pre-conditioning, and how does it stay in sync with what's actually commanded? | `compute_target_band_schedule()`'s `tou_precondition_window` parameter — an additive override applied after the normal band, same shape as the existing `pre_cool_target` mechanism. Both call sites (chart builder, ODE curve builder) always receive the same resolved window. | [Chart Coverage](#chart-coverage) |
| Does the chart show the actual system target (not just the comfort band range), and does it know about TOU/nat-vent? | Yes — one bold "Target" line, historical half from `chart_log`'s `setpoint`/`nat_vent_target` fields (on rows where the remote-sensor outer loop holds an offset, `comfort_target` takes precedence so the line stays at the room's target and the commanded value is the separate `commanded_setpoint_history` series, Issue #1194 d), forward half from `chart_data.compute_effective_target_forward()`'s 3-tier TOU→nat-vent→band-edge derivation. Supersedes the old dead `predicted_setpoint`/`historical_setpoint` fields and the thin `defense_lines` overlay. | [Unified Target Line](#unified-target-line-issue-786-follow-up-phase-3) |
| Does TOU pre-conditioning work while Away/Vacation? | Yes (Issue #899) — but NOT by banking to the comfort-band edge like Home/Guest. Instead it predicts passive drift over the window (`k_passive * (indoor - outdoor)`, capped), splits the capped amount in half: half becomes precool/preheat depth, half becomes a temporary widening of the away/vacation setback edge for the window's duration. | [Away/Vacation Extension](#awayvacation-extension-issue-899) |

## Scope

- **Files:**
  - `custom_components/climate_advisor/scheduler.py` — schedule storage shape, resolution, banking-phase decision (the whole module)
  - `custom_components/climate_advisor/thermal_lead_time.py` — shared lead-time-from-rate helper (the whole module)
  - `custom_components/climate_advisor/time_of_use_live.py` — the live side, `coordinator.tou` ([zone parts](zone-parts-spec.md)): `resolve()`, `async_apply_bank()`, `bank_window()`, the period's timers and Activity events, the enable-entity and hours listeners, the Status values
  - `custom_components/climate_advisor/target_band.py` / `indoor_prediction.py` — the `compute_target_band_schedule()`/`_build_predicted_indoor_future()` `tou_precondition_window` parameter
  - `custom_components/climate_advisor/coordinator.py` — the `status.automation_status()` TOU branch, `current_hold()`
  - `custom_components/climate_advisor/automation.py` — `apply_tou_precondition()` (L7502), `_set_temperature_for_mode()`'s `target_override` parameter (L3100)
  - `custom_components/climate_advisor/config_flow.py` — `async_step_scheduler()` (L1518), `async_step_scheduler_edit()` (L1543)
  - `custom_components/climate_advisor/nat_vent_gate.py` — `resolve_comfort_cool()` (the cool-side counterpart to the pre-existing `resolve_comfort_heat()`), reused (not reimplemented) by `scheduler.py`
  - Issue #899 (Away/Vacation extension — see [Away/Vacation Extension](#awayvacation-extension-issue-899)): `scheduler.py::resolve_tou_away_vacation_phase()`; `comfort_band.py::select_comfort_band()`'s `tou_expansion_f` parameter, `apply_tou_away_vacation_precondition()`, `_apply_occupancy_away_vacation_decision()`'s observability log; `time_of_use_live.py::_sync_away()`, `_fire_away_start()`; `const.py::TOU_SETBACK_PRECOND_MAX_DELTA_F`

What this spec does NOT cover:
- The overnight weather-trend-driven pre-cool mechanism (`compute_pre_cool_target()`, `resolve_pre_cool_modifier()`, `pre_cool.py`) — a structurally distinct, older mechanism kept architecturally separate from TOU banking (two different reasons to pre-cool, not one).
- A `comfort_zone` schedule type (user-defined arbitrary comfort-band windows) — part of the original feature request but explicitly deferred to a future issue; this spec's `Schedule` shape supports only `cost_period`.
- The ODE ceiling guard (`ode_ceiling_guard.py`) beyond its use of `thermal_lead_time.compute_lead_minutes_from_rate()`.

## Origin

GitHub issue #786, following a request on the project roadmap issue (#11) from a user who manually pre-cools/pre-heats a few degrees before a scheduled high electricity-rate window. The design generalizes this to arbitrary day-of-week/time windows with a design simplification made mid-implementation: rather than asking the user to configure a target temperature to bank to, the system reuses the home's own existing comfort-band edge and its already-learned thermal response rate — mirroring the project's existing overnight whole-house-fan "bank cool" pattern (`sleep_heat`/`sleep_cool`), generalized to any scheduled window instead of only the nightly one.

## Data Model

`Schedule` (frozen dataclass, `scheduler.py`):

| Field | Type | Notes |
|---|---|---|
| `id` | `str` | uuid4 hex, assigned at creation by `config_flow.py` |
| `name` | `str` | user-facing label |
| `days` | `tuple[str, ...]` | 3-letter weekday abbreviations (`WEEKDAY_ABBREVS = ("mon","tue","wed","thu","fri","sat","sun")`), or `("all",)` (the `ALL_DAYS` sentinel — data-model/`scheduler.py` only as of the Issue #786 UI-polish follow-up; the config-flow day selector no longer offers it, since checking all 7 weekday boxes is functionally identical and the sentinel was redundant UI surface. `scheduler.py`'s `ALL_DAYS`/`_days_match()` handling and `config_flow.py`'s `_format_schedule_summary()` "All days" display branch are both kept for backward compat with already-saved `days=["all"]` schedules) |
| `start` | `str` | `"HH:MM"` or `"HH:MM:SS"` (HA's `TimeSelector` returns the latter) — local wall-clock, civil time |
| `end` | `str` | same shape as `start` |
| `applies_to` | `str` | Issue #1558: `"both"` (default), `"cool"`, `"heat"` — which setpoint this schedule may change ("TOU changes this setpoint"), before and during its high-cost period. TOU only ever moves the setpoint of the day's direction, so `cool` means the heating setpoint is never changed (no pre-heat, no Away floor widening). Stored only when not `"both"` |
| `condition_entity` | `str \| None` | Issue #1565: the schedule applies only while this `binary_sensor`/`input_boolean`/`switch` is on. Stored only when set |
| `hours_entity` | `str \| None` | Issue #891: a `schedule` helper or a `sensor` with a `periods` list. While it can be read its periods replace `days`/`start`/`end`; while it can't, the typed hours apply. Stored only when set. What it gives now is `Schedule.hours` (runtime only, `tou_hours.TouHoursWatch`), read by every hour helper through `blocks(start, end)` |
| `preheat_max` | `float \| None` | Issue #1984: "Pre-heat no higher than", absolute °F (shown in the zone's unit). Blank (`None`) = no limit. Stored only when set |
| `precool_min` | `float \| None` | Issue #1984: "Pre-cool no lower than", absolute °F. Blank = no limit. Stored only when set |
| `during_period` | `str` | Issue #1984 part B: "During the period", `"normal"` (default), `"lower"` or `"off"` (part C) (`DURING_PERIOD_VALUES`). An unknown value reads as Normal. Stored only when not `"normal"` |
| `lower_by_f` | `float` | Issue #1984 part B: "Lower by", a °F difference (shown in the zone's unit), default 4.0 (2.2 °C), clamped to 1–10 °F on read. Used only when `during_period` is `"lower"`. Stored only when not the default |
| `on_arrival` | `str` | Issue #1984: "If someone comes home", `"stay"` (default) or `"comfort"` (`ON_ARRIVAL_VALUES`). Used only when `during_period` is `"lower"` or `"off"`. An unknown value reads as `"stay"`. Stored only when not the default |
| `cost_tag` | `str` | `COST_TAG_HIGH` (`"high"`) or `COST_TAG_LOW` (`"low"`) at the data-model level. As of the Issue #786 UI-polish follow-up, the config-flow edit form no longer exposes a cost_tag selector — every schedule created/edited via the UI is hardcoded to `COST_TAG_HIGH` (it's the only value with any live behavioral consumer: `resolve_tou_phase()` only ever checks for `cost_tag == COST_TAG_HIGH`). `scheduler.py` still parses any `cost_tag` value permissively, and `COST_TAG_LOW` is kept as dead-but-harmless for backward compat with any pre-existing "low" schedule |

Until Issue #1984 no temperature field existed in this shape, deliberately (see [Origin](#origin)): the bank always went to the comfort range's own edge. **Reversed on 2026-12-22 by the owner (Issue #1984):** a household with a wide comfort range (21–24 °C) wanted the house pre-heated only to 22 °C before the evening peak, and the only alternative was to narrow the comfort range itself, which changes every other hour of the day. A schedule may now carry the two limits above. They only ever LIMIT the bank (never move it past the comfort edge), and every schedule saved before reads with no limit and is stored byte-identically. #1984 part B adds "During the period" (Normal / Lower) and "Lower by" to the same record and the same editor, and part C adds Off; a schedule saved before reads as Normal and is stored byte-identically.

**Storage**: `config_entry.data["schedules"]`, a plain list of `Schedule`-shaped dicts. No new file — per `docs/HA-BOUNDARY-EXCEPTIONS.md` §1, the config-root data files are a fixed set (`ENTRY_SCOPED_FILES` plus the investigation reports file), and schedule data doesn't meet the bar for a new one. `CONFIG_METADATA` (`const.py`) is a flat per-field scalar dict with no list-of-records precedent, so `"schedules"` deliberately bypasses it rather than being forced into that shape.

**Cap**: `MAX_SCHEDULES = 5`, enforced by `config_flow.py` (the "+ Add" option is omitted from the scheduler list step once 5 exist, and `async_step_scheduler_edit()` defensively ignores an add attempted past the cap). `scheduler.py`'s resolver functions do **not** enforce this themselves — an arbitrary-length list is accepted, keeping the boundary a config-flow-layer concern only (see `tests/test_scheduler.py::TestFiveScheduleCapIsAConfigFlowConcern`).

## Applies-to and enable entity (Issues #1558, #1565)

**Occupant view.** A gas-furnace home gains nothing from pre-heating before a high-cost period (heating is not electric), so a schedule can be limited to changing only the **cooling setpoint** (or only the heating setpoint). TOU only ever moves the setpoint of the day's direction (the bank, and the Away/Vacation widening during the period), so "Cooling only" means the heating setpoint is never changed. A seasonal rate (e.g. on-peak only June–September) is modelled by an **enable entity**: the schedule applies only while it is on. A schedule left at the defaults behaves exactly as before.

**Storage.** Stored schedules are read by `scheduler.schedule_from_dict()`: unknown keys are ignored (DEBUG), a record missing a required field is skipped with a WARNING (before, `Schedule(**stored)` raised and the whole update cycle failed), `days` lists become tuples, and an unrecognised `applies_to` means `both`. `schedule_to_dict()` writes required fields always and optional ones only when not their default; the options editor and `GET /api/climate_advisor/settings_extra` both use it (`SCHEDULE_FIELDS` is the one field list). The editor keeps any stored field it does not show; a blank enable entity removes the key.

**Downgrades are not supported.** After a schedule stores `applies_to` or `condition_entity`, a build at or below 0.9.38 cannot read it: that zone fails to set up (no entities, no control) until the field is removed. The release notes say so.

**The one filter.** `filter_schedules(schedules, state_of, hvac_mode)` runs once at the top of `tou.resolve()`. Every resolver (`resolve_tou_phase`, `resolve_tou_away_vacation_phase`, `resolve_active_schedules`), the chart, the Status card and the Activity record see only the schedules that apply; order is kept (the earliest applicable schedule wins).

1. `applies_to` first (no state read): on a `heat` or `cool` day, a schedule for the other direction is skipped (`not_applied_heat` / `not_applied_cool`). On any other day it is kept, so the existing "no pre-conditioning needed today" line is unchanged.
2. `condition_entity`: `on` keeps it; missing or unavailable keeps it (fails open, listed in `failed_open`, WARNING once, and an entity-health card "the schedule still applies"); any other state skips it (`condition_off`).

**Skipped windows are display-only.** Their active window is resolved separately (`tou._skipped_period`) and never reaches `tou.phase`, the chart's bank tuple or `current_hold`. One sentence per reason (`schedule_skip_sentence()`, joined by `schedule_skip_text()`): Status (lowest priority, Home only, while the high-cost period is under way) "active — TOU high-cost period skipped (ends …): heating setpoint left unchanged" / "its condition is off"; Activity `tou_schedule_window_active` with `skipped: [{schedule_id, reason, entity}]` ("TOU high-cost period skipped"). The event is keyed on (covering HIGH schedules, applied), so a window that starts applying mid-window is recorded again.

**Acting on a change at once.** The 5-minute bank check only opens a bank it already knows about, so each enable entity has a state listener (`tou._async_condition_changed`). On a state change (attributes ignored) it re-resolves; a bank now in its lead window is written (`tou.async_apply_bank`), unless it is the same bank and the thermostat already holds it; a bank in force (any occupancy), or an Away/Vacation widening, whose OWN schedule is now skipped is ended by the regular classification pass (`_reapply_classification_after_tou_change`, shared with the #1405 bank end); an Away/Vacation high-cost period that starts applying mid-window is widened by the same pass. Another schedule's entity changing, or a re-resolve that lands in a lead-window gap, writes nothing (the regular cycle decides, as before). Schedules change only through a reload, which re-subscribes.

**Logging.** INFO `TOU schedule skipped: schedule=… reason=… entity=… state=…` and WARNING `TOU schedule condition unreadable … the schedule still applies (fails open)`, each once per change of the skipped/failed-open set; INFO `TOU schedule enable entity changed` on each listener event.

## Pre-conditions

1. `now` passed to `is_schedule_active_at()`/`resolve_active_schedules()`/`resolve_tou_phase()` must be a `dt_util`-local-aware `datetime` — these functions do plain wall-clock arithmetic (`.hour`, `.minute`, `.weekday()`) and have no way to detect a naive or UTC-unconverted timestamp.
2. `resolve_tou_phase()` requires `current_indoor_temp` (from `coordinator.readings.indoor_temp()`) and `hvac_mode` (`classification.hvac_mode`) — both `None`/`"off"` short-circuit to `TOUPhase.NONE` immediately.

## Post-conditions

1. `resolve_active_schedules()` always returns a `ScheduleResolution` — `cost_tag=None` (implicit "normal") when no schedule covers `now`; the schedule's own `cost_tag` (first-listed wins on overlap) otherwise.
2. `resolve_tou_phase()` always returns a `TOUPhaseResolution`. Its `target`/`mode`/`schedule_id`/`schedule_start`/`precondition_start` fields are populated whenever a qualifying upcoming `cost_tag="high"` schedule was found within the lookahead (`_LOOKAHEAD = 240 minutes`, matching the maximum possible lead time), **regardless of `phase`** — `phase` only answers "should automation act right now." A chart-rendering caller needs the full window shape for future timestamps that aren't "now," not just the current instant's act-or-not answer (see `tests/test_scheduler.py::test_window_fields_populated_even_when_phase_is_none`).
3. When `apply_tou_precondition()` runs, `_override_confirm_pending` is `False`, and `decide_scheduled_band_gate()` returns `PROCEED` (see [Status Card](#status-card) for the full gate), the thermostat is commanded to `target` in `mode` (via `_set_temperature_for_mode(classification, target_override=target)`) and a `tou_precondition_applied` event fires (deduped on `(schedule_id, mode, round(target, 2))`, same shape as `comfort_band_applied`'s dedup). When the gate instead returns `DEFER_OCCUPANCY`, `_set_temperature_for_mode()`'s own Issue #85 safety net redirects to setback (`handle_occupancy_away()`/`handle_occupancy_vacation()`) — `target` is **not** commanded in that case, and the event is suppressed (see the Occupancy row in [Error Conditions](#error-conditions)).

## Invariants

1. **No second band-computation engine.** `compute_target_band_schedule()` remains the single source of truth for the chart Target Band; TOU pre-conditioning's chart representation is an additive override parameter (`tou_precondition_window`) on that same function, applied after whichever branch computed the base band — never a parallel implementation.
2. **The Issue #85 occupancy safety net always applies.** `apply_tou_precondition()` routes exclusively through `_set_temperature_for_mode()`, never `_set_temperature()` directly — away/vacation redirects to setback regardless of an active pre-conditioning window, and the `tou_precondition_applied` event is suppressed in that case so it never misrepresents what was actually commanded.
3. **TOU and weather-trend pre-cool stay architecturally separate.** `resolve_tou_phase()`/`apply_tou_precondition()` never call or are called by `resolve_pre_cool_modifier()`/`compute_pre_cool_target()`/`_schedule_pre_condition()` — two independently-gated reasons to pre-cool/pre-heat, not one mechanism serving two purposes.
4. **The lead-time formula has exactly one implementation.** `thermal_lead_time.compute_lead_minutes_from_rate()` is the sole implementation of `delta_t / rate * 60 * safety, clamped, with a fallback` — used by this feature, `automation.py::_schedule_pre_condition()`, `ode_ceiling_guard.py`, and `briefing.py::_derive_warm_day_events()`. Each caller keeps its own bounds/safety-multiplier/fallback constants (these genuinely differ per use); only the shape is shared.
5. **A not-yet-confirmed override is checked separately from `decide_scheduled_band_gate()`, before it.** The gate's `manual_override_active` input is `_manual_override_active`, which only becomes `True` once CA's ~10-minute confirm window (`DEFAULT_OVERRIDE_CONFIRM_SECONDS`) elapses; during that window `_override_confirm_pending=True` while `_manual_override_active` is still `False`, so the gate alone cannot see it. `apply_tou_precondition()` checks `_override_confirm_pending` explicitly, first, before calling the gate at all — mirroring `apply_classification()`'s own separate check at the same two flags (`automation.py:2423`/`2458`), since TOU pre-conditioning runs every 30-minute cycle (unlike `handle_bedtime()`/`handle_morning_wakeup()`/`handle_pre_cool()`, which fire once daily at a fixed time and don't carry this same-cycle race window in practice).
6. **The normal comfort-band setpoint sanity check is exempted for exactly one call site, not weakened generally.** `_set_temperature()`'s `SETPOINT INCONSISTENCY` check (cool-mode target below `comfort_heat`, or heat-mode target above `comfort_cool` — a real bug signal for ordinary comfort-band writes) would otherwise false-positive on TOU's own intentional design: banking a cool-mode target down to a sleep-window `sleep_heat` value below `comfort_heat` is not a bug, it's the feature working as designed. `_set_temperature_for_mode()`/`_set_temperature()` gained a `skip_setpoint_sanity_check: bool = False` parameter; only `apply_tou_precondition()`'s call passes `True`. Every other existing caller (`_apply_comfort_band()` and all its other call sites) keeps the check fully active — this is a single-call-site exemption, not a relaxed bound (see `tests/test_tou_precondition.py::test_normal_comfort_band_write_below_comfort_heat_still_flags_incident` for the non-regression proof).

## Midnight & Day-of-Week Resolution

`compute_target_band_schedule()` (`target_band.py`) already solves midnight wraparound for a single wake/sleep pair via `h_n = h + 24 if (night_owl and h < wake_h) else h`. This idiom alone is **insufficient** once day-of-week is added: shifting the hour by +24 silently attributes the post-midnight portion of a window to *whatever calendar day `now` actually is* — wrong for a schedule like "Friday 11pm–1am" evaluated at 12:30am Saturday, where the post-midnight portion is still Friday's schedule.

`is_schedule_active_at()` (`scheduler.py:139`) instead tests two explicit calendar days when `end_h <= start_h` (spans midnight):

```
today = weekday(now)
yesterday = weekday(now - 1 day)
active = (today in schedule.days and start_h <= h < 24)
      or (yesterday in schedule.days and 0 <= h < end_h)
```

All hour comparisons use local wall-clock `now.hour + now.minute/60.0` — civil time, matching `compute_target_band_schedule()`'s own convention, not the UTC-delta elapsed-duration convention `forecast_source.interpolate_outdoor()` uses for a different class of problem (schedule boundaries are civil-time definitions, not elapsed durations).

`_parse_hhmm()` accepts both `"HH:MM"` and `"HH:MM:SS"` (HA's `TimeSelector` returns the latter) — any seconds component is ignored.

## Pre-heat and pre-cool limits (Issue #1984)

**Occupant view.** Comfort range 21–24 °C, a 17:00 high-cost period, "Pre-heat no higher than 22 °C" on that schedule: the house is pre-heated to 22 °C instead of 24 °C, the pre-heat starts later (the lead time is sized for the smaller rise), and Status, the plan, the chart's Target line, Next Automation and the assistant all say 22 °C. A limit at or below the heating temperature in force at the period start means no pre-heat for that schedule. Cooling is the mirror ("Pre-cool no lower than").

**Where.** `scheduler.py`, one helper per step: `schedule_limit(schedule, mode)` (the limit for the day's direction), `cap_bank_target(target, mode, limit)` (heat: `min`, cool: `max`), `bank_skipped_by_limit(target, mode, edge)` (the capped target is not past the setpoint in force at the period start).

- **Home / Guest** (`resolve_tou_phase`): the bank target (the comfort ceiling on a heating day, the floor on a cooling day, the sleep edges when the period starts in the sleep window) is capped; the skip test compares with the heating (cooling) temperature in force at the period start. The lead time is computed for the capped target.
- **Away / Vacation** (`resolve_tou_away_vacation_phase`): the limit is first snapped to the thermostat's step in the direction that never passes it (down for heat, up for cool, `snap_to_step`), then the quantized pre-heat target is capped; the skip test compares with the Away / Vacation edge. The widening of the edge during the period is unchanged (it is not a pre-heat). The limit is part of `split_key`, so a changed limit reopens a frozen window.
- **Skipped.** The resolver returns `TOUPhase.NONE` with `target` and `precondition_start` `None` but the schedule identity, `limited=True` and `limit_f` kept (Away / Vacation also keeps `expansion_f` / `window_end`, so the period's widening still happens). Every consumer treats a `None` target as "no bank" (`tou.bank_window` returns `None`: no chart band, no prediction bank).
- **Reporting.** `TOUPhaseResolution.limited` / `limit_f`; `current_hold_payload()` carries `limited`; the coordinator logs INFO "TOU bank limited …" / "TOU bank skipped …" and records `tou_bank_limited` (`schedule_id`, `mode`, `limit_f`, `target`, `skipped`, `start`) once per bank (`tou._note_limit`). describe_zone has `preheat_limited_to` / `precool_limited_to` while a limited bank holds.
- **Warnings.** The schedule editor warns (warn, then save on the second submit) when "Pre-heat no higher than" is at or below the Comfort heating temperature (`tou_preheat_limit_low`) or "Pre-cool no lower than" at or above the Comfort cooling temperature (`tou_precool_limit_high`) (`scheduler.schedule_limit_warnings`); check_setup re-runs the same check on each saved schedule.
- **Units.** Stored °F, shown in the zone's unit; a value shown and submitted unchanged keeps the stored °F exactly (no drift), a blank removes the key.

Tests: `tests/test_tou_preheat_limit_1984.py`, `tests_ha/test_tou_preheat_limit_1984.py`, `tests_ha/test_tou_bank_surfaces_1404.py::test_a_schedule_limit_holds_the_pre_cool_short_and_every_surface_says_so`. Signed scenarios: `tou_home_heat_preheat_limit_1984`, `tou_home_heat_preheat_limit_at_floor_no_bank_1984`, `tou_home_cool_precool_limit_1984`.

## During the period (Issue #1984 part B)

**Occupant view.** Comfort range 20–24 °C on a heating day, a 17:00–20:00 high-cost period whose schedule says "During the period: Lower", "Lower by 2.2 °C": from 17:00 heating is set to 17.8 °C, and at 20:00 it goes back to 20 °C on time. Status says "TOU high-cost period active until 20:00 — heating lowered to 17.8 °C", the plan and Next Automation name both changes, and the chart's Target band dips for those hours. On a cooling day the cooling setpoint is raised by the same amount. Normal (the default) keeps the comfort range as before.

**Where.**
- `scheduler.peak_at(schedules, at)`: the period in force at `at` (the first HIGH schedule active then, after the applies-to / enable-entity filter), as `engine_inputs.TouPeak` (`during`, `schedule_id`, `start`, `end`, `lower_by_f`); `TOU_PEAK_NONE` when none or when the winner is Normal. `peak_windows` / `peak_edges` give the coming windows and their edges (empty when no schedule is Lower or Off).
- `comfort_band.apply_tou_peak(band, peak, day_mode, occupancy_mode, config)`: Lower at home (Home / Guest), heat or cool day (Off: the held edges, below). Heat: `floor = max(floor - lower_by, safety_limits(config).low_f)` (never raised); cool: `ceiling = min(ceiling + lower_by, safety_limits(config).high_f)`. The safety limits fall back to the Vacation temperatures, never Away. Context `tou_peak_lower`, reason `reason_tou_peak_lower`. `select_comfort_band(..., tou_peak=)` applies it after the #899 widening and before `clamp_band_to_safety`, so every reader (thresholds, current hold, bedtime / wake-up bands, chart, Status) sees the same band. Away / Vacation are unchanged (the period's Away widening already applies).
- **Facts.** `EngineFacts.tou_peak` (the coordinator's `tou.peak_at(now)`); `resolve_active_band` applies the peak only while `TouPeak.covers(now)`.
- **On time.** `tou._arm_edge` arms one timer at the next period edge (24 h horizon) after each schedule resolve; it re-resolves and re-applies the band (`tou.async_check_period`). The 5-minute TOU tick runs the same check as a backstop (`tou._async_edge_backstop`), and an enable-entity change re-checks at once. A check writes only when the band in force differs from the last applied one (dedup key), so the #1405 bank-end timer and the edge timer never double-write.
- **Surfaces.** Status `status.auto.tou_high_cost_lower`; current hold label `status.hold.band_tou_peak`; plan steps `setpoint_change.tou_peak_heat_start` / `_heat_end` / `_cool_start` / `_cool_end` (Next Automation `tou_peak_start.heat|cool`, `tou_peak_end.heat|cool`); chart target band per hour (`compute_target_band_schedule(tou_peaks=)`); describe_zone `features.time_of_use_period` (`during`, `until`, `heating_to` / `cooling_to`); Settings tab TOU table columns "During the period" and "Lower by".
- **Promise.** P7 (comfort kept) does not judge a reading while a Lower period lowers the band (`Reading.tou_peak_adjusted`, like the fireplace hold).
- **Coming home during the period** (`on_arrival`). `peak_arrival.PeakArrival` remembers whether the house is empty and the last arrival (Away / Vacation ending; saved in the zone state under `peak_arrival`). While a schedule says Go to comfort and that arrival fell inside its period in force, `tou.peak_at` and `tou.peak_windows` read the period as none, so the band, plan, chart, briefing, forecast and Status all follow; Status is `status.auto.tou_high_cost_arrival`. Leaving again keeps those temperatures until the away setback applies, then the schedule's choice is back. While away, the plan and forecast assume nobody comes home. With overlapping schedules each follows its own choice.
- **A manual change** during the period is handled by the usual override rules; when it ends the band in force (the period band while the period lasts) returns.

**Off (Issue #1984 part C).** Occupant view: the same 17:00–20:00 period set to "During the period: Off", lowest safe temperature 16 °C: from 17:00 the thermostat is set to heat at 16 °C, so heating stays off while the house coasts down and the thermostat itself heats if it gets there (even with Wi-Fi or Home Assistant down). At 20:00 heating goes back to 20 °C on time. Status says "TOU high-cost period active — heating off down to 16 °C"; the Activity log records once per period when the room reaches it ("High-cost period: the room reached the lowest safe temperature, 16 °C; the thermostat heats from here"), with no notification.
- **The hold.** #1985's shared mechanism: `safety_hold.peak_off_hold(day_mode)` = `SafetyHold(heat=True)` on a heating day, `SafetyHold(cool=True)` on a cooling day, reason `HOLD_PEAK_OFF` (only the day's own edge, so the active family stays the day's). `comfort_band.tou_peak_off_hold(floor, ceiling, peak, ...)` returns it only when `held_edges` with `safety_limits(config)` actually moves an edge outward, so Off never heats or cools more than the band it replaces. With no safe temperatures set, the Vacation temperatures are the limits (never the Away ones).
- **Where it applies.** `select_comfort_band(..., tou_peak=)` derives it from the peak and merges it with any other hold (band context `tou_peak_off`, reason `reason_tou_peak_off`; a merged "When away" Off hold keeps `safety_hold`). The engine's `_peak_off_hold(at, occupancy)` feeds `safety_hold_now` / `planned_safety_hold` for the readers that pass only a hold. Any occupancy: while away it changes the band only when the safe temperature is further out than the widened Away edge (#899) — plan outcome 6.
- **On time.** The part B edge timer and backstop, with Off counted like Lower (`TOU_PEAK_BAND_CONTEXTS`). The edge timer also runs the Away / Vacation bank's end (#899) when its own timer, due at the same instant, was cancelled by the re-resolve, so the bank never runs on into the period.
- **Surfaces.** Status `status.auto.tou_high_cost_off`; hold sentence `status.hold.peak_off_heat` / `_cool` (`safety_hold_sentence_msg`); plan steps `setpoint_change.tou_peak_off_heat_start` / `_cool_start` (Next Automation `tou_peak_off_start.heat|cool`; the end step is Lower's); chart via `apply_tou_peak`; describe_zone `time_of_use_period.during = "off"`; Activity `tou_peak_floor_reached` (`tou._note_floor_reached`, from the 5-minute check, within 0.5 °F of the held edge).

Tests: `tests/test_tou_peak_1984b.py`. Signed scenarios: `tou_home_heat_period_lower_restores_on_time_1984`, `tou_home_period_lower_manual_change_returns_to_period_band_1984`.

## Banking Target Resolution

Direction follows the day's own anticipated HVAC need — mirroring the original request (pre-*cool* before a high-cost window on a cooling day, pre-*heat* before one on a heating day), not an arbitrary/opposite choice:

| `hvac_mode` | Banks toward | Resolved via | Driven by rate |
|---|---|---|---|
| `"cool"` | comfort-band **floor** | `resolve_comfort_heat(comfort_heat_raw, sleep_heat, in_sleep_window)` (`nat_vent_gate.py`) | `thermal_model["k_active_cool"]` |
| `"heat"` | comfort-band **ceiling** | `resolve_comfort_cool(comfort_cool_raw, sleep_cool, in_sleep_window)` (`nat_vent_gate.py`, added for this feature — symmetric counterpart to the pre-existing `resolve_comfort_heat()`) | `thermal_model["k_active_heat"]` |
| anything else (`"off"`, etc.) | — | `TOUPhase.NONE`, no direction to bank | — |

`in_sleep_window` is evaluated at `schedule_start` (the schedule's own start instant, via `schedule_times.py::_in_sleep_window()`), not at "now" — the banking target itself never depends on the current time-of-day, only on whether the *destination* window is inside the sleep schedule. **This means the target is never a new number** — it is always exactly whichever value `resolve_comfort_heat()`/`resolve_comfort_cool()` would already return for that moment, or, since Issue #1984, the schedule's own pre-heat / pre-cool limit when that is closer ([Pre-heat and pre-cool limits](#pre-heat-and-pre-cool-limits-issue-1984)); confirmed decision: "match sleep_heat/sleep_cool when overlapping the sleep window" rather than always using the plain comfort value.

## Bank opens on a 5-minute check (Issue #1230 R6 cards, X7)

The time the plan shows for the bank (`precondition_start`: the Next 24 hours "pre-cool/pre-heat" step, the Next Automation card) is the time the thermostat is told. The coordinator's 30-minute cycle used to be the only caller of `tou.async_apply_bank()`, so a window that opened between cycles (e.g. 14:24) was acted on at the next one (14:30, or up to 30 minutes late): the house was not banked when the peak arrived and the plan said a time the thermostat did not honour. `_async_five_minute_check()` (every 5 minutes, zone-scoped, suppressed during startup coalescing) now returns immediately unless the cached resolution says banking has not started and `now` is inside `[precondition_start, schedule_start)`; then it re-resolves (`tou.resolve()`) and calls `tou.async_apply_bank()`. It never re-applies the classification, so only the bank setpoint is written (no comfort write first). Rounding: the bank opens within five minutes AFTER the shown start. Once banking is active the 5-minute check leaves it alone while `tou._holds_bank()` says the thermostat already holds the bank target in the bank's mode (single setpoint; a range-only device's edge for the bank mode; a device that reports neither: our last accepted bank write in this window, `tou._bank_written`), and re-banks only when it does not (e.g. a briefing, a setpoint re-assert or a dashboard Resume left the comfort edge on mid-bank), so a healthy bank is not re-sent every five minutes (Issue #1395). Pinned by `r6b_tou_bank_lead_follows_primary__v4` / `_heat__v4` and `tests/test_control_feed_r6_cards.py`.

**One write per cycle while the bank is open (Issues #1393/#1395).** Occupant view: while pre-cooling or pre-heating for a peak the thermostat is told the bank setpoint once per check, not the comfort setpoint and then the bank setpoint in the same second. The coordinator passes `tou_bank_owns_setpoint = tou.bank_owns_setpoint()` (true for any `PRECONDITIONING` resolution: Home/Guest bank or the Away/Vacation split-delta bank) to `apply_classification()`; `AutomationEngine._tou_bank_skips_band_write()` then skips the band write on both the `PROCEED` and the `DEFER_OCCUPANCY` branch, unless something would make the band pass pause or hold the thermostat (the gate from `_tou_gate_ignoring_occupancy()` is not `PROCEED` because of an override, pause, nat-vent or WHF hold; a settled-open sensor; a blower session): then the band pass keeps its own behaviour. `apply_tou_precondition()` / `apply_tou_away_vacation_precondition()` cancel the 5-minute classification revisit their write would otherwise schedule (no bank re-send loop). **A heat-only thermostat that holds the bank in `auto` (Issue #2151):** the 5-minute check and the bank-end write ask `tou._holds_bank()`, which accepts the bank's mode or `AutomationEngine.live_mode_aligned_via_setpoint()` (the #1756 rule: heat requested, heat-only thermostat with a schedule `auto`, reporting the setpoint Climate Advisor sent). Before, a Netatmo-like thermostat was never seen as holding the bank: the bank was re-sent every five minutes, and the comfort band was not written at the period's start but at the next 30-minute cycle. **A thermostat that refuses (Issue #2170):** after `HVAC_CMD_REFUSED_MANY` (3) refusals in a row the 5-minute check waits until `HVAC_CMD_REFUSED_RETRY_S` (30 minutes) after the last one (`AutomationEngine.refusals_say_wait()`); the 30-minute cycle still tries, and the first accepted command ends the wait.

## Coast Phase — Confirmed, Not Assumed

Before any pre-conditioning "stop" logic was written, a prerequisite test (`tests/test_tou_precondition.py::TestApplyComfortBandEdgeOnlyIntervention`) confirmed directly against production code: `_apply_comfort_band()` issues **one** `set_temperature` service call per cycle, with the day's active edge value — identical regardless of whether indoor sits at that edge already or far from it (banked at the opposite edge). (Issue #1066: since nearest-edge arming the edge value is the selector's nearer edge rather than always the day's plain edge; the command is still a single threshold write per cycle. See the Consequence paragraph below.) This is a **threshold** command, not a proactive drive-to-target: a real thermostat in `cool` mode with `temperature=76°F` stays off while indoor is below 76°F; it does not actively heat back up to reach it.

Consequence (updated by Issue #1066, nearest-edge arming): while a precondition window is active the comfort-edge selector defers entirely (`AutomationEngine.set_tou_precondition_window()`, pushed by the coordinator and sticky across the lead-time recomputation gaps described below; it lapses on its own at the schedule's `start`), and the plain band write is pinned to the bank direction, so heat and cool never alternate during a bank. Once the schedule's own `start` arrives, `resolve_tou_phase()` reports `TOUPhase.NONE`, `apply_tou_precondition()` stops being called and the selector resumes on the next reading or cycle. The selector then arms the nearer comfort edge, **not** necessarily the day's plain edge: a house banked at the comfort-band floor (cool bank) is inside the heat margin, so heat is armed at the floor (idle while indoor stays at or above it) and the selector flips to cool once indoor rises to `comfort_cool - margin`; the mirror applies to a heat bank at the ceiling. A bank overshoot past the target (AC stops about half a degree below the floor, one-degree sensor resolution) is handled by the **settling guard** (Issue #1073, closes #1071): because the cool bank just ran, the heat switch is HELD (`comfort_switch_held`) while the house is no more than `comfort_deadband_{day_type}_f` (hot/cold 5 F, others 2 F) past the floor, **and this covers the margin zone too**: the first reading after the bank is often 68-70, inside the 2 F heat arming margin and not yet under the floor, and that reading does not arm heat either (a later reading of 67 stays in cool as well). The hold lasts until `comfort_family_recency_window_min` (120 min) lapses or the house goes deeper than the tolerance past the floor, which heats at once. This replaces the earlier "accepted comfort-wins cost / bank-target inset" language: no bank-target inset is needed and TOU target values stay "never a new number". The mirror (heat bank, overshoot above the ceiling) is the same code path. See [comfort-edge-selection-spec.md](comfort-edge-selection-spec.md) (TOU bank-end example, R2). No dedicated "coast" state exists; the behavior falls out of the selector's threshold commands.

"Comfort always wins" (confirmed decision, not a design choice requiring code): if the banked thermal mass runs out before the scheduled window ends, `_apply_comfort_band()`'s normal edge-threshold command is exactly what corrects it — the same mechanism that corrects a comfort breach on any other day. No new escalation path exists.

## Away/Vacation Extension (Issue #899)

**Inside the 15-minute away grace (Issue #1433):** the Away bank is not written while the away timer is still running (`_away_setback_pending`); it is sent when the timer expires, like the setback itself. Vacation has no grace and is never delayed. See [Occupancy Dispatch](occupancy-dispatch-spec.md).

Everything above (Banking Target Resolution, Coast Phase) describes `resolve_tou_phase()`,
which powers TOU pre-conditioning for **Home/Guest only**. Away/Vacation was unconditionally
suppressed until Issue #899 — `apply_classification()`'s `DEFER_OCCUPANCY` branch means
Away/Vacation never even reaches `select_comfort_band()`'s comfort-branch logic, so banking
toward `comfort_heat`/`comfort_cool` the way Home/Guest does would be actively wrong even if
it were reachable (nobody needs comfort in an empty home, and Away's/Vacation's setback band
is 16°F/22°F wide by default — far wider than Home's 6°F comfort band, so "bank to the far
edge" would waste far more energy than it saves).

**The algorithm is deliberately different, not just "the same thing gated on occupancy":**
`scheduler.resolve_tou_away_vacation_phase()` predicts how many degrees the house will
passively drift during the upcoming window (`required_delta = abs(k_passive * (indoor -
outdoor)) * window_hours` — the same passive-envelope-decay formula already used by the
nat-vent floor-imminence guard, deliberately NOT `k_active_cool`/`k_active_heat`, which
describes the HVAC's own power while running, not how far the house drifts while it's idle),
caps that at `const.TOU_SETBACK_PRECOND_MAX_DELTA_F` (default 6.0°F — also the fallback value
used when `k_passive` isn't confidently known yet, so the feature degrades gracefully rather
than going inert), and splits the capped amount in half: half becomes precool/preheat depth
below/above the away/vacation setback edge (commanded directly by
`AutomationEngine.apply_tou_away_vacation_precondition()`, bypassing the Issue #85 occupancy
safety net that would otherwise redirect the command back to the plain setback — this call
site already IS the occupancy-aware path), half becomes a temporary widening of that same
edge for the window's duration (`select_comfort_band()`'s new `tou_expansion_f` parameter,
default `0.0`/no-op for home/guest; since Issue #1080 the read-only readers pass it too, see below).

**Worked example** (the reporting user's own numbers from Issue #892): away setpoint 76°F,
~6°F predicted drift over a 4.4hr window → precool to 73°F before the window starts, ceiling
widens to 79°F for the window's duration — the house drifts 73°F→79°F without the AC running
during the expensive period. Symmetric for a heating day (preheat above the setback floor,
floor lowers for the window).

**Whole steps, frozen per window (Issue #1410, decision C23).** The split above is not used raw: `quantize_split_delta()` snaps the precool/preheat target and the widened edge to the thermostat's own step in its unit (`own_write_echo.resolve_step(target_temp_step, temp_unit)`: 1 °F / 0.5 °C when none is advertised), and `expansion_f` is the snapped widened edge minus the setback edge; the lead time uses the snapped depth. The coordinator freezes the first resolution inside `[precondition_start, window_end)` (`tou._away_frozen`) and passes it back as `frozen`; while its `split_key` (schedule, window, mode, occupancy, setback edge, step, unit) matches, the target, widening and `precondition_start` are reused rather than re-derived from the live indoor reading. It is dropped at the period end, on an occupancy or schedule/setback/step change; not persisted, so the first cycle after a restart re-derives it once. So the empty house is told, e.g., cool 77 for the whole bank and cool 83 for the whole period, not 77.3875 then 82.6125 creeping cycle to cycle. Home/Guest (`resolve_tou_phase()`) is unchanged. See [08 Computation Reference](08-COMPUTATION-REFERENCE.md).

**The precise stop-at-window-start guard.** `apply_classification()` unconditionally
re-commands the plain away/vacation setback edge every cycle (Issue #505) — left unaddressed,
this would both (a) let an in-progress precool/preheat keep running up to 30 minutes into the
expensive window before the next cycle corrects it, and (b) immediately overwrite the
intentionally-widened edge with the plain one the moment the window starts. Fixed two ways:
`tou._sync_away()` arms a precise `async_call_later`
timer for the exact instant the window begins (`tou._fire_away_start()`), which simply
invokes the existing `handle_occupancy_away()`/`handle_occupancy_vacation()` early — the same
command path the regular cycle already uses, not a second way to write a setpoint; and
`_apply_occupancy_away_vacation_decision()` reads a live `_tou_av_expansion_f` attribute
(pushed by the coordinator every cycle) so ANY invocation — the timer, or a regular cycle
that happens to land inside an active window — picks up the currently-widened edge. The same
call site logs, once per window, whether the precool/preheat target was actually reached
before the window started (INFO) or the window began early and the precondition was cut short
(WARNING, naming TOU as the reason) — see `docs/08-COMPUTATION-REFERENCE.md`'s Observability
Requirements.

**Occupancy change inside a bank window (Issue #1409).** The change writes the new occupancy's bank target once instead of its band then the bank five minutes later (which could short-cycle the AC or furnace); the bank's gates apply, and when the new bank would defer the band is written as before. See [08 Computation Reference](08-COMPUTATION-REFERENCE.md).

**Home/Guest bank end (Issue #1405).** The Home/Guest bank gets the same precise timer at the window start (`tou._arm_home_end` / `tou._fire_home_end`): if the thermostat still holds the bank, the regular cycle's `apply_classification()` pass runs at that instant (the band write the next 30-minute cycle used to make, up to 30 minutes late). The write normally keeps the bank's mode: right after a cool bank the comfort-edge settling guard holds cool, so it is cool at the ceiling (cool 76 F, the AC stops); after a heat bank heat at the floor (heat 68 F, the furnace stops). This holds on a thermostat that reports no `hvac_action` too, because every accepted bank write is a 'ran' record for its side even when the mode does not change (Issue #1416). A deferred or replaced bank is left alone; the timer is cancelled on an occupancy change, when the phase stops being a Home/Guest bank, and on unload, and the first cycle after a restart re-arms it. See [08 Computation Reference](08-COMPUTATION-REFERENCE.md).

**Observability**: a `tou_precondition_cycle_summary` event fires at window-end, diffing the
existing `hvac_runtime_minutes`/fan-runtime counters across the window's active span — did the
split-delta prediction actually hold (`hvac_ran_during_window: false`), or did the AC/heat
still have to run mid-window?

**Chart coverage**: the existing `tou.bank_window()` (used by both the chart
band builder and the ODE prediction curve) is unaffected — it reads the same
`precondition_start`/`schedule_start`/`target`/`mode` fields `TOUPhaseResolution` already
carries, which `resolve_tou_away_vacation_phase()` populates identically. The precool/preheat
leg is therefore automatically chart-covered; the widened-band leg during the window itself is
not currently reflected on the chart (a scoped gap, not an oversight — tracked for a future
pass rather than expanding this issue's surface further). The *read-only* surfaces — the status
API's `ca_target_heat/cool`, incident payload bands and manual-override matching — do include the
widening since Issue #1080: they all resolve the band through `comfort_band.resolve_active_band()`
(via `AutomationEngine._resolved_comfort_band()`), which passes the engine's
`_tou_av_expansion_f` into `select_comfort_band()`.

## Lead-Time Computation

`thermal_lead_time.compute_lead_minutes_from_rate(delta_t, rate, *, min_minutes, max_minutes, safety_multiplier, fallback_minutes, start_temp=None, target_temp=None, outdoor_temp=None, k_passive=None, cooling=..., confidence=None, house_stepper=None, outdoor_at=None, ...)` (`thermal_lead_time.py:21`) — the one shared implementation of a formula independently duplicated 3 times before this feature existed:

| Caller | `min`/`max` | `safety_multiplier` | `fallback_minutes` |
|---|---|---|---|
| `scheduler.py::resolve_tou_phase()` | 30 / 240 | 1.3 | configurable, default 45 (`default_tou_lead_minutes` config key, Issue #797; falls back to `_TOU_LEAD_MIN_FALLBACK`=45.0 if the key is absent from an older config entry) |
| ~~`automation.py::_schedule_pre_condition()` (adaptive pre-heat)~~ removed in Issue #1371 (a stub nothing read; its five options-page settings were removed in #1377) | n/a | n/a | n/a |
| `ode_ceiling_guard.py` (ceiling-guard escalation) | `_LEAD_MIN_FLOOR`/`_LEAD_MIN_CEIL` (30/240) | `_LEAD_MIN_LOOKAHEAD_MULTIPLIER` (1.3) | `_CEILING_PRECOOL_FALLBACK_MIN` (120) |
| `scheduler.py::resolve_tou_away_vacation_phase()` | 30 / 240 | 1.3 | as `resolve_tou_phase()` |
| `nat_vent_plan.py::compute_nat_vent_plan()` (pre-cool start, display) | 30 / 240 | 1.3 | `const.CEILING_PRECOOL_FALLBACK_MIN` (120) |
| ~~`briefing.py::_derive_warm_day_events()`~~ no longer computes a lead: it reads the cached nat-vent plan (its standalone fallback calls `compute_nat_vent_plan()` with no rates, so the plain lead) | — | — | — |

**Leak-aware (Issue #1517).** The four live callers (`resolve_tou_phase()`, `resolve_tou_away_vacation_phase()`, `ode_ceiling_guard.decide_ode_ceiling_guard()`, plus `nat_vent_plan.compute_nat_vent_plan()`) also pass `start_temp`, `target_temp`, `outdoor_temp`, `k_passive` and `cooling`; the function then returns the closed-form time for the house to reach the target while leaking toward the outdoor temperature, times 1.15 instead of 1.3 (unreachable target: the 240 ceiling). Without `k_passive` or an outdoor value it is the plain formula. It is also the plain formula unless the caller's `confidence_k_passive` is `medium`/`high` (`confidence=` argument; the same gate as the away/vacation depth, applied to the stepper below too). The scheduler functions take `outdoor_at(when)` (the coordinator's forecast at the schedule start, else the current reading). Formula and rationale: [08 §5b](08-COMPUTATION-REFERENCE.md).

**House-model lead (Issue #1517, 2026-11-11).** `resolve_tou_phase()` and `resolve_tou_away_vacation_phase()` also take an optional engine-neutral `house_stepper` (a `prediction_engines.HouseStepper`, supplied by the coordinator from `control_stepper`; `None` on a v3 zone or while the primary is still learning). With it and `outdoor_at`, `compute_lead_minutes_from_rate()` takes the lead from `thermal_lead_time.stepper_lead_minutes_before()` (the primary's own house model, thermal mass and sun included, equipment fully on, ending at the schedule start; 1.15 safety factor, `[30, 240]` clamp) instead of the leak-aware formula; if it cannot be computed the leak-aware / plain formula applies. See [08 §5b](08-COMPUTATION-REFERENCE.md). On a Radiator / underfloor primary (0.9.140) the heating bank's lead also steps the emitter (starts earlier for the warm-up, from the warm emitter that holds the room, never longer than the left-on reach): [predictor-emitter-spec](predictor-emitter-spec.md#phase-4a-shipped-09140).

**Radiator / underfloor primary (Issue #1775, 0.9.140 and 0.9.142).** When the stepper carries the emitter fields the lead steps the emitter (run + coast minutes, [08 §5b](08-COMPUTATION-REFERENCE.md)); it is not a scheduler change, the same `[30, 240]` clamp and 1.15 factor apply. The bedtime setback of such a zone also starts early (`RadiatorStop.maybe_stop_heating_early`, on the 5-minute check `_async_five_minute_check` that already opens a bank on time; at most 90 minutes, only when the room would still hold the comfort floor until bedtime): see [predictor-emitter-spec](predictor-emitter-spec.md#phase-4b-shipped-09142). A TOU high-cost period start is not moved earlier by it.

**Out of reach (owner decision 2026-11-11).** The 240-minute ceiling stays: pre-conditioning longer than 4 hours is beyond any realistic time-of-use scenario. Both TOU callers pass `warn_label`, so a target not reached within 240 minutes even without the safety margin logs one warning (`thermal_lead_time.OUT_OF_REACH_WARN_INTERVAL_S`, 6 h, per label/mode/target); a lead capped only by the margin is reachable and not logged. The ceiling guard and the nat-vent plan do not warn.

`resolve_tou_phase()`'s own lookahead window (`_LOOKAHEAD = timedelta(minutes=240)`, matching `_TOU_LEAD_MIN_CEIL`) bounds how far ahead `_next_start_within()` searches for a qualifying schedule — a schedule starting further than 4 hours away is not yet "found" (and its window fields stay unpopulated) until a later 30-minute cycle brings it within range. This is intentional, not a gap: the longest possible computed lead time is 240 minutes, so nothing further out could ever need pre-conditioning yet.

## Chart Coverage

`compute_target_band_schedule()` gained one new optional parameter: `tou_precondition_window: tuple[datetime, datetime, float, str] | None` — `(window_start, window_end, target, mode)`. Applied **after** whichever of the 5 existing branches computed the base `lower`/`upper` for a timestamp:

```python
if tou_precondition_window is not None:
    window_start, window_end, target, mode = tou_precondition_window
    if window_start <= ts < window_end:
        if mode == "cool":
            lower = target
        elif mode == "heat":
            upper = target
```

`tou.bank_window()` builds this tuple from the cached `tou.phase` (`(precondition_start, schedule_start, target, mode)`), returning `None` when no upcoming `high` schedule was resolved. Both call sites that build the chart Target Band and the ODE prediction curve (`get_chart_data()`'s own `compute_target_band_schedule()` call, and `_build_predicted_indoor_future()`'s internal one when it isn't handed a pre-computed `band_schedule`) always receive the same tuple, so they can never disagree — the mandatory Chart Coverage rule (`CLAUDE.md`).

**The band the chart draws (Issue #1404).** The `lower = target` / `upper = target` override above is the band SCHEDULE (prediction, chart_log, comfort score, v4 plan) and is unchanged. What the chart draws (`get_chart_data()`'s `target_band`, `predicted_setpoint`, `defense_lines`) is `coordinator.chart.display_band()`: each bank hour is the hold the thermostat is told (`current_hold.tou_bank_band`: pre-cool ceiling = target, pre-heat floor = target), the band Status, the briefing and `ca_target_heat/cool` quote. An Away cool bank to 77 °F in a 60–80 °F band was drawn 77–80 (heat defense line at 77) and is now 60–77.

**Resolution timing**: `tou.resolve()` (pure, no HVAC writes) runs *before* the ODE-prediction executor call in `_async_update_data_impl()` (and again before the equivalent call in the briefing-generation path), so both consumers see the current cycle's fresh resolution rather than the previous cycle's stale one. Acting on a `PRECONDITIONING` result (`tou.async_apply_bank()`, which calls `automation_engine.apply_tou_precondition()`) happens later in the same cycle, after `apply_classification()` — so the pre-conditioning setpoint is the final word for the thermostat that cycle, not the day's normal comfort-band edge.

### Unified "Target" chart line supersedes a separate TOU-window annotation

An earlier design direction for surfacing TOU on the chart considered a dashed vertical-line
annotation marking the schedule's start/end (reusing the existing `caAnnotations` plugin).
That direction was superseded: instead, one bold, solid "Target" line renders the actual
system target at any point in time regardless of source — plain comfort-band operation, TOU
banking, or nat-vent thermostatic cycling — and the level shift itself is the visual signal
that TOU pre-conditioning (or nat-vent cycling) is active. No separate annotation is needed;
see the "Unified Target Line" section below for the full three-tier derivation.

## Unified Target Line (Issue #786 follow-up, Phase 3)

The dashboard chart's Target line answers "what is the system actually targeting right now"
— distinct from the shaded Target Band (the comfort *range*), this is the single value the
thermostat is being driven toward. It has a historical (past) half and a forward (future)
half, both built entirely from data already resolved elsewhere in this cycle — no new
resolution logic anywhere in this chain.

### Historical half — `chart_data.extract_historical_effective_target()`

Per persisted `chart_log` cycle, in priority order:

1. The real `setpoint` field (compressor-commanded — read from the live thermostat's
   `temperature` attribute at write time, genuinely source-agnostic since it doesn't
   care *why* the thermostat is set there).
2. Else `nat_vent_target` (Phase 3a) when `nat_vent_active` was true that cycle — the real
   thermostatic value the WHF fan was cycling around
   (`nat_vent_cycling.compute_nat_vent_target()`, see below), not a band-edge approximation.
3. Else `None` — genuinely undefined (thermostat off, no nat-vent).

All 4 `chart_log.append()` call sites (the 30-min poll plus the 3 event-driven sites —
`classification_change`/`override`/`hvac_action_change`) now populate both `setpoint` and
`nat_vent_target` every cycle (`coordinator.chart.setpoint()` /
`coordinator.target_band.nat_vent_target_now()`), closing the gap where the 3 event-driven sites
previously always wrote `setpoint=None`.

### Forward half — `chart_data.compute_effective_target_forward()`

Per future forecast-hour timestamp, in priority order:

1. **TOU banking target** — while the timestamp falls inside the resolved
   `[precondition_start, schedule_start)` window (`tou.bank_window()`,
   the same tuple the Target Band's own TOU override branch above already consumes).
2. **Nat-vent thermostatic cycling target** — while `predicted_activity[].fan_active` says
   nat-vent is predicted active for that timestamp (since Issue #1436: inside one of the operation
   timeline's nat-vent sessions, `timeline_surfaces.strip_spans`; the regime walk only without a timeline). Fed through the same shared
   `nat_vent_cycling.compute_nat_vent_target()` helper as the historical half and the live
   decision path, using *that timestamp's own* `target_band.lower`/`.upper` (already
   sleep/wake/TOU-ramp-aware) as the day/sleep floor-and-ceiling inputs. Degrades
   gracefully to tier 3 (never crashes, never fabricates an out-of-band value) whenever
   the walk's inputs are incomplete.
3. **Plain active comfort-band edge** — `target_band.lower` for `hvac_mode_by_ts[ts] ==
   "heat"`, `.upper` for `"cool"`, `None` otherwise. `hvac_mode_by_ts` is per-timestamp
   (Issue #802), not one static mode for the whole forecast, so a day the forecast
   classifies differently from today, or an hour a ceiling-guard escalation (see below)
   overrides mid-day, picks the correct edge instead of a stale whole-forecast value.
   Same derivation `chart_data.derive_predicted_setpoint()` used before this fix; now only the
   fallback tier instead of the whole answer.

**`predicted_activity` is a genuine forward walk of the real production decision
functions, not an approximation (Issue #802).** The original implementation computed
`fan_active` from a standalone temperature-inequality heuristic (`outdoor < indoor and
outdoor < band_upper + delta and indoor > band_upper`) recomputed independently every
hour with no session memory — self-defeating against nat-vent's own predicted cooling
effect (the moment indoor cooled to `band_upper`, the intended outcome of running
nat-vent, the heuristic read that as a reason to stop). `chart_data.walk_forward_regime()`
replaces it by forward-walking the SAME pure, differentially-validated functions the
live engine uses, fed per-hour predicted indoor/outdoor data instead of live sensor
readings:

- **Outer gate — which days are nat-vent-eligible**: `_compute_day_hvac_modes()`
  (extracted from `_build_predicted_indoor_future()`'s existing per-day forecast-high
  classification, today's entry overridden by the live classification) decides
  `heat`/`cool`/`off` per calendar day. Only `off` days walk nat-vent at all.
- **Inner walk — hour by hour on an `off` day**: `nat_vent_gate.decide_nat_vent_gate()`
  (entry) / `nat_vent_exit.decide_nat_vent_exit()` (the real exit chain — as of Issue
  #959, 5 reasons: `MANUAL_OVERRIDE_CONFLICT`, `COMFORT_FLOOR`, `AWAY_CEILING`,
  `OUTDOOR_RISE`, `CEILING_THRESHOLD`; the chain previously also included a
  `PROACTIVE_FLOOR` predictive-exit reason, deleted in Issue #959) resolve
  `session_active` for that hour first. **This is a real behavioral change to the
  scheduler's forecast/day-ahead output, not just a code cleanup**: `PROACTIVE_FLOOR`
  used to end walked-forward nat-vent sessions early (before an indoor/outdoor
  crossing) whenever the forecast walk predicted an imminent comfort-floor crossing;
  with it removed, the forward walk now keeps `session_active=True` for longer on
  nights it previously ended early, so the predicted indoor curve and chart Target
  Band for those hours will differ from pre-#959 output — this matches the real
  engine's post-#959 behavior of holding closer to the cycling target overnight
  instead of settling at the bare comfort floor.
- **Mid-day escalation — `ode_ceiling_guard.decide_ode_ceiling_guard()`**: using that
  same hour's just-resolved `session_active` as its `natural_vent_active` input (its
  `DORMANT` outcome specifically depends on it — the coupling is load-bearing, not
  incidental), checked only on `off`-classified days. On `ESCALATE`, the rest of that
  calendar day switches to the HVAC-cool tier — an `off`-classified day predicted to
  breach `comfort_cool` mid-day (the same condition that would make the live engine
  override its own "off" mode early) now correctly shows the switch on the chart instead
  of continuing to show a nat-vent-regime prediction past the point production would have
  abandoned it.

Zero new threshold math anywhere in this walk — composition of three pre-existing pure
functions plus the day-mode lookup. All temperature inputs are raw (internal Fahrenheit),
matching how these functions are used elsewhere (e.g.
`status.next_automation_action()`'s own nat-vent-start prediction, Issue #528) — Issue
#802 also fixed a latent double-conversion bug in this exact code path, where the display-
unit-converted `_conv_band` was fed into `chart_data.compute_effective_target_forward()` and then
the whole result was converted a second time.

### `nat_vent_target` DRY consolidation

`(comfort_heat + comfort_cool) / 2` by day, `sleep_heat + hysteresis` overnight — previously
duplicated independently in `natural_ventilation.py`'s live `natural_vent.nat_vent_temperature_check()` decision
path, `nat_vent_cycling.decide_nat_vent_cycling()`'s pure reimplementation, and (found during
this consolidation, not previously tracked) `coordinator.target_band.nat_vent_cycling_band()`'s
dashboard-status helper. Consolidated into one shared
`nat_vent_cycling.compute_nat_vent_target()`, mirroring how Issue #786 consolidated the
3x-duplicated lead-time formula into `thermal_lead_time.py`. All three pre-existing call
sites, plus `coordinator.target_band.nat_vent_target_now()` (the chart line's own per-cycle read), now
call the one shared function.

### Frontend

`frontend/index.html` renders one dataset, `'Target'` — `borderWidth: 4`, solid (not
dashed), amber/gold (`CHART_COLORS.target`), distinctly bolder than every other line on the
chart. Built via the same historical/future merge pattern already established for
`mergedPredIndoor`: `chartData.effective_target_history` (past, `x <= now`) concatenated with
`chartData.effective_target_forecast` (future, `x > now`), sorted by timestamp. This retires
the old thin `defense_lines`-based "Heat Setpoint"/"Cool Setpoint" overlay — a second,
always-both-band-edges rendering of the same shaded Target Band with no independent
information — which the code's own prior comment already flagged as superseded
("kept for backward-compat (no longer drives display)"). The backend `defense_lines` field
and `chart_data.compute_defense_lines()` function are unchanged (other tests pin their contract); only
the frontend's use of them for rendering was removed. The `overlay-setpoint` checkbox
(relabeled "Target") now toggles the new line instead.

**Genuine gaps are shown as gaps, never bridged (Issue #800).** When none of the three tiers
above resolve a value for an hour (HVAC off, nat-vent not predicted, no TOU window), the
backend correctly returns `target: None` for that timestamp. The frontend keeps that `null`
point IN the merged series rather than filtering it out, and the `Target` dataset sets
`spanGaps: false` explicitly — so Chart.js breaks the line across that stretch instead of
drawing a straight connector between the nearest real points on either side of it. Filtering
nulls out (the original Phase 3c implementation) was a real bug: when the two real points
bracketing a dropped stretch happened to be numerically equal (e.g. the same flat daytime
value before and after an overnight off-mode gap), the connector rendered as a misleadingly
flat line implying a target that was never actually computed or enforced. Verified by
reproducing `compute_target_band_schedule()` + `chart_data.compute_effective_target_forward()` locally
against real production config values — the underlying per-hour derivation already varies
correctly whenever a tier applies (confirmed: nat-vent tier steps from the daytime midpoint to
`sleep_heat + hysteresis` exactly at the sleep-window boundary); the bug was purely in how the
frontend handled the `None` case, not in the tier logic itself.

## Status Card

`status.automation_status()` gained a branch (positioned after the grace-active check, before the occupancy-mode fallbacks — a schedule is a mechanism *reason*, the one card this belongs on per the Status Card Ontology): when `tou.phase.phase == TOUPhase.PRECONDITIONING`, returns (Issue #1404) the shared hold sentence, e.g. `"pre-cooling to 68°F until the 4:15 PM high-cost period, then back to the comfort band 68–76°F"` (`coordinator.target_band.current_hold()`, see [08 Computation Reference](08-COMPUTATION-REFERENCE.md) "What every surface quotes during a bank"); a bank something defers is not claimed. Before #1404 it returned `"pre-cooling — TOU high-cost period (ends H:MM AM)"` or `"pre-heating — ..."` (still the fallback when the hold cannot be resolved), using the same compact "short label — duration (ends HH:MM)" convention `status._grace_remaining()` established for the Fan (WHF) card. A higher-priority mechanism reason (grace period, door/window pause, nat-vent) still wins if simultaneously true — the Status card shows only one reason at a time.

This is display precedence, not behavioral precedence, and the two are governed by separate code paths: `status.automation_status()`'s branch order decides only what text appears on the Status card; it never touches the thermostat. Before Fix 1 (Issue #786), that made this section misleading by omission — its wording read as if the Status card's reason-ordering also decided which mechanism actually controlled the HVAC command, but `apply_tou_precondition()` at the time only checked door/window state and could still write a TOU setpoint underneath an active manual override or nat-vent session, silently contradicting whatever the card displayed.

As of Fix 1, `apply_tou_precondition()` calls the same shared `decide_scheduled_band_gate()` used by `handle_bedtime()`/`handle_morning_wakeup()`/`handle_pre_cool()`, and defers (issues no HVAC command at all) when the gate returns `DEFER_OVERRIDE`, `DEFER_PAUSED`, or `DEFER_NAT_VENT` — see [Error Conditions](#error-conditions). So the override/paused/nat-vent precedence described above now holds at both layers: what the Status card *displays* and what the thermostat actually *does* agree for these three cases. This isn't by construction or coincidence — `status.automation_status()` and `apply_tou_precondition()` are two independent call sites that each consult the same underlying engine state (`_manual_override_active`, `_paused_by_door`, `natural_vent.active`/`fan_owner.owns_hvac()`); they simply now agree because both read the same ground truth rather than one of them approximating it. `tools/simulations/pending/issue_786_tou_precondition_defers_to_manual_override.json` is the golden-track scenario proving the behavioral (write-suppression) side of this — it asserts zero `tou_precondition_applied` events and that the thermostat holds the user's override rather than the banking target while a manual override is active.

No new API field was needed: `ATTR_AUTOMATION_STATUS` already flows `status.automation_status()`'s return value into `coordinator.data` and from there into `api.py`'s status response — modifying the shared function was sufficient.

## Error Conditions

| Condition | Handling |
|---|---|
| `days=[]` submitted in the config-flow edit form | Form-level error (`errors["days"] = "schedule_days_required"`), not persisted — the resolver itself also never treats an empty list as a wildcard (`is_schedule_active_at()` returns `False` unconditionally for `days=()`) |
| A schedule window falls entirely inside a DST-skipped local hour | `is_schedule_active_at()`/`resolve_tou_phase()` do plain wall-clock arithmetic on whatever `datetime` they're given — they cannot detect a "nonexistent" local instant. Avoiding construction of one in the first place is `dt_util`'s responsibility upstream; these functions are only guaranteed not to raise (see `tests/test_scheduler.py::test_dst_spring_forward_nonexistent_hour_does_not_crash`) |
| A confirmed manual override, a paused door/window, or an active nat-vent/WHF session during a pre-conditioning window | `apply_tou_precondition()` skips (no HVAC command, no `tou_precondition_applied` event, INFO log) — as of Issue #786 Fix 1, this routes through the same shared `decide_scheduled_band_gate()` call `handle_bedtime()`/`handle_morning_wakeup()`/`handle_pre_cool()` already use, deferring on `DEFER_OVERRIDE`/`DEFER_PAUSED`/`DEFER_NAT_VENT`. The door/window case still deliberately does **not** trigger a second, duplicate pause-for-door-window notification flow; `apply_classification()`'s own `_apply_comfort_band()` call earlier in the same cycle already owns that. Previously (pre-Fix 1) this row covered only the door/window case via a bespoke check that never looked at override or nat-vent state — see [Status Card](#status-card) for the full before/after |
| An override is detected but not yet confirmed (`_override_confirm_pending=True`, within CA's ~10-minute confirm window) during a pre-conditioning window | `apply_tou_precondition()` skips (no HVAC command, no event, INFO log) — checked separately, before `decide_scheduled_band_gate()`, since `_manual_override_active` is still `False` during this window and the gate alone cannot see it. See [Invariants](#invariants) item 5. Empirically confirmed: `tests/test_tou_precondition.py::test_skips_when_override_confirm_pending` |
| Occupancy is away/vacation during a pre-conditioning window | `_set_temperature_for_mode()`'s Issue #85 safety net redirects to setback; `apply_tou_precondition()` suppresses the `tou_precondition_applied` event in this case (it would otherwise misrepresent what was actually commanded) |
| A schedule's enable entity is missing, unknown or unavailable (Issue #1565) | Fails open: the schedule applies, WARNING once per change, entity-health card "the schedule still applies" |
| A stored schedule has a field this build does not know / lacks a required field (Issues #1558/#1565) | Unknown field ignored (DEBUG); a record missing a required field is skipped with a WARNING. The update cycle no longer fails |
| A 6th schedule reaches `resolve_active_schedules()`/`resolve_tou_phase()` (should be unreachable — config-flow enforces the cap) | The resolver functions accept an arbitrary-length list without truncating — the cap is exclusively a config-flow concern, kept out of the resolver by design |

## Golden Scenario Coverage

Issues #1558/#1565 (pending, real coordinator and engine): `tou_cool_only_schedule_heat_day_no_preheat_1558`, its twin `tou_heat_only_schedule_heat_day_preheats_1558`, `tou_schedule_enable_entity_off_no_bank_1565`, `tou_schedule_enable_entity_off_mid_bank_ends_now_1565` (the listener writes the band at the moment the entity turns off) and `tou_schedule_enable_entity_missing_fails_open_1565`.


`tools/simulations/pending/issue_786_tou_precondition_banks_then_coasts.json` (not yet promoted to `golden/` — awaiting David's review per the project's Golden Simulation Test Policy) exercises the full stack via `use_coordinator: true`: a `cost_tag="high"` schedule 16:15–21:00, asserting (a) the plain comfort band holds before the lead window opens, (b) `tou_precondition_applied` fires with the correct target/mode once the default 45-minute fallback lead window opens (Issue #797 — configurable via `default_tou_lead_minutes`, was a fixed 120 minutes), and (c) the plain comfort band is re-armed the instant the schedule's own start time is reached — direct end-to-end proof of the [Coast Phase](#coast-phase--confirmed-not-assumed) finding. Verified to actually fail (not vacuously pass) when the feature's action call site is disabled, per the project's Three-Exercise Protocol.

Required a small, purely-additive harness change (`tools/sim_harness/run_production.py`'s `"classification"` event handler now also calls `tou.resolve()`/`tou.async_apply_bank()` when a real coordinator is present — mirroring the exact production sequence) and two new `outcomes.py` additions (a `tou_precondition_applied` → `None` mapping, handled only via a new `check_assertion` custom type, exactly the precedent `comfort_band_applied` already established — see `outcomes.py` for the full §8 justification).

## Code Reference

- [`Schedule`, `resolve_active_schedules()`, `resolve_tou_phase()`, `is_schedule_active_at()`](../custom_components/climate_advisor/scheduler.py) — the whole module
- [`compute_lead_minutes_from_rate()`](../custom_components/climate_advisor/thermal_lead_time.py#L21)
- [`resolve_comfort_cool()`](../custom_components/climate_advisor/nat_vent_gate.py) — cool-side counterpart to `resolve_comfort_heat()`
- [`tou.resolve()`, `tou.async_apply_bank()`, `tou.bank_window()`](../custom_components/climate_advisor/time_of_use_live.py)
- [`apply_tou_precondition()`](../custom_components/climate_advisor/automation.py#L7502)
- [`async_step_scheduler()`, `async_step_scheduler_edit()`](../custom_components/climate_advisor/config_flow.py#L1543)
