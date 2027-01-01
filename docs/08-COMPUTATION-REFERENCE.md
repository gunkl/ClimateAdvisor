<!-- Nav: ← [Learning Engine Design](05-LEARNING-ENGINE-DESIGN.md) -->

# Climate Advisor — Computation Reference

This document is the authoritative reference for every formula, threshold, and decision table used by Climate Advisor to automate HVAC control. It covers day classification, trend analysis, temperature setpoints, occupancy logic, window management, the economizer, fan control, door/window pausing, grace periods, and all configurable defaults.

For structural context — how these computations fit into the coordinator, automation engine, and classifier modules — see [`docs/02-ARCHITECTURE-REFERENCE.md`](02-ARCHITECTURE-REFERENCE.md).

### Temperature Units

- All internal thresholds and calculations use **Fahrenheit as the canonical unit** (e.g., `THRESHOLD_HOT = 85`, `comfort_heat = 70`).
- The `temp_unit` config key controls the display unit (`fahrenheit` or `celsius`, default: `fahrenheit`).
- Temperatures received from Home Assistant (weather entity forecast highs/lows, indoor/outdoor sensor readings) are **automatically converted to °F** before any classification, trend, or setpoint calculation.
- Temperatures sent to Home Assistant (thermostat setpoints via `climate.set_temperature`) are **converted back to the user's chosen unit** before the service call.
- Briefings and log messages display temperatures in the user's chosen unit.

The automation logic table and all threshold constants in this document are expressed in °F. The unit conversion layer is transparent to all downstream logic — automation behavior is identical regardless of which display unit the user has selected.

---

## Anchors
| Question | Short answer | → Full answer |
|---|---|---|
| What does Climate Advisor do when a thermostat reports whole degrees but its device has a finer temperature sensor (Issue #1230 R1b)? | On the `climate_fallback` source only, `resolve_indoor_temp_with_provenance(companion=...)` uses that companion as the primary indoor reading once it is consistent (within 1 F of the thermostat) and latched as finer (a fractional reading seen while the thermostat is whole-degree); otherwise it keeps the thermostat's value. Option `thermostat_companion_sensor` `auto` (default) / `off`. | [Bug D — thermostat companion sensor](08-COMPUTATION-REFERENCE.md#bug-d--thermostat-companion-sensor-issue-1230-r1b) |
| What happens when the thermostat reads several degrees high after the furnace trips its high limit (Issue #1676)? | A 2.5 °F jump within 5 min of a reading, within 10 min of heating, starts a recalibration episode: WARNING, a Repairs notice (deleted after 7 days without a trip, so the next trip shows again; Fix step: fixed / ignore until it comes back / ignore forever, Issue #1880), the room read from the sleep or dedicated sensor until the reading is back within 1 °F for 5 min (max 60 min), learning paused. Option `thermostat_recalibration_guard`. | [Bug E — thermostat recalibration](08-COMPUTATION-REFERENCE.md#bug-e--thermostat-recalibration-after-a-furnace-high-limit-trip-issue-1676) |
| Which log line says Climate Advisor switched the sensor it reads the room temperature from (thermostat, its finer sensor, dedicated or sleep sensor)? | One INFO line per real switch per zone: `Zone "<title>": room temperature now from "<name>" (<id>, <role>, <°F>) instead of "<name>" (<id>, <role>, <°F>): <reason>`, plus an `indoor_source_changed` Activity row (Issue #1230 R1c, 0.9.3). Silent during startup coalescing; one `room temperature using ...` line after it. Owner: `sensor_health_live._note_indoor_source()`; the resolver logs DEBUG only. | [Bug C — Indoor source changes](08-COMPUTATION-REFERENCE.md#bug-c--sleep-window-bedroom-sensor-override-issue-895) |
| Which log line says Climate Advisor switched the humidity source a Status chart line reads (room, bedroom, outdoor)? | One INFO line per real change per role per zone: `Zone "<title>": <room\|bedroom\|outdoor> humidity now from <new> instead of <old>: <reason>`, each source written `"<friendly name>" (<id>, <kind>, <RH>%)` or `no humidity source`, plus a `humidity_source_changed` Activity row (Issue #1455, 0.9.11). Reasons: `the chosen sensor is unavailable`, `back to your chosen sensor`, `no humidity sensor found on the device`, `weather service (no outdoor humidity sensor)`, `humidity sensor found on the device`. Silent during startup coalescing and on repeats; one `<role> humidity using ...` line after it. Same writer as the room-temperature line (`sensor_health_live._announce_source()`). Chart only: no Repairs card. | [Chart Log Spec](chart-log-spec.md#humidity-source-changes-issue-1455) |
| What dew point does Climate Advisor carry for decisions, and what makes it unknown (Issue #1690)? | `EngineFacts.indoor_dew_point_f` / `outdoor_dew_point_f` (+ the source used): the chart's humidity source paired with the same device's temperature (read as the temperature readers read it), Magnus (`feels_like.dew_point_f`), median of 15 min of 5-min samples. Unknown on no source, stale (indoor 120 min, outdoor 6 h), non-% unit, no same-device temperature (indoor; outdoor falls back to the weather entity's dew point, else its temperature + humidity, Issue #1709), thermostat recalibrating, or a reconnect glitch (0 % / 32 °F, a lone 0 % RH). Sleep window: bedroom, else the room. Read by the humid-air guard on fan starts (Issue #1691). | [Dew-point facts](08-COMPUTATION-REFERENCE.md#dew-point-facts-issue-1690) |
| Why did the fan not start on a humid night (Issue #1691)? | The humid-air guard: outdoor dew point at or above `humid_air_guard_ceiling_f` (65 °F), or at least 55 °F and 2 °F above the house's (1 °F hysteresis). Every fan start asks it (5 nat-vent start profiles incl. soft start, economizer, cycling-on, whole-house-fan min-runtime); the Next Automation prediction does not. One `nat_vent_humid_skip` row per humid spell, INFO `Fan start skipped: humid outdoor air ...`, a Status line on the outdoor card. | [Humid-air guard on fan starts](08-COMPUTATION-REFERENCE.md#humid-air-guard-on-fan-starts-issue-1691) |
| Why are the windows kept closed and the fan off while my air-quality or pollen sensor says so (Issue #1867)? | The optional per-zone `outdoor_air_block_entity` (binary_sensor, input_boolean or switch). Only the state `on` blocks (`fan_limits.outdoor_air_blocked`); unset, off, unavailable, unknown or a missing entity is today's behaviour. While on: guard 0 of `decide_nat_vent_start_veto` (`outdoor_air`), the economizer, the cycling-on and the whole-house-fan min-runtime starts are refused; the windows gate clears `windows_recommended`; the Next Action card says keep / close the windows for the outdoor air; Climate Advisor's own nat-vent, economizer or whole-house-fan cycle is stopped (`fan_limits.stop_fan_for_outdoor_air`), an occupant's fan never. | [Outdoor air not suitable](08-COMPUTATION-REFERENCE.md#outdoor-air-not-suitable-issue-1867) |
| Where does a Status tab sensor card's temperature come from (Issue #1870)? | The status API's `indoor_sensors_now` (`api.live_readings_view`: each sensor read now by `chart.indoor_sensors`, the chart rows' own parse / plausibility / stale rules, in the display unit), refreshed on every status poll (once a minute); the card's tooltip is the read time (`indoor_sensors_now_at`). Which sensors are shown comes from `indoor_sensors_meta` (`V4Live.sensors_meta`, as the chart names them), so it does not depend on the chart. Each thermostat has a card; the zone's other indoor sensors are a short line on it, shown only when the reading differs from the thermostat's at one decimal; the bedroom sensor is a line on the Room steering card, or on the thermostat card when the zone has no Room steering card. Only a sensor with no reading now shows the chart's last point (`actual_indoor_sensors`), with its logged time. "The weather service says" is `weather_service_now`, the forecast for this hour (a chart row's `pred_outdoor`), read now. | [REST API: status](rest-api.md#get-endpoints) |
| With `hvac_fan_restrict_mode` Heat only, why did the blower run (or not) right after cooling (Issue #1693)? | The "cooled within the last 2 h" clause holds only while the house is humid: indoor dew point at or above `HVAC_FAN_RESTRICT_DP_F` (55 °F), released at `HVAC_FAN_RESTRICT_DP_RELEASE_F` (54 °F), latch `hvac_fan_restrict_humid` in `humidity_facts.LATCH_SPECS` (5-minute tick, read from `EngineFacts`). Unknown indoor dew point = the 2 h rule as before. "Currently in cool mode", `both` (default), the whole-house fan and the Cool only ("heated within 2 h") restriction ignore humidity. INFO `Feature suppressed: HVAC fan not activated — ... humid indoors (indoor_dew_point_f=X)` or `HVAC fan restriction lifted: ... dry indoors`. | [hvac_fan_restrict_mode](08-COMPUTATION-REFERENCE.md#hvac_fan_restrict_mode--heatcoolboth-restriction-issue-835) |
| Can the outdoor sensor's reconnect value (0 % / 32 °F) reach an outdoor temperature decision (Issue #1689)? | No: `readings.read_outdoor_sensor` rejects it (`paired_glitch`: 0 % same-device humidity with exactly 32.0 °F, or a first reading of exactly 32.0 °F within 30 s after `unavailable` / `unknown`) as `implausible`; the weather service answers until the sensor's next reading or the 5-minute refresh. Any other first reading is used at once. | [Dew-point facts](08-COMPUTATION-REFERENCE.md#dew-point-facts-issue-1690) |
| What temperature thresholds map to each day type? | HOT ≥ 85°F, WARM ≥ 75°F, MILD ≥ 60°F, COOL ≥ 45°F, COLD < 45°F; all thresholds are °F constants in `const.py`. | [§1. Day Classification](08-COMPUTATION-REFERENCE.md#1-day-classification) |
| How is the setback modifier computed and what values can it take? | `avg_delta = ((tomorrow_high − today_high) + (tomorrow_low − today_low)) / 2`; modifier ranges from −3.0 (strong warming) to +3.0 (significant cold front); stable trend → 0. | [§3. Setback Modifier](08-COMPUTATION-REFERENCE.md#3-setback-modifier) |
| What temperature is held at bedtime, and does anything learned change it? | Sleep Heating (`sleep_heat`, default 64°F) / Sleep Cooling (`sleep_cool`, default 72°F), kept within the safe temperatures. Nothing learned changes it; thermostat, chart and briefing read the same value (Issue #2058). | [§5a. Bedtime Temperature](08-COMPUTATION-REFERENCE.md#5a-bedtime-temperature) |
| When does nat-vent continue past bedtime instead of stopping, and what stops it afterward? | Bedtime no longer makes its own outdoor-vs-sleep_cool comparison (removed in Issue #498). It defers entirely — leaving the fan alone AND (Issue #764) leaving an active economizer session alone — whenever `decide_scheduled_band_gate()` returns `DEFER_NAT_VENT` (nat-vent active or WHF owns HVAC), emitting `nat_vent_bedtime_continue`. `outdoor_temp`/`sleep_cool` on that event are informational payload only, not a comparison. Through the sleep window the fan cycles on/off around `sleep_heat + hysteresis` (`natural_vent.nat_vent_temperature_check()`; on a sleep band narrower than that, which setup warns about, the target sits above `sleep_cool`: expected, owner ruling 2026-11-10, and logged once a night as caused by the narrow gap, plus a start-up WARNING per narrow or inverted band, Issue #1514); the session itself only ends via the Priority 2 comfort-floor exit (`indoor ≤ sleep_heat − hysteresis`, event `nat_vent_comfort_floor_exit`) — the old Priority 0 `nat_vent_sleep_ceiling_reached` exit was removed in Issue #371. | [§5a nat-vent continuation gate](08-COMPUTATION-REFERENCE.md#5a-bedtime-temperature) · [Exit Hierarchy](08-COMPUTATION-REFERENCE.md#exit-hierarchy) |
| When and how does CA pre-cool the home overnight? | Mid-night trigger, always inside the sleep window (nat-vent close + 30 min when that is asleep, else wake − 4 h, never before bedtime; Issue #1371), held against the 30-minute cycle until wake, eligible on a warming trend OR when tomorrow is independently forecast hot (`resolve_pre_cool_modifier()`, Issue #558), judged on the day the night wakes into, kept through the midnight reset and re-checked at fire time on the fresh forecast (`resolve_pre_cool_modifier_for_night()`, Issue #1378); target = `sleep_cool + modifier` floored at `sleep_heat + hysteresis` (`compute_pre_cool_target()`, single source of truth for all 5 call sites). AC suppressed if nat-vent already reached target. Morning guard emits `pre_cool_overshoot` if indoor < `comfort_heat` at wake-up. | [§5a-i. Overnight Pre-Cool Phase](08-COMPUTATION-REFERENCE.md#5a-i-overnight-pre-cool-phase-issue-258-trigger-broadened-in-558) |
| How does the physics ODE predict future indoor temperature? | `T(t+dt) = T_outdoor + (T − T_outdoor) × exp(k_p × dt) + (Q/k_p) × (exp(k_p × dt) − 1)`, where Q switches between k_active_heat, k_active_cool, and 0 per schedule period. | [§5c. Predicted Temperature Graph — Physics Path](08-COMPUTATION-REFERENCE.md#5c-predicted-temperature-graph--physics-path) |
| What is the dynamic target band and how does occupancy mode change it? | `compute_target_band_schedule()` returns `[{ts, lower, upper}]` per forecast hour; away = setback today only, vacation = deep setback all days, home/guest = comfort with sleep/wake ramps. | [§5d. Dynamic Target Band](08-COMPUTATION-REFERENCE.md#5d-dynamic-target-band--compute_target_band_schedule) |
| How does comfort score accumulate and what triggers a suggestion? | `comfort_score = 1 − (total_violation_minutes / (days_recorded × 1440))`; a violation minute is indoor outside the **target band in effect** (sleep/away setbacks are not violations, Issue #1107; during a time-of-use bank a minute counts only outside BOTH the hold (what the thermostat is told) and the schedule band, Issue #1407 decision C22; static `comfort_heat`/`comfort_cool` fallback until a band is resolved) **by more than the thermostat's own swing** (Issue #1258: not counted while it is no more than the learned swing past the edge and the thermostat is in the matching mode; 1.5 F default, 0.5 F floor, 2.5 F cap; Off/opposite mode counts as before); no suggestion is made from it (Issue #1652 removed the `comfort_violations` suggestion). | [§Metric Definitions — Comfort Score](05-LEARNING-ENGINE-DESIGN.md#comfort-score-comfort_score) |
| When does the ODE ceiling guard fire on a warm day and what activates AC? | The guard scans the predicted indoor curve on every 30-min cycle and sets HVAC to cool at the **guard ceiling** (`comfort_cool`, or `comfort_cool + 2 F` with Prefer savings on, Issue #1093) when a breach of that ceiling is predicted within the lead time (or 120-min fallback). It is **dormant only when all 3 hold**: outdoor <= indoor AND nat-vent is actually running AND indoor still <= ceiling. So it also fires when indoor already exceeds the ceiling (even if outdoor < indoor) or when nat-vent is not running — clearing nat-vent on escalation. Guard skips when no calibrated model or occupancy is away/vacation. | [§6c. Warm-Day ODE Ceiling Guard](08-COMPUTATION-REFERENCE.md#6c-warm-day-ode-ceiling-guard-issue-136-passive-safety-backstop--issue-249) |
| How does MILD day window scheduling change when the ODE is available (Fix C, Issue #147)? | Before Fix C: MILD days used hardcoded `time(10, 0)` open / `time(17, 0)` close. After Fix C: constants `MILD_WINDOW_OPEN_HOUR = 10` and `MILD_WINDOW_CLOSE_HOUR = 17` are fallbacks; when the ODE is available, `nat_vent_cutoff` drives the close time — the same dynamic logic as warm days. | [§6d. MILD Day Dynamic Window Close Time](08-COMPUTATION-REFERENCE.md#6d-mild-day-dynamic-window-close-time-fix-c-issue-147) |
| Why did the briefing say "hold the heat in" while Next Automation said "outdoor stops helping," for different times, on the same warm day (Issue #847)? | Two compounding bugs: the briefing froze `nat_vent_cutoff`/`nat_vent_cutoff_reason` at generation time with no staleness trigger for either field, while Next Automation recomputed both live every cycle; and the reason→sentence mapping was two independently-written inline branches (MILD had none at all). #847 unified both onto a shared `describe_nat_vent_cutoff_reason()` helper, added the missing staleness trigger, and added the live sanity check #430 had asked for. | [§6d. Issue #847 update](08-COMPUTATION-REFERENCE.md#6d-mild-day-dynamic-window-close-time-fix-c-issue-147) · [§7. Reason wording for the close time](08-COMPUTATION-REFERENCE.md#7-window-recommendations) |
| What invariant must the briefing send (`_async_plan_day_for_briefing()`) maintain when replacing `day_record.record`? | It must copy all accumulated counters (`hvac_runtime_minutes`, `comfort_violations_minutes`, etc.) from the existing same-day record before constructing the new one. Creating a fresh `DailyRecord` unconditionally resets all counters to zero (Issue #176 bug). | [DailyRecord Persistence Invariant](08-COMPUTATION-REFERENCE.md#dailyrecord-persistence-invariant-issue-176) |
| Why must `_async_thermostat_changed()` check all three command-pending flags, not just `_hvac_command_pending`? | Automation sequences (e.g., nat vent exit) call `fan_owner.deactivate()` before `_set_hvac_mode()`. The fan command sets `fan_owner.command_pending` but leaves `_hvac_command_pending` False. Checking only `_hvac_command_pending` bypasses the override-detection guard during that window. | [§9b Compound command-pending guard](08-COMPUTATION-REFERENCE.md#compound-command-pending-guard-in-_async_thermostat_changed-issue-205206) |
| Why was a manual mode override not detected on dual-setpoint (`heat_cool`) thermostats? | CA commands `heat_cool` mode but the old code compared the thermostat's `hvac_mode` against `classification.hvac_mode` (e.g., `"cool"`). A user switching from `heat_cool` to `cool` evaluated as equal and was ignored. Fix: compare against `_last_commanded_hvac_mode` first. | [§9b Mode Override Detection — `_last_commanded_hvac_mode`](08-COMPUTATION-REFERENCE.md#mode-override-detection--_last_commanded_hvac_mode-issue-269-bug-c) |
| Why was a manual setpoint change not detected on dual-setpoint (`heat_cool`) thermostats? | In `heat_cool` mode the `temperature` attribute is `None`; only `target_temp_low`/`target_temp_high` are populated. The setpoint override check now reads those attributes when mode is `heat_cool`. | [§9b Dual Setpoint Override Detection](08-COMPUTATION-REFERENCE.md#dual-setpoint-override-detection--heat_cool-mode-issue-269-bug-d) |
| Why does a cloud thermostat reporting Climate Advisor's own setpoint 30-120 s late no longer start a manual override (Issue #1232)? | `AutomationEngine` remembers each `climate.set_temperature` it sends (entity, attribute, value in the thermostat's unit, time, HA Context id) for `OWN_WRITE_ECHO_WINDOW_S` = 180 s; `coordinator._async_thermostat_changed` asks `recognise_own_setpoint_echo()` (pure rule `own_write_echo.decide_setpoint_echo`) and a change matching by Context, else by value after rounding to `target_temp_step` (default 0.5 C / 1 F), is CA's echo, not the occupant. Different value or outside the window is still judged as before; the 30 s guards stay as the backstop. | [§9b Setpoint echo recognition](#setpoint-echo-recognition-by-value-issue-1232) |
| Why is an ecobee showing Climate Advisor's setpoint ~4 min after the write (after the 180 s window and a logged `setpoint_rejected`) not a manual override (Issue #1862)? | The ecobee integration's 180 s cloud-read throttle. Per thermostat the engine keeps its LATEST setpoint call's writes as unanswered (`_unanswered_own_setpoints`, no window); the first setpoint change the thermostat reports, landing on that value, is CA's late echo (`own_write_echo.decide_late_setpoint_echo`); any other value ends the wait (`unanswered_after_change`). A late echo of a rejected write cancels its retry and resets the reject streak. A zone's second thermostat gets the same rule (setpoint, and `SourceRouter.is_late_own_echo` for modes). | [§9b Setpoint echo recognition](#setpoint-echo-recognition-by-value-issue-1232) |
| Why is a thermostat reporting Climate Advisor's setpoint 0.1 C off (18.0 C, then 17.9 C) not a manual override (Issue #1397)? | Once the thermostat has shown CA's write (echo recognised or read-back confirmed), `AutomationEngine._held_own_setpoints` holds it; `coordinator._async_thermostat_changed` asks `holds_own_setpoint()` (pure `own_write_echo.holds_own_setpoint`) and a change within `SETPOINT_HOLD_TOLERANCE_F` = 0.5 F (0.28 C) of it is the thermostat holding CA's setpoint. No window; dropped on CA's next send and once a change is counted as the occupant's. One-step changes (1 F, 0.5 C) are still overrides. | [grace-periods-spec Setpoint hold tolerance](grace-periods-spec.md#setpoint-hold-tolerance-issue-1397) |
| Why do cloud thermostats (Nest, Ecobee) falsely trigger fan overrides after HVAC mode changes? | Cloud polling echoes `fan_mode` attribute changes as delayed side-effects 30–120 s after the command, outside the 30 s `manual_changes.is_recent_hvac_command(30)` window of the `fan_mode` path (the mode path uses 3 s). The `_is_expected_confirmation` flag extends suppression to 120 s for the `fan_mode` path. | [§9b `_is_expected_confirmation`](08-COMPUTATION-REFERENCE.md#_is_expected_confirmation-issue-269-bug-a) |
| What is the comfort-band programming model introduced in Issue #249? | CA programs a floor+ceiling band every 30 min via one `select_comfort_band` decision and one `_apply_comfort_band` actuation; the thermostat's own deadband holds the house inside the band continuously — no more off+supervisor pattern. | [§6e Comfort-Band Programming](08-COMPUTATION-REFERENCE.md#6e-comfort-band-programming-issue-249) |
| What command shape does `_apply_comfort_band` emit per thermostat capability? | One single-setpoint write (Issue #301): `cool` + `set_temperature(ceiling)` or `heat` + `set_temperature(floor)`, family chosen by §6f; no `heat_cool` dual-band write even on dual-capable devices. | [§6e — `_apply_comfort_band` command shapes](08-COMPUTATION-REFERENCE.md#_apply_comfort_band--command-shapes) |
| Which edge (heat or cool) does the thermostat guard when indoor is inside the band, and how fast does it switch (Issue #1066)? | Nearest-edge arming: below floor -> heat and above ceiling -> cool immediately (ignores the 600 s dwell); at or below `floor + m` heat, at or above `ceiling - m` cool (Issue #1541: never the side the day or outdoor drift works against; breaches always switch), strictly between keep the thermostat's actual mode; `m` = fixed 2 F arming margin clamped to one third of band width (Issue #1073: no longer a setting). Since #1073 an against-the-grain switch in the margin zone or a shallow breach (within the `comfort_deadband_{day_type}_f` tolerance) shortly after the opposite side ran is HELD by the settling guard; see [comfort-edge-selection-spec.md](comfort-edge-selection-spec.md). Replaces the #827 day-type-default / against-grain / sustain machinery. | [§6f Comfort-Family Nearest-Edge Arming](08-COMPUTATION-REFERENCE.md#6f-comfort-family-nearest-edge-arming-issue-1066--supersedes-827843858867-settling-guard-issue-1073) |
| What does the `comfort_family_switch` event carry, and where is the mode-change history kept? | Payload `resolved_family`, `reason`, `margin_applied_f`, `indoor_f`, `floor_f`, `ceiling_f`, `breach` (retired: `deadband_applied_f`, `minutes_since_*_ended`). Since #1073 a held switch emits `comfort_switch_held` and every actual mode write emits `thermostat_mode_set`. Every commanded-mode change is also appended to a 200-entry ring buffer (`AutomationEngine.comfort_mode_changes`) that feeds the `control_quality` report and is the one persisted mode-change clock. | [§6f Events and observability](08-COMPUTATION-REFERENCE.md#events-and-observability) |
| What does the thermostat do when nat-vent starts (Issue #249, superseded by #1142)? | Since #1142 (D1/D7, rule 3) no heat or AC runs into an open window: a whole-house fan session turns the thermostat Off (`fan_owner.activate()` -> `fan_owner.suppress_hvac()`), and a blower (`hvac_fan`) session holds it Off once a window has been open past its delay (`natural_vent.apply_nat_vent_hvac_state()`); the occupant's protected change is left alone. The #249 "band stays armed" / #338 AC-assist re-arm is gone. The start row (`sensor_opened`, `result: natural_ventilation`) reports what the thermostat holds in `hvac_mode_set` (Issue #1597), not the old "→band-armed". | [§6e — Nat-vent and economizer with the band armed](08-COMPUTATION-REFERENCE.md#nat-vent-and-economizer-with-the-band-armed) |
| What band does `natural_vent.apply_nat_vent_hvac_state()` arm when nat-vent activates, and how does `aggressive_savings` affect it? | `FAN_MODE_WHOLE_HOUSE`/`DISABLED` → no-op. `FAN_MODE_HVAC` + `aggressive_savings=False` → full band `[comfort_heat, comfort_cool]`. `FAN_MODE_HVAC` + `aggressive_savings=True` → floor-only (heat @ `comfort_heat`, ceiling disarmed — no compressor through open windows). Called at initial activation, paused re-activation, and every 30-min `apply_classification()` cycle. | [§6e — `natural_vent.apply_nat_vent_hvac_state()`](08-COMPUTATION-REFERENCE.md#natural_vent.apply_nat_vent_hvac_state--thermostat-off-while-the-blower-ventilates-fix-338-replaced-by-issue-1142-d7) |
| How does the solar phase offset resolver decide which EWMA to use, and what is the fallback? | By evidence, never by date (Issue #1524): with both learned and the secondary qualified (≥ 3 AC-duty days), `keep × primary + (1 − keep) × secondary`, where the primary's share `keep` halves every 20 new AC-duty days that agree with it (every 5 that are ≥ 1 h away from it) and is restored the same way by new passive windows (the secondary's share halved per 20, or 5 when the window is ≥ 1 h from it). Only complete AC-duty days count, each once. One learned → that one; nothing learned → the default (2 h). | [§5e-viii Two-EWMA Solar Phase Architecture](08-COMPUTATION-REFERENCE.md#5e-viii-solar-phase-offset--two-ewma-architecture-issue-312) |
| What quality gates must a chart_log day pass before the AC duty cycle solar phase method estimates an offset? | Five gates: setpoint_cool field present; setpoint in [68, 80]°F; spread < 1.5°F over 11:00–18:00; ≥ 4 cool entries in 11:00–16:00; at least one 11:00–16:00 entry has indoor > median setpoint. | [§5e-viii AC duty cycle quality filter](08-COMPUTATION-REFERENCE.md#5e-viii-solar-phase-offset--two-ewma-architecture-issue-312) |
| What are the two fan archetypes and how does each affect HVAC mode and fan-stops-on-close behavior? | `FAN_MODE_HVAC` (HVAC blower): band stays armed, HVAC unchanged when fan activates, fan does NOT stop when windows close unless `natural_vent.active=True`. `FAN_MODE_WHOLE_HOUSE` (exhaust fan): HVAC set to off on activation (mode captured in `fan_owner.pre_fan_hvac_mode`), restored on deactivation, fan stops when ALL sensors close even if `natural_vent.active=False`. | [§9 Fan Archetype Behavioral Contract](08-COMPUTATION-REFERENCE.md#fan-archetype-behavioral-contract-issue-277) |
| Why does `_set_hvac_mode("off")` also set `fan_owner.command_time` (Issue #277 Bug A1)? | The `set_fan_mode(auto)` assertion inside `_set_hvac_mode("off")` sets `fan_owner.command_time = dt_util.now()` before the service call, so cloud thermostat echoes of the fan_mode attribute change are suppressed within the `fan.is_recent_command` window instead of triggering a false manual override. | [§9b Race Guard — `_set_hvac_mode("off")` fan_command_time](08-COMPUTATION-REFERENCE.md#_set_hvac_modeoff-fan_command_time-guard-issue-277-bug-a1) |
| How does `_async_thermostat_changed()` prevent a single event from triggering both a setpoint and a fan override (Issue #277 Bug B)? | A local `setpoint_override` flag is initialized to `False` before Block 2 (setpoint detection) and Block 3 (fan_mode detection). If Block 2 fires and sets it `True`, Block 3 is suppressed via `and not setpoint_override`. One event → at most one override type. | [§9b Setpoint/Fan Mutual Exclusion](08-COMPUTATION-REFERENCE.md#setpointfan-override-mutual-exclusion-issue-277-bug-b) |
| What override and grace state is preserved vs discarded on HA restart (Issue #282/#306)? | Both pause state (`_paused_by_door`, `_pre_pause_mode`) and override state (`_manual_override_active`, `_grace_active`, `_override_confirm_pending`) are discarded — CA always starts in full clean-slate automation mode — except the narrow restores in §11 (fan-off grace #1006, fan manual run #1045, and an occupant's confirmed heat/cool change with a window open, Issue #1872). Open sensors are re-detected within 30–90 s via the state-change listener (None → "on" transition). A 5-minute `_first_run` settling window provides startup debounce. | [§11 Clean-Slate Override State on HA Restart](08-COMPUTATION-REFERENCE.md#clean-slate-override-state-on-ha-restart-issue-282--306) |
| What notification does the user receive when PATH B (transient thermostat adjustment) fires (Issue #200)? | "Brief thermostat adjustment detected — treated as transient. Climate Advisor continues normal operation." No grace period starts; automation resumes immediately. | [§11 PATH B Notification](08-COMPUTATION-REFERENCE.md#path-b-notification--transient-thermostat-adjustment-issue-200) |
| What happens if the user changes to a different HVAC mode while a grace period is already active (Issue #201)? | The current override and grace are cleared, and a fresh 10-minute confirmation window starts for the new mode. Latest user action wins. | [§11 Second Override During Active Grace](08-COMPUTATION-REFERENCE.md#second-override-during-active-grace-issue-201) |
| How does `fit_solar_phase()` stay current without re-scanning months of history on every cycle (Issue #310)? | Two-tier schedule: one-shot backfill (30-day lookback, `backfill_done` flag) runs once on fresh install; periodic daily re-fit (2-day lookback, `_last_solar_phase_fit_date` gate) runs at most once per calendar day thereafter. | [§5e-v Two-tier fit scheduling](08-COMPUTATION-REFERENCE.md#two-tier-fit-scheduling-issue-310) |
| What guarantees that a running fan always has an owner after Issues #327 and #347? | Restart now clears `fan_owner.override_active` for a clean slate; `_do_startup_coalesce` reconciles the physical fan state (adopt-on / turn-off / no-fan); `natural_vent.fan_thermostat_check()` re-evaluates on every indoor or outdoor temp change; the economizer gains an `outdoor < indoor` direction guard. Post-startup `hvac_action` transitions to `"fan"` while CA does not own the fan are caught in `_async_thermostat_changed` and resolved by `fan_owner.reconcile` immediately (Issue #347). `"Running (untracked)"` remains only as a brief transient, not an indefinite limbo. | [§9e Thermostatic Fan Loop and Startup Reconciliation (Issue #327)](08-COMPUTATION-REFERENCE.md#9e-thermostatic-fan-loop-and-startup-reconciliation-issue-327) |
| Why did overnight nat-vent flap between `nat-vent` and `paused — door/window open` every ~5 min with the window never actually closing? | All 5 reactivation-gate call sites used the flat daytime `comfort_heat` floor even during sleep, but the sleep-aware cycling functions used `sleep_heat`. Fixed by a shared `natural_vent.nat_vent_reactivation_floor()` helper (Issue #417). | [§17 Issue #417 — sleep-aware comfort_heat, and a 5th site folded in](08-COMPUTATION-REFERENCE.md#issue-417--sleep-aware-comfort_heat-and-a-5th-site-folded-in) |
| Which nat-vent exit sites still bypass the `natural_vent.exit_nat_vent()` choke point, and what changed when the last two were fixed? | None. The last two sites (`handle_all_doors_windows_closed()` and `natural_vent.fan_thermostat_check()`'s fast-loop) were unified in Issue #418. | [Exit Hierarchy — Unified exit handoff](08-COMPUTATION-REFERENCE.md#exit-hierarchy) |
| Why did a whole-house fan stay "adopted" (`fan_owner.active=True`) for 3.5+ hours while physically off, showing `"active (unconfirmed)"` all night? | `fan_owner.reconcile()` checked thermostat attributes for WHF state without comparing to the real fan entity. Fixed by archetype-aware ground-truth detection and a 2-tick self-healing check in the 5-min backstop (Issue #423). | [§9e-B and §9e-E](08-COMPUTATION-REFERENCE.md#9e-thermostatic-fan-loop-and-startup-reconciliation-issue-327) |
| Can a manually/RF-remote-overridden whole-house fan keep running on a sealed house? | No (Issue #1144, owner rule 1). The WHF safety enforcer (`whf_safety.enforce_locked`, pure decision `whf_safety_decision.decide_whf_safety`) reads ground truth and stops the fan within 30 s worst case, override or RF timer included: from the fan-entity, `fan_state_entity`, RF-burst and thermostat-mode listeners, sensor changes, a 10-15 s verify-and-retry after each stop, and a 15 s tick while the fan is physically on. Before #1144 (Issue #882) the guard was event-driven only and a fan switched on while the house was already sealed fired none of its triggers; the claim that "no activation path can bypass it" was wrong. | [§9e-H Sealed-House Guard](08-COMPUTATION-REFERENCE.md#h-sealed-house-guard--override-sessions-are-not-exempt-issue-882) |
| Why did an overnight nat-vent session get torn down and re-adopted every 5-15 minutes for hours, showing "fan running (untracked)" and repeated "startup reconcile" adoptions with no window ever closing? | Phase 2 exit logic used the flat daytime `comfort_heat` instead of `natural_vent.nat_vent_reactivation_floor()`, causing overnight indoor-between-sleeps to trigger false exits repeatedly. Fixed by reading the sleep-aware floor and guarding exits to only fire when `time_to_floor >= 0` (Issue #427). | [Exit Hierarchy — Issue #427](08-COMPUTATION-REFERENCE.md#exit-hierarchy) |
| Why did the whole-house fan run 2.5 hours past when it should have paused, dropping the bedroom below the overnight floor? | A pause decision got deferred by the 300s fan-toggle rate limiter, but the code clearing `natural_vent.active`/`natural_vent.soft_start` ran unconditionally regardless of whether the deactivate command actually reached the fan — once cleared, `natural_vent.nat_vent_temperature_check()`'s own `if not natural_vent.active: return` guard meant nothing ever retried the stop. Fixed by a single sole-writer method, `natural_vent.end_nat_vent_session()`, that only clears the flags once the paired `FanCommandResult` confirms the command ran (Issue #931). | [Exit Hierarchy — `natural_vent.end_nat_vent_session()` sole writer](08-COMPUTATION-REFERENCE.md#exit-hierarchy) |
| Does the economizer have the same rate-limit/override gaps as nat-vent's `natural_vent.end_nat_vent_session()` (#931) and `natural_vent.apply_nat_vent_fsm_state_after_activation()` (#935)? | Yes — found independently while investigating the economizer specifically (Issue #936) and fixed with the direct mirrors `window_cooling.end()` (gated flag-clear) and `window_cooling._apply_economizer_fsm_state_after_activation()` (gated post-await FSM-state write), same fallback-state reasoning per side. | [§17 — Mirrored onto the economizer (Issue #936)](08-COMPUTATION-REFERENCE.md#mirrored-onto-the-economizer-issue-936) · [`economizer-lifecycle-spec.md`](economizer-lifecycle-spec.md#rate-limit--override-symmetry-issue-936-mirrors-931935) |
| Why did the AC stay armed the whole time a user manually ran the whole-house fan, fighting it while windows were open? | HVAC suppression only lived in CA's `fan_owner.activate()`, not in `fan_owner.handle_fan_manual_override()` (manual override detection). Fixed by routing both through `fan_owner.suppress_hvac()` and re-classifying on exit rather than restoring stale mode (Issue #495). | [§9 Fan Archetype Behavioral Contract](08-COMPUTATION-REFERENCE.md#fan-archetype-behavioral-contract-issue-277) · [§9d Setpoint/Fan Status Reconciliation](08-COMPUTATION-REFERENCE.md#9d-reconciling-the-setpoint-override-and-fan-override-status-lines-issue-495) |
| Can a whole-house-fan RF remote event re-announced after a device reconnect start a false 3 h override and hold the heat off? | No (Issue #1198). `fan_remote.async_remote_changed` remembers the timestamp of every remote event (seeded from the entity at start), drops an identical one (INFO: re-announced after reconnect) and any older than `REMOTE_EVENT_MAX_AGE_SECONDS` (30 s). An override press whose fan (with state feedback) still reads off is held until the fan reports on (applied at that moment) or `REMOTE_CONFIRM_SECONDS` (45 s) passes, then dropped with a WARNING if it never does. Command-only installs cannot be checked and behave as before. | [fan-remote-spec.md § Reconnect re-announcement hardening](fan-remote-spec.md#reconnect-re-announcement-hardening-issue-1198) |
| Why did the whole-house fan snap on and back off within the same minute when a monitored sensor bounced open/closed rapidly, even with a debounce configured? | `natural_vent.check_natural_vent_conditions()`'s idle_open branch didn't use the same debounce timers as the pause path. Fixed by gating idle_open on `openings.open_timers` (Issue #504); default debounce bumped to 10 min. | [§10 Door/Window HVAC Pause — Issue #504](08-COMPUTATION-REFERENCE.md#10-doorwindow-hvac-pause) |
| Why did the house go ~4.5 hours with no active cooling on a 95°F day even after windows closed, and why did the AC that finally started get shut off 5 minutes later? | `fan_owner.deactivate()` didn't clear `fan_owner.pre_fan_hvac_mode` when windows were open, stranding WHF ownership indefinitely. `fan_owner.reconcile()` also couldn't distinguish a normal blower-phase transition from a real unowned fan, so it force-cancelled AC that had just started. Fixed by `release_suppression` parameter in `fan_owner.deactivate()` and `recent_hvac_session_ended` check in `fan_owner.reconcile()`. | [§9a Fan State Tracking](08-COMPUTATION-REFERENCE.md#9a-fan-state-tracking) · [§9e Thermostatic Fan Loop and Startup Reconciliation](08-COMPUTATION-REFERENCE.md#9e-thermostatic-fan-loop-and-startup-reconciliation-issue-327) |
| Why did the AC get set to cool with a monitored window still open, 5 seconds after the user turned the WHF off manually? | Three gaps: (1) `_idle_open` never checked `_grace_active`, letting grace bypass (fixed by excluding it); (2) `natural_vent.fan_thermostat_check()` outcomes didn't route through `natural_vent.exit_nat_vent()` (fixed in Issue #418); (3) `decide_scheduled_band_gate()` read event history, not live sensor state (fixed by `_sync_paused_by_door_with_live_sensors()` helper in Issue #498). | [§9. Structural WHF/AC Mutual Exclusion](08-COMPUTATION-REFERENCE.md#structural-whfac-mutual-exclusion--fan_owner.owns_hvac-choke-point-guard-issue-392-fix-1b) · [Shared Scheduled-Band Gate (Issue #498)](grace-periods-spec.md#shared-scheduled-band-gate-issue-498) |
| Why did briefly opening a monitored door (e.g. walking outside) trigger an instant "HVAC paused" notification, bypassing the configured 10-minute debounce window entirely? | `openings.delay_pending()` checked `openings.open_timers` (timing-dependent) instead of the sensor's `last_changed` timestamp (timing-independent). Fixed by checking both, making the guard immune to scheduling order (Issue #623). | [§ Debounce-Timer Registration Race (Issue #623)](grace-periods-spec.md#debounce-timer-registration-race-issue-623) |
| Why did the AC get silently commanded into "cool" mode with a monitored window still open, over an hour after nat-vent released ownership, with no pause and no log line even mentioning the mode change? | `_apply_comfort_band()` (the single choke-point for all 7 comfort-band callers) had no independent live-sensor check; it relied only on upstream `_paused_by_door` bookkeeping which could lag. `_set_temperature()` also didn't log its bundled `mode` parameter. Fixed by (1) a choke-point guard refusing to arm while a window is genuinely open (Issue #629, mirroring the pre-existing WHF/AC mutex choke-point from Issue #392 Fix 1b), and (2) adding `mode=` to the log line. | [§9. Structural WHF/AC Mutual Exclusion](08-COMPUTATION-REFERENCE.md#structural-whfac-mutual-exclusion--fan_owner.owns_hvac-choke-point-guard-issue-392-fix-1b) |
| Why did HVAC mode flip to "cool" right after a redeploy/restart, with the dashboard still correctly showing "windows open" and the door/window sensor genuinely open the whole time? | A monitored sensor blipped `unavailable → on` during HA startup, resetting `last_changed` on an old open. The choke-point guard then saw "pending" for 10 min and skipped the pause. Fixed by teaching the listener to recognize `unavailable`/`unknown` → open as a reconnect blip and exclude it from debounce timing (Issue #645, which closed a gap the Issue #629 choke-point guard above didn't cover). | [§9. Structural WHF/AC Mutual Exclusion](08-COMPUTATION-REFERENCE.md#structural-whfac-mutual-exclusion--fan_owner.owns_hvac-choke-point-guard-issue-392-fix-1b) |
| What happens when a configured setpoint is outside the thermostat's own `min_temp`/`max_temp` (e.g. away heat 42 F on a 45 F-minimum thermostat; Issue #1367)? | CA sends the limit instead (45 F): `_fit_to_thermostat_limits()` in the one setpoint path `_set_temperature_impl()` (every writer, retry and nudge), limits read in HA's system unit and sent as-is. Before, HA refused the write (`temp_out_of_range`) and the empty house stayed at comfort. No override, grace or rejection: verify and the #1232 echo memory compare the fitted value. | [Command shapes since #301](#command-shapes-since-301--explicit-mode-switch-issue-1049-part-of-1048) |
| How does CA make sure a heat/cool setpoint actually switches the thermostat on, and how does it notice a thermostat that ignores the mode (Sensi/ecobee)? | `_ensure_hvac_mode_for_write()` awaits an explicit `climate.set_hvac_mode` before the setpoint (`decide_explicit_mode_switch`, 120 s dedupe), all climate calls go through the blocking `_call_climate()`, and a 10 s / 130 s read-back (`decide_mode_alignment`) raises `hvac_mode_not_applied` once per episode. Issue #1049. | [Command shapes since #301](08-COMPUTATION-REFERENCE.md#command-shapes-since-301--explicit-mode-switch-issue-1049-part-of-1048) |
| What happens to a command while the thermostat is unavailable (Issue #2173)? | Nothing is sent or stamped and the write reports `FAILED`; when the thermostat is back, one ordinary update cycle applies the current plan. Zones with a second thermostat keep the #1983 takeover behaviour. | [Command shapes since #301](08-COMPUTATION-REFERENCE.md#command-shapes-since-301--explicit-mode-switch-issue-1049-part-of-1048) |
| What happens when I arrive home during a manual thermostat change, a door/window pause or an open window? | The comfort restore waits (`occupancy_restore_deferred`, `_occupancy_restore_hold_reason()`); the push says comfort resumes once the reason clears. Leaving home with an unconfirmed change cancels it and applies the setback. Nat-vent behavior is unchanged. | [Arriving-home restore hold](#arriving-home-restore-hold-issue-1050-part-of-1048) |
| What does CA do when the house stays off-target for hours and no equipment runs? | After 3 h more than 1 F (and, in the matching thermostat mode, more than the thermostat's learned swing, Issue #1258) outside the active band with no heating/cooling `hvac_action` in the needed direction, `comfort_stall.check` raises `hvac_output_stall` (push only, reminder every 12 h) and a Status line; `hvac_output_stall_recovered` closes it. After 30 minutes of refused thermostat commands the push comes without the 3 h wait (Issue #2170). | [House-off-target stall alert](#house-off-target-stall-alert-issue-1050-part-of-1048) |
| What if a whole-house-fan switch ignores the on-command? | The fan command read-back (`fan_owner._whf_command_readback_on`, `fan_owner._reconcile_physical_drift`) releases the AC without a grace period and retries once; a second ignore gives up with one warning. `assumed_state` / remote fans are left alone. | [Physical-Drift Self-Healing](#e-physical-drift-self-healing-issue-423) |

## 1. Day Classification

Today's high temperature is compared against fixed thresholds to assign a `day_type`. All downstream decisions (HVAC mode, setpoints, window advice, pre-conditioning) flow from this classification.

| today_high condition | day_type | HVAC mode (classifier) | Constant name |
|---|---|---|---|
| `today_high >= 85` | `hot` | `cool` | `THRESHOLD_HOT = 85` |
| `75 <= today_high < 85` | `warm` | `off` ¹ | `THRESHOLD_WARM = 75` |
| `60 <= today_high < 75` | `mild` | `off` ¹ | `THRESHOLD_MILD = 60` |
| `45 <= today_high < 60` | `cool` | `heat` | `THRESHOLD_COOL = 45` |
| `today_high < 45` | `cold` | `heat` | _(below all thresholds)_ |

¹ The `off` field in `DayClassification` is a historical label from the classifier's perspective (no active HVAC needed at peak). In practice, the automation engine never issues `hvac_mode=off` for these day types. It computes a comfort band (floor = `comfort_heat`, ceiling = `comfort_cool` while occupied + awake) and, because a single-setpoint thermostat guards one edge at a time (Issue #301/#1066), arms ONE edge: heat at the floor or cool at the ceiling, chosen by the nearest-edge selector (§6f, [comfort-edge-selection-spec.md](comfort-edge-selection-spec.md)). The classifier's `hvac_mode` (`cool` on hot, `heat` on cool/cold, `off` on warm/mild) is only the tie-break `ComfortBand.active` used when the thermostat's real mode is unknown. See [§6e Comfort-Band Programming](#6e-comfort-band-programming-issue-249).

---

## 2. Trend Computation

The trend is computed from the difference between tomorrow's and today's forecast highs and lows:

```
avg_delta = ((tomorrow_high - today_high) + (tomorrow_low - today_low)) / 2
trend_magnitude = abs(avg_delta)
```

| avg_delta condition | trend_direction |
|---|---|
| `avg_delta > 2` | `warming` |
| `avg_delta < -2` | `cooling` |
| `-2 <= avg_delta <= 2` | `stable` |

---

## 3. Setback Modifier

The setback modifier adjusts how aggressively the system setbacks or pre-conditions based on the incoming trend. It is consumed ONLY by the overnight pre-cool target (`compute_pre_cool_target()`, §5a-i). It is not applied to away/vacation/bedtime setbacks by the automation engine, and (Issue #1076) not by the chart's target band either (§5d). The earlier claims that either applies it are not supported by the code (see §5 note).

| trend_direction | trend_magnitude condition | setback_modifier | pre_condition_target | Notes |
|---|---|---|---|---|
| `cooling` | `magnitude >= 10` (significant) | `+3.0` | `+3.0°F above comfort_heat` | Big cold front — don't set back far, pre-heat |
| `cooling` | `5 <= magnitude < 10` (moderate) | `+2.0` | `+2.0°F above comfort_heat` | Moderate cold front — slight pre-heat |
| `stable` | any | `0` | none | No adjustment |
| `warming` | `5 <= magnitude < 10` (moderate) | `-2.0` | none | Warming coming — set back further tonight |
| `warming` | `magnitude >= 10` (significant) | `-3.0` | none | Strong warming — aggressive setback tonight |

Threshold constants: `TREND_THRESHOLD_SIGNIFICANT = 10`, `TREND_THRESHOLD_MODERATE = 5`.

---

## 4. Pre-Conditioning

Pre-conditioning sets the HVAC system up ahead of an expected temperature change.

| Trigger | Target temperature formula | When applied | Exit condition |
|---|---|---|---|
| Moderate cold front (`cooling`, magnitude 5–9°F) | `comfort_heat + 2.0` | Scheduled at 7:00 PM | Not yet implemented. |
| Significant cold front (`cooling`, magnitude ≥ 10°F) | `comfort_heat + 3.0` | Scheduled at 7:00 PM | Not yet implemented. |
| ODE ceiling defense (`warm` or `mild` day, model calibrated, breach predicted) | `comfort_cool` | Reactive: passive safety backstop (§6c); naturally dormant when the comfort band is armed because the band's ceiling already holds the house below `comfort_cool` | N/A — fires only when a breach is predicted; not a sustained hold. |

> **Issue #249 — band model change:** Warm and mild days previously issued an `hvac_mode=off` command at classification time and relied on §6b/§6c guards to rescue the home if temperatures drifted. The automation engine now programs the occupied comfort band `[comfort_heat, comfort_cool]` (suppression to setback applies only away/asleep) instead. The thermostat holds both edges autonomously; the pre-conditioning column above reflects the new steady-state where the ODE ceiling guard is a passive backstop rather than the primary defense. See [§6e](#6e-comfort-band-programming-issue-249).

> **Issue #558 — hot-day daytime pre-condition removed.** Prior to Issue #558, hot days also set `pre_condition_target = -2.0`, lowering the *daytime* comfort ceiling to `comfort_cool - 2` until an achievement flag (`_pre_condition_achieved`) fired once indoor reached the target, gated correctly in `select_comfort_band()`/`apply_classification()` but **not** in `_set_temperature_for_mode()`, which 5 separate "resume comfort" event handlers (occupancy-home, door/window-resume, nat-vent-exit, dashboard-resume, economizer-off) called without checking the flag at all. This caused an audible, energy-expensive daytime AC chase toward the lower target on any resume event after the home had been away/paused overnight on a hot day — most visibly right after a multi-day trip. Root-cause investigation found the daytime offset was also largely redundant: the sleep band (`sleep_cool`, always active overnight regardless of day type) and the separate overnight pre-cool banking mechanism (§5a-i, below) already do the real work of getting the house cold before heat arrives. The daytime mechanism was removed entirely rather than gated — `classifier.py` no longer sets `pre_condition`/`pre_condition_target` for hot days, and `select_comfort_band()`/`_set_temperature_for_mode()` contain no pre-cool offset branch at all. All hot-day thermal-mass banking now happens exclusively through §5a-i's nighttime-only mechanism, whose trigger was simultaneously broadened to close a related gap — see below. Golden scenario `hot_day_precool_achieved_reverts_to_comfort` (Issue #295), which asserted the removed daytime ceiling-lowering behavior, was retired to `tools/simulations/unsupported/`.

**Cold-front pre-heat detail:** there is no pre-heat writer. Issue #1371 removed the `_schedule_pre_condition()` stub, which only stored `config["_pending_preheat"]` (nothing read it) and logged "Scheduling pre-heat" for something that never happened; the classification's `pre_condition` fields remain for the briefing. The rest of this paragraph is historical. The target is `comfort_heat + pre_condition_target` (e.g., 70 + 3 = **73°F** for a significant cold front). This is unaffected by Issue #558 — only the hot-day/cooling branch was removed.

---

## 5. Temperature Setpoints by Context

Default values used in examples (from `const.py`: `DEFAULT_COMFORT_HEAT = 68`, `DEFAULT_COMFORT_COOL = 74`, `DEFAULT_SETBACK_HEAT = 63`, `DEFAULT_SETBACK_COOL = 79`; this section previously used stale 70/75/60/80): `comfort_heat = 68`, `comfort_cool = 74`, `setback_heat = 63`, `setback_cool = 79`.

| Context | Heat Mode Formula | Cool Mode Formula | Example (heat) | Example (cool) |
|---|---|---|---|---|
| Home (comfort) | `comfort_heat` | `comfort_cool` | 68°F | 74°F |
| Away | `setback_heat` (no trend modifier; see note on `setback_modifier` below) | `setback_cool` | 63°F | 79°F |
| Vacation | `vacation_heat` if set, else `setback_heat - VACATION_SETBACK_EXTRA` (Issue #1347) | `vacation_cool` if set, else `setback_cool + VACATION_SETBACK_EXTRA` | 60°F | 82°F |
| Guest | Same as Home — dispatches to `handle_occupancy_home()` | Same as Home | 68°F | 74°F |
| Bedtime | `sleep_heat` within the safe temperatures (see §5a) | `sleep_cool` within the safe temperatures (see §5a) | 64°F (`DEFAULT_SLEEP_HEAT`) | 72°F (`DEFAULT_SLEEP_COOL`) |
| Morning Wakeup | `comfort_heat` | `comfort_cool` | 68°F | 74°F |
| Pre-cool (overnight banking) | n/a | `compute_pre_cool_target()` = `sleep_cool + setback_modifier`, floored at `sleep_heat + hysteresis` (§5a-i; the earlier `comfort_cool - 2` row was stale) | n/a | see §5a-i |
| Pre-heat (cold front, moderate) | not applied (Issue #1371: the `_schedule_pre_condition()` stub was removed; nothing ever wrote this target) | n/a | n/a | n/a |
| Pre-heat (cold front, significant) | `comfort_heat + pre_condition_target` | n/a | 71°F | n/a |

**Notes:**
- The bedtime temperature is the configured `sleep_heat` / `sleep_cool` (#101), with no clamp to the away setback (Issue #1366); see §5a.
- **`setback_modifier` (verified by grep, Issue #1073):** the engine reads `setback_modifier` only in `compute_pre_cool_target()` / `resolve_pre_cool_modifier()` (`pre_cool.py`) and as a logged field of the `bedtime_setback` event. The away/vacation/bedtime band edges come from `select_comfort_band()`, which does not apply it. Since Issue #1076 the chart's `compute_target_band_schedule()` no longer applies it either (it used to add it to both away/vacation setback edges, which shifted the chart band 2-3 °F away from what the thermostat held on trend days); chart and `select_comfort_band()` are now identical for away/vacation. Earlier text that said the automation engine applies it to away/vacation/bedtime setbacks was not supported by the code.
- `VACATION_SETBACK_EXTRA = 3` degrees beyond the normal setback, used only when the optional `vacation_heat`/`vacation_cool` are not set (Issue #1347; one resolver, `setpoint_combinations.vacation_edges()`).
- **Lowest / highest safe temperatures (Issue #1983).** When the occupant sets `safety_heat` and/or `safety_cool`, every band in this table is kept inside them: floor = max(floor, `safety_heat`), ceiling = min(ceiling, `safety_cool`). The clamp runs last in `select_comfort_band()` (after the time-of-use Away/Vacation widening, so a 57 °F widened floor with a 59 °F safety minimum arms 59 °F), again at the single write point `_apply_comfort_band()` (after the fireplace band; it also covers the overnight pre-cool band) and on the restore resolver `_resolved_comfort_band()`. A clamped edge sets `ComfortBand.floor_at_safety`/`ceiling_at_safety`, shown as the Heat/Cool Threshold sensors' `at_safety_limit` attribute; the context label is unchanged. Unset: a no-op, byte-identical to before. The one resolver is `setpoint_combinations.safety_limits()`; a blank side stands in as the Vacation temperature in force where a limit is needed (owner decision 2026-12-22). Tests: `tests/test_safety_limits_1983.py`; pending golden `safety_min_limits_tou_away_widening_1983`.
- Every value in this table is sent fitted to the thermostat's own `min_temp`/`max_temp` (Issue #1367; see [Command shapes since #301](#command-shapes-since-301--explicit-mode-switch-issue-1049-part-of-1048)): an away heat of 42 F on a 45 F-minimum thermostat is sent as 45 F.
- Guest mode calls `handle_occupancy_home()` directly — no separate handler.
- Morning wakeup is skipped when occupancy is `away` or `vacation` (Issue #85).
- Bedtime setback is skipped when occupancy is `away` or `vacation` (the setback band is kept by the 30-minute `apply_classification()` cycle; see §6a).
- The daily briefing TLDR table shows setback temps and an occupancy status row when not home. The HVAC Mode row's setback temp no longer repeats "(setback — away/vacation)" — the Occupancy row directly below it already states that fact (Issue #555 dedup, needed to fit HA's 255-char sensor state limit). Since Issue #1231, on every day type the briefing promises no at-home hold, bedtime setback, pre-cool or window advice while away/vacation (Windows row `Closed all day`, Bedtime row `away setback held`) — the engine holds the away setback all day and night. The briefing's at-home bedtime number is the engine's sleep-band edge (`select_comfort_band(..., in_sleep_window=True)`). See `docs/briefing-spec.md`.

### 5a. Bedtime Temperature

`handle_bedtime()` arms the sleep band of `select_comfort_band(..., in_sleep_window=True)`: Sleep Heating as the floor, Sleep Cooling as the ceiling, each kept within the safe temperatures (Issue #1983). When one was never saved the defaults apply (`DEFAULT_SLEEP_HEAT` 64°F, `DEFAULT_SLEEP_COOL` 72°F). The chart and the briefing read the same values.

**Removed in Issue #2058:** `compute_bedtime_setback()` and its two settings (`adaptive_setback_enabled`, `max_setback_depth_f`), which sized a depth from the learned rates. The result never reached the thermostat; it only changed the number in the briefing and on the chart when no sleep temperature was saved. Stored values are left in place and ignored.

**Trend:** `setback_modifier` does not move the sleep band. A warming trend is applied by the overnight pre-cool (§5a-i), as its own event.

**Nat-vent continuation gate at bedtime (Issue #370):** `handle_bedtime()` evaluates the sleep band before deciding whether to deactivate the fan. When nat-vent is active (`natural_vent.active=True`), the fan is running under CA control (`fan_owner.active=True`), no manual override is in effect, and `outdoor_temp < sleep_band.ceiling` (outdoor air is still cooler than the sleep target), bedtime skips fan deactivation and emits `nat_vent_bedtime_continue`. The fan then cycles on/off around the sleep-window midpoint via `natural_vent.nat_vent_temperature_check()`; the session only ends via the Priority 2 comfort-floor exit (see Exit Hierarchy below), which is itself sleep-aware as of Issue #402. If any gate fails, `fan_owner.deactivate()` is called and `natural_vent.active` is cleared to `False`. This applies to all fan archetypes (WHF, HVAC fan, BOTH).

### 5a-i. Overnight Pre-Cool Phase (Issue #258, trigger broadened in #558)

On eligible nights, the coordinator schedules a second setpoint change mid-night — after nat-vent has had its window — to bank cold thermal mass before the afternoon peak. Eligibility and target modifier are decided by `resolve_pre_cool_modifier(classification, config)` in `pre_cool.py`, the single source of truth for **all** 5 call sites (`handle_pre_cool()`, `pre_cool.trigger_time()`, `pre_cool.schedule()`, `pre_cool.after_natural_vent()`/`_decide_pre_cool_reschedule()`, the chart target-band dip, and the ODE predicted-indoor curve):

```
if classification.setback_modifier < 0:            # warming trend (original Issue #258 gate)
    modifier = classification.setback_modifier
elif classification.tomorrow_high >= threshold_hot: # Issue #558: tomorrow independently hot
    modifier = HOT_DAY_PRE_COOL_MODIFIER (-2.0)
else:
    modifier = None   # not eligible tonight
```

**Issue #558 rationale:** the original trend-only gate (`setback_modifier < 0`, requiring a ≥5°F day-over-day warming jump) misses a plateaued heat wave — several consecutive hot days with no single night trending sharply warmer than the last. Without the fallback, such nights got **zero** overnight banking beyond the flat `sleep_cool` floor, indefinitely, even though every one of those days was genuinely hot. The fallback reuses the exact magnitude of the daytime hot-day offset that Issue #558 removed (§4), just relocated permanently into this patient, nighttime-only mechanism instead of a daytime catch-up chase. A positive `setback_modifier` (cooling trend) falls through to the hot-day check exactly like `0` — a genuine cooling trend doesn't independently suppress the hot-day fallback if tomorrow is still forecast hot.

**Trigger timing** (`pre_cool.trigger_time()`):

| Condition | Trigger time |
|---|---|
| `classification.window_close_time + PRE_COOL_POST_NAT_VENT_DELAY_MINUTES (30 min)` falls **inside the sleep window** | that time — gives nat-vent a complete window first |
| Window close + 30 min falls in **awake hours** (warm day 10:00 → 10:30, mild day 17:00 → 17:30), or no window close (hot day) | `wake_time − PRE_COOL_WAKE_OFFSET_HOURS (4 h)`, but never before `sleep_time`, and the next night when that time has already passed (scheduled before wake; Issue #1371) |
| `resolve_pre_cool_modifier()` returns `None` | No trigger scheduled (not eligible tonight) |

**Issue #1371 (overnight only, and it holds).** What the occupant saw before the fix:
- **Mid-morning churn.** On a warm or mild day before a hotter one, the trigger landed at 10:30 AM or 5:30 PM. The sleep band's lowered ceiling was armed while people were awake, and the 30-minute cycle put the awake band back the same second, so the thermostat went cool → heat → cool inside the comfort band (1.2% of generated days; harness day 105000004).
- **No banking at night.** On a hot-trend night the pre-cool lowered the ceiling, and the cycle restored `sleep_cool` in the same second and every cycle after, so no cold mass was ever banked.

Now:
- **Trigger:** `_compute_pre_cool_trigger_time_pure()` accepts the window-close trigger only inside the sleep window (`_in_sleep_window()`, with the pre-cool defaults 22:30/06:30 via `pre_cool_sleep_window_config()`).
- **Backstop:** `handle_pre_cool()` skips during awake hours ("skipped: awake hours").
- **Hold:** while `_pre_cool_band_in_force_now()` holds a band, `_hold_pre_cool_band()` makes `apply_classification()` and `_resolved_comfort_band()` keep it instead of the sleep band. The hold ends at wake time, or at any write of a different target (`_set_temperature()` keeps the hold only when it re-sends the held ceiling in cool). Away/vacation and every non-sleep band are never replaced.
- **Settling guard:** pre-cool writes carry the deliberate reason `pre_cool` (comfort-edge-selection-spec R3).

**Issue #1378 (a night is judged on the day it wakes into).** What the occupant saw before the fix: on a warm day before a hot one the 02:30 pre-cool was scheduled, the 23:59 day reset cancelled it, and the 00:00 re-decision used the new day's classification, whose `tomorrow` is the day AFTER the hot one, so the house usually got no overnight banking. The mirror: after midnight a night before a mild day was pre-cooled because the day after it was hot. Original design gap since #258 (the reset and the tomorrow-only gate), made visible by #1371 putting every trigger in the night. Now:
- **Which night:** `pre_cool_waking_date(at, config)` is the date of the wake-up that ends the night containing `at` (same date before wake time, next date from wake on; wake default 06:30).
- **Eligibility:** `resolve_pre_cool_modifier_for_night(classification, config, at=, now=, decided=)` wraps `resolve_pre_cool_modifier()`. When the night wakes into the classification's tomorrow (before midnight / after wake) it is the unchanged #558 rule. From midnight to wake the night wakes into the classification's TODAY, and the same two #558 gates are asked of today on the fresh forecast, re-checked at fire time (owner decision, 0.8.70): (1) warming trend into today, measured from the deciding day's forecast high/low recorded in the decision (`PreCoolDecision(waking_date, modifier, prev_high, prev_low)`) to today's, with the classifier's own `avg_delta` and thresholds (>= 10 °F -> -3, >= 5 °F -> -2); else (2) `today_high >= threshold_hot` -> -2. A forecast revised overnight so neither holds drops the night's pre-cool. With no decision for the night, or one made after midnight (no base recorded), only the hot gate can be asked.
- **Coordinator:** `pre_cool.schedule()` records `_pre_cool_decided`; the 23:59 reset keeps a pre-cool decided for the coming night (so the 00:00 cycle does not re-decide or double-schedule it) and clears everything else; once the decided night is over (after wake), the next night is decided on today's classification instead of waiting for 23:59. `_async_pre_cool_trigger()` judges the night itself and passes `modifier=` to `handle_pre_cool()` (skips when ineligible); `_async_pre_cool_trigger()` also passes its own classification (`classification=`): after a restart the engine has none until `apply_classification()` runs (skipped for the 300 s start-up coalesce), so a trigger inside that window still applies the pre-cool (Issue #1645). The engine's own classification wins when it has one. A pre-cool inside the restart coalesce therefore writes before the coalesce re-runs the door/window and nat-vent handling; `handle_pre_cool()` re-syncs open sensors and checks the gate itself, so the only exposure is a sensor not yet loaded, for at most a few minutes. `handle_pre_cool()` without `modifier` keeps judging its current classification (the Tier-A harness and goldens call it that way, modelling a trigger decided the evening before). The trigger-time function, nat-vent-exit reschedule, chart dip and ODE fallback all use the same judgment. The briefing's "tonight I'll pre-cool" still uses `resolve_pre_cool_modifier()`: its tonight wakes into tomorrow.
- Pre-cool state is not persisted: a restart after midnight falls back to the today-hot rule above.

Tests: `tests/test_pre_cool_midnight_1378.py`, `tests_ha/test_pre_cool_overnight_1371.py::test_pre_cool_decided_in_the_evening_survives_midnight` and `::test_pre_cool_is_re_checked_at_fire_time_when_the_forecast_is_revised`. Scenarios (both tiers, `use_coordinator`, the real 02:30 trigger): `warming_trend_pre_cool_applied` (trend gate holds at fire time, 80/62 -> 95/77 °F, 69 °F) and its control `warming_trend_pre_cool_revised_away_1378` (waking day revised to 82/62 °F overnight, no 02:30 write; pending signature).

Tests: `tests/test_pre_cool_overnight_1371.py` and `tests_ha/test_pre_cool_overnight_1371.py`.

**Target formula** (`compute_pre_cool_target()` in `pre_cool.py`, unchanged by #558 — only the modifier fed into it now comes from `resolve_pre_cool_modifier()` instead of the raw `setback_modifier`):

```
raw_target  = sleep_cool + modifier           # modifier is negative → lower ceiling
floor       = sleep_heat + hysteresis         # same "+1 above the floor" convention as
                                               # natural_vent.nat_vent_temperature_check()'s sleep-window cycling
pre_cool_target = max(raw_target, floor)      # clamp prevents dropping below the sleep floor
```

The floor guard prevents the home from dropping below the sleep band's own floor (`sleep_heat`), so pre-cool can travel the full `[sleep_heat, sleep_cool]` range on a strong warming trend instead of being clamped near daytime `comfort_heat` (the pre-Issue-#436 formula, whose floor left little to no headroom once `sleep_cool` was reformatted to a flat, cooler-than-daytime household default).

**Nat-vent bypass condition:** If the pre-cool trigger fires with `nat_vent_just_closed=True` AND `indoor_temp ≤ pre_cool_target`, the AC service call is suppressed — free cooling via open windows already achieved the target. Event `pre_cool_suppressed_nat_vent` is emitted.

**Applied path:** `_apply_comfort_band(ComfortBand(floor=sleep_heat, ceiling=pre_cool_target, active="ceiling"))` — the heat floor is preserved from the current sleep band. Event `pre_cool_applied` is emitted with `{target, modifier, sleep_cool, floor, indoor, nat_vent_suppressed}`.

**Skip conditions:**

| Condition | Result |
|---|---|
| `resolve_pre_cool_modifier()` returns `None` (no warming trend and tomorrow not hot) | Skip silently |
| Occupancy is `away` or `vacation` | Skip (setback already active) |
| `_manual_override_active` | Skip (user in control) |
| `indoor_temp is None` with `nat_vent_just_closed=True` | No bypass possible → apply setpoint |

**Morning guard:** `handle_morning_wakeup(indoor_temp=...)` now accepts the current indoor temperature. If `indoor_temp < comfort_heat` at wake-up, event `pre_cool_overshoot` is emitted (diagnostic) and the heat may fire. The floor guard on `pre_cool_target` is the primary prevention; the morning guard is observability for cases where thermal drift exceeded the floor.

**Status visibility:** Coordinator exposes `pre_cool_status` string in `_async_update_data()` result dict → `api.py` status response → dashboard Automation Status card (secondary line when non-null). Values: `"pre-cool tonight (75°F @ 2:30 AM)"` / `"pre-cool active (75°F ceiling)"` / `"pre-cool suppressed · nat-vent cooled to 74°F"` / `null` (not eligible tonight).

**Chart:** `compute_target_band_schedule()` accepts `pre_cool_trigger_h` and `pre_cool_target` params. When non-null, the band ceiling steps down from `sleep_cool` to `pre_cool_target` at the trigger hour and holds until `wake_time`.

**Briefing:** the hot-day conversational plan (`briefing._hot_day_plan()`) mentions overnight pre-cool only when `resolve_pre_cool_modifier()` returns non-`None` for tonight, phrased prospectively ("Tonight I'll pre-cool..."), never as a past-tense claim about a morning that may not have happened this way (Issue #558 — the prior hardcoded "I pre-cooled... this morning" line made a specific factual claim regardless of ground truth).

**Test coverage:** `tests/test_pre_cool.py`, `tests/test_pre_cool_reschedule.py`; golden scenarios `warming_trend_pre_cool_applied`, `warming_trend_pre_cool_nat_vent_bypass` (Issue #258), and `hot_plateau_pre_cool_applied` (Issue #558 — covers the hot-day-fallback-only case with `setback_modifier=0.0`).

### 5b. Adaptive Pre-heat Start Time

The pre-heat start time is computed from the thermal model heating rate and the temperature delta to be recovered:

| Condition | Pre-heat Start |
|---|---|
| No model data (`heating_rate_f_per_hour` is `None`) | Fall back to 120 minutes before wakeup |
| Model available | `minutes = (temp_delta / heating_rate_f_per_hour) × 60 × 1.3` (1.3× safety margin); clamped to `[30, 240]` minutes |

The temperature delta is `comfort_heat − bedtime_setpoint`. The safety margin of 1.3× ensures the house reaches comfort even on colder-than-average mornings. (There is no live adaptive pre-heat consumer of this formula any more; the lead-time consumers that exist are the TOU bank, the ODE ceiling guard and the nat-vent plan, all on the shared leak-aware function below.)

**Leak-aware lead (Issue #1517).** `delta / rate * 60 * 1.3` treats the equipment as working against nothing; the house drifts toward the outdoor temperature (`k_passive`, per hour, negative) the whole time it runs, and that was late by more than 5 minutes about 1 recovery in 5 (12-14 min at the 90th percentile) even with perfect rates. When the consumer has the start temperature, the target, the outdoor temperature at the event and a negative `k_passive`, `thermal_lead_time.compute_lead_minutes_from_rate()` instead solves `T(t) = Ts + (T0 - Ts) e^{k t}` with `Ts = T_out - q/k` for the time to reach the target, times a safety factor of **1.15** (`LEAK_SAFETY_MULTIPLIER`), same `[30, 240]` clamp. A target the equipment can never reach (`Ts` on the wrong side) returns the 240 ceiling. An optional `rate_sd` plans on `|q| - 0.5 sd` (never below a quarter of the rate); no consumer has an sd to give yet, so none passes it. With no `k_passive` or no outdoor reading the plain `delta / rate * 1.3` formula applies exactly. Outdoor at the event: the hourly forecast at the TOU schedule start (`coordinator.weather.outdoor_at()`, else the current reading); the ceiling guard and the nat-vent plan measure the AC pull-down from the ceiling back to the current indoor against the current outdoor (guard) / the forecast outdoor at the predicted breach (plan). The rate source is unchanged (v4 control rates on v4 zones, v3 otherwise).

**Out of reach (2026-11-11).** The 240-minute cap is kept. With `warn_label` (the two TOU bank callers only) a target the bare run (no safety margin) does not reach within 240 minutes logs one warning per 6 hours per target; the lead is still 240.

**Confidence gate (Issue #1517).** The leak term and the house-model lead below run only when the decision's `confidence_k_passive` is `medium` or `high` (v4's `ok` maps to `medium`, `low` stays `low`: `predictor_v4.control_rates`); each consumer passes the same value its other decisions read (`thermal_model["confidence_k_passive"]`, else `["confidence"]`) as `confidence=` to `compute_lead_minutes_from_rate()`, the one place that applies the rule (`thermal_lead_time.LEAD_MODEL_CONFIDENCES`; the away/vacation depth in `scheduler.py` gates on the same pair). `none`, `low` or no value gives exactly the plain formula, so a noisy leak rate or a weak fit cannot push a lead to the 240-minute cap on a mild day (checked case: TOU cool 72 to 68 at 80 F, 3 F/h, k -0.2: 240 min leak-aware against 104 min plain).

**House-model lead (Issue #1517, owner decision 2026-11-11).** On a zone whose primary prediction engine has its own house model that is usable (v4 with a fit; `prediction_engines.control_stepper`, an engine-neutral `HouseStepper`), the lead is not the first-order formula above: v4 also models thermal mass and sun, so a first-order solve under-states a heavy, sunny house (for a house whose hidden mass pulls the heat back out and whose sun term matters the stepped lead differs from the first-order one in either direction: the r6b goldens' cooling house gives 155 min stepped against 129 first-order and 99 plain, the heating house 121 against 150 and 87). `thermal_lead_time.stepper_lead_minutes()` steps that model in 15-minute steps from the start temperature with the equipment fully on until the target is reached: each step is the model's equipment-off step (`step(t, mass, outdoor, windows=0, fan=0, local_hour)`, outdoor from the forecast at the step end, the local hour of the step end so the sun term is right, the mass starting settled at the start temperature) plus one step of `heat_gain` / `cool_gain` (exactly the operation timeline's simulation), interpolating inside the last step, times the same **1.15** safety factor and `[30, 240]` clamp; not reached within 240 min returns the ceiling. A run that must END at the event starts `lead` earlier, so `stepper_lead_minutes_before()` settles the start in three passes. It never raises: any failure (or no outdoor, or no gain) falls through to the leak-aware formula, then the plain one. The TOU bank (both paths), the ODE ceiling guard (and the chart's regime walk, so the plan matches) and the nat-vent plan's pre-cool pass the optional `house_stepper`; the coordinator supplies `control_stepper(self, self.config)` (`None` on a v3 zone or while v4 is still learning, which keep the leak-aware formula). The guard has only the current outdoor reading, so it steps the model against that constant for a run that ENDS at the predicted breach (`stepper_lead_minutes_before`; the nat-vent plan does the same against its forecast outdoor curve). It runs only at the confidence gate above.

**Radiator / underfloor primary (Issue #1775, phase 4a, 0.9.140).** For heating on a zone whose primary is the Radiator / underfloor model with a fitted time constant above 0.06 h, the `HouseStepper` also carries `step_heat` / `coast` / `e_start` and `stepper_lead_minutes` steps the emitter state instead (the heating time-of-use bank only; the ceiling guard and the nat-vent plan are cooling-only): the run starts from the warm emitter that holds the room (the warm-up lag), "reached" is the room's peak after the stop, and the lead is min(run + coast, time to reach the target with the heat left on) with the same 1.15 factor and clamp; it starts earlier than the instant-heat lead, and never later than the left-on reach. Cooling, v4, v3 and a no-lag emitter fit are unchanged. See [predictor-emitter-spec](predictor-emitter-spec.md#phase-4a-shipped-09140).

**Radiator / underfloor primary, bedtime (Issue #1775, phase 4b, 0.9.142).** On the same zones `thermal_lead_time.emitter_stop_early_minutes` gives the minutes by which the bedtime setback may start before `sleep_time`: the coast (`stepper.coast`, whole 15-minute steps, first peak) from the emitter state at the end of one thermostat on-phase of the hold (from `swing_heat_f`, default 1.5 F, under the comfort floor back up to it, starting from the average emitter heat that holds the room), capped at `STOP_EARLY_MAX_MINUTES` (90), and 0 when the room is already more than the swing under the floor or would fall more than the swing under it before bedtime with the emitter at its average. `RadiatorStop.maybe_stop_heating_early` (5-minute check) arms the sleep band when `minutes to bedtime <= that`; the operation timeline steps the emitter likewise ([operation-timeline-spec](operation-timeline-spec.md)). Forced air / v4 / v3: no emitter fields, no early stop.

### 5b-i. Which prediction engine feeds each decision (Issue #1230 R6b)

The "thermal model" and "predicted indoor curve" every decision in §3, §5b, §6c and the nat-vent plan read are the PRIMARY prediction engine's (Settings -> Prediction engine, default v4), handed over by the coordinator (`control_thermal_model()`, `control_predicted_indoor()`); no decision code names an engine. With v3 as the primary they are exactly v3's model and curve, as before. With v4:

| Decision | v4 supplies | Computation (unchanged formula, v4 inputs) |
|---|---|---|
| ODE ceiling guard (§6c) | the baseline (no-AC) path of the `_ca` line on the hourly + 30-min grid; `k_passive = -a_o`; `k_active_cool` = one-hour net cooling gain; `confidence` (`low`->`low`, `ok`->`medium`) | breach scan on the path against the armed ceiling; lead = `delta/|k_active_cool| * 60 * 1.3` clamped `[30, 240]` min, leak-aware with `k_passive` and the current outdoor (§5b, Issue #1517; fallback 120 min without a rate); fire when `hours_to_breach <= lead`. The guard writes only when the thermostat is NOT already cooling at or below that ceiling (see §6c, "Already cooling at or below the ceiling"): the primary's baseline keeps predicting the breach after the AC it switched on, so without that state test every cycle would re-send. |
| Nat-vent plan (§7, `compute_nat_vent_plan`) | the same path | cutoff = first hourly forecast time with `outdoor >= indoor - 1`; floor crossing; `ceiling_breach_time`; `evening_open_time`. `_nat_vent_cutoff` ends the planned window period (`_is_within_planned_window_period`). |
| Nat-vent start veto (Issue #1872) | `k_vent_fan`, else `k_vent_window` (any grade; else `DEFAULT_NAT_VENT_RATE_PER_H` 0.1/h; `nat_vent_gate.resolve_vent_rate`) | floor-imminent physics: Newton `hours_to_threshold = ln((indoor - outdoor) / (floor - outdoor)) / rate` against `MIN_VIABLE_NAT_VENT_HOURS` (see §17 "Start veto: the heat-side guards") |
| TOU bank lead (§Time-of-use) | `k_active_heat` / `k_active_cool` (and `k_passive`; `confidence` gates the away/vacation depth and the leak/house-model lead) | `lead = delta_t / |rate| * 60 * 1.3` clamped `[30, 240]`, leak-aware with `k_passive` and the forecast outdoor at the schedule start (§5b, Issue #1517); `default_tou_lead_minutes` without a rate |

**v4 rates** (`predictor_v4.control_rates`): the gain of one hour of continuous heat (cool) measured by rolling the model's own integrator from a settled room with no leak and no sun, i.e. including the hidden-mass lag (about 0.8 of the heater gain `q_h` on the fitted Zone 1 house); `k_passive = -a_o`. **No usable primary fit** (confidence `none`, no model, or an engine without control support): the rate keys read `None` / confidence `none` (`CONTROL_BLANK_MODEL`) and the path is `_build_predicted_indoor_future(..., thermal_model={})`: every row above then follows its own "no model" line, and the log says so once per episode. The comparison (shadow) engine is never read. Full design: [Prediction Engines Spec](prediction-engines-spec.md#control-feed-r6b).

**One story across surfaces (Issue #1230 R6 cards, X6/X7).** The plan list ("Next 24 hours"), the open step's "until about X", the close step, the Next Action card and the briefing's Windows row are all built by one timeline pass, and that pass judges window periods on the SAME rates the decisions read: `TimelineLive._snapshot()` hands it `control_thermal_model()` (v3 primary: v3's own model; usable v4: v4's scalars over it; v4 still learning: blanked, so the engine's own recommendation stands, unvalidated and graded low), never v3's learned rates behind a v4 primary's back. A window-open step kept by the latch after its close moved earlier (`_merge_latched`) has its "until about X" re-worded to the period's current close (`_refresh_open_until`), so a done step no longer says 4:46 PM while the close step says 11:00 AM. The plan's list may close a period EARLIER than the engine's `_nat_vent_cutoff` (its own simulation validates the span) but never later. **Time-of-use bank time.** The window start the surfaces show (`TOUPhaseResolution.precondition_start`, e.g. "14:24 precool_start", also the Next Automation card: "Pre-cool for TOU schedule (68F)") is the time the thermostat is told the bank setpoint: a 5-minute check (`coordinator._async_five_minute_check`) re-resolves and applies the bank as soon as the cached resolution says banking has not started and the window has opened, so the bank opens within five minutes of the shown start instead of at the next 30-minute cycle (up to 30 minutes late: the house was not banked when the peak arrived). The check writes only the bank setpoint, never the comfort setpoint first. **One write per cycle while banking (Issue #1393).** The same holds for the 30-minute cycle: when the cycle's resolved phase is Home/Guest `PRECONDITIONING`, the coordinator tells `apply_classification()` (`tou_bank_owns_setpoint=True`, from `tou.bank_owns_setpoint()`) that the bank owns the setpoint, so the comfort band edge is not written and `tou.async_apply_bank()` writes the bank target once (cool: 68, not 76 then 68; heat: 76, not 68 then 76). The skip is honoured only when the shared gate is `PROCEED` and no door/window or blower hold applies, i.e. exactly when `apply_tou_precondition()` is guaranteed to write; the intended band is still cached for the reactive comfort check, and the ODE ceiling guard is unchanged. Every cycle inside the window still re-asserts the bank target (the #590 Finding D rule that a command is never deduped is untouched: it forbids suppressing a repeat of the same command, not writing a value that would be contradicted in the same second). Window start: the first PRECONDITIONING cycle (or the 5-minute check) writes the bank target, no comfort write first. Window end: the phase leaves PRECONDITIONING at the cost-window start, so the cycle writes the comfort band once and the TOU step writes nothing (no bank-then-comfort pair). **Home/Guest bank end on time (Issue #1405):** that band write used to wait for the next 30-minute cycle (up to 30 minutes into the expensive period, still cooling to the floor or heating to the ceiling); a precise timer (`tou._arm_home_end`, the Home/Guest mirror of the Away/Vacation T_start timer, armed from `tou._sync_away` while the Home/Guest phase is PRECONDITIONING, keyed by schedule/start/mode, cancelled when the phase is no longer a Home/Guest bank, on an occupancy change and on unload, re-armed by the first cycle after a restart) runs `tou._fire_home_end` at the start: it re-resolves (phase NONE) and runs the regular cycle's `apply_classification()` pass, the same write the next cycle made, only on time. **The write normally keeps the bank's mode:** right after a cool bank the comfort-edge settling guard (§6f, #1073) holds cool, so the write is cool 76 F and the AC stops; after a heat bank it is heat 68 F and the furnace stops. (This holds on a thermostat that reports no `hvac_action` too: every accepted bank write, even one in the mode already armed, is a 'ran' record for its side, Issue #1416. Once `comfort_family_recency_window_min` has passed since the last bank write, the nearer edge is armed as usual.) Same mode and number the next cycle wrote before. It writes nothing when the thermostat does not hold the bank (`tou._holds_bank`: deferred or replaced), during start-up coalescing, or when occupancy is no longer Home/Guest. Every other write is unchanged; the next cycle re-asserts the band as always. Pinned by `tests/test_tou_home_bank_end_1405.py` and the goldens `tou_home_cool_bank_ends_on_time_1405` / `tou_home_heat_bank_ends_on_time_1405` (no-`hvac_action` variants: the pending goldens `tou_home_cool_bank_ends_no_hvac_action_1416` / `tou_home_heat_bank_ends_no_hvac_action_1416`, and `tests/test_tou_bank_ran_record_1416.py`). **Away/Vacation (Issue #1395)** take the same rule: `apply_classification()` does not write the setback band (for example cool 82/85 with default settings) when the cycle's phase is PRECONDITIONING, and `apply_tou_away_vacation_precondition` writes the split-delta target once. The skip is `AutomationEngine._tou_bank_skips_band_write()` (also false while a door/window pause, a settled-open sensor or a blower hold applies). Classification passes from other call sites (briefing, fan-off re-assert, startup coalesce, dashboard Resume, `comfort_family_temperature_check`, `_apply_current_scheduled_state`) are not followed by the TOU step and keep the plain band write; the 5-minute bank check (`_async_five_minute_check`) now also re-banks while the phase IS PRECONDITIONING and the thermostat does not hold the bank (`tou._holds_bank()`: mode equals the bank's mode and setpoint within 0.6 F of the target), so a comfort edge left mid-bank is corrected within five minutes from the thermostat's own state and a healthy bank is never rewritten. Each bank write (Home/Guest and Away/Vacation) cancels the 5-minute follow-up that every action schedules, which used to re-run the cycle and re-send the same bank target every five minutes for the whole bank (`_cancel_classification_revisit()`, the #96 Root Cause E / #1363 rule). The held-check reads three kinds of device in order: a single setpoint (`temperature`) in the bank's mode; a range-only device (`target_temp_low`/`target_temp_high` and no single setpoint), whose edge for the bank's mode (cool = high edge, heat = low edge) must be at the target while the device is in the bank's mode or `heat_cool`/`auto`; and a device that reports neither, for which the answer is whether our last bank write in this window was accepted (`tou._bank_written`, keyed by schedule and window start), so it is written once, not every five minutes. **Away/Vacation holds (Issue #1395):** the shared scheduled-band gate answers `DEFER_OCCUPANCY` first for Away/Vacation, which used to hide every hold below it from the Away/Vacation bank; `_tou_gate_ignoring_occupancy()` now asks it with the occupancy check removed, so the Away/Vacation bank defers on a manual override, a door/window pause, nat-vent or whole-house-fan ownership exactly as the Home/Guest bank does (and the cycle's setback band is written as before when it defers). Pinned by `tests/test_tou_bank_single_write_1393.py` (including the AST test that the regular cycle passes the flag and lists every other `apply_classification()` call site), the golden `tou_away_bank_writes_once_1395` and the goldens `r6b_tou_bank_lead_follows_primary__v3`, `r6b_primary_without_a_fit_uses_defaults_tou_lead__v4`, `r6b_tou_bank_lead_follows_primary_heat__v4`.

**What every surface quotes during a bank (Issue #1404).** Occupant view: while the house pre-cools or pre-heats for a high-cost period, every surface says what the thermostat is told and when the schedule band returns, e.g. "Pre-cooling to 77°F until the 4:15 PM high-cost period, then the Away band widened to 60–83°F until 9:00 PM". Before, the chart drew the bank (in the #786 shape, the target on the OPPOSITE edge: 77–80) while Status, the briefing, Next Action, Next Automation, the plan list and the reading cards quoted the schedule band (cool 80, so the hallway card said "Climate Advisor wants 80°F" while CA cooled to 77). ONE display resolver, `ClimateAdvisorCoordinator.current_hold(now)`, returns a `CurrentHold` (`current_hold.py`): `band` (the hold), `schedule_band` (`AutomationEngine._resolved_comfort_band()`: home, sleep, Away or Vacation), `bank` (`TouBankHold`: target, mode, `ends` = the period's start, `period_end` for Away/Vacation) and `after_band` (`resolve_active_band()` at `ends`, with the Away/Vacation `expansion_f`). A bank owns the setpoint (control: `tou.bank_in_force()`, read by the display `tou.bank_hold()`) when the cached phase is `PRECONDITIONING`, `precondition_start <= now < schedule_start`, and `AutomationEngine.tou_bank_gates_pass()` (no unconfirmed change, then `_tou_bank_skips_band_write(True)`: no override, door/window pause, nat-vent / whole-house fan, settled-open sensor, blower session) - exactly when the bank write lands. The bank band (`tou_bank_band()`): pre-cool ceiling = target, floor = min(schedule floor, target); pre-heat floor = target, ceiling = max(schedule ceiling, target) (the timeline's own segment overlay). The one sentence is `hold_sentence()`. Readers: the Status branch (`status._automation_status_core`, falls back to the old "pre-cooling — TOU high-cost period (ends ...)" only when the hold cannot be resolved; a deferred bank falls through to the normal branches), `active_thresholds_for()` (status API `ca_target_heat/cool`, the Heat/Cool Threshold sensors, context `tou_bank`, in `DISPLAY_BAND_CONTEXTS` and not in the selector's `BAND_CONTEXTS`), `status.next_action()` ("Nothing needs you: pre-cooling to ..."), `status.next_automation_action()` (a candidate at `ends`: "High-cost period starts — back to the comfort band 66–78°F"; not a timeline step, so the plan's steps are unchanged), the briefing (HVAC Mode row "Cool at 77°F until the 4:15 PM high-cost period, then ..." and a first "Now:" line in Today's Steps; a bank opening or ending is a briefing drift trigger), the REST `current_hold` field (status and timeline bodies; the plan list's "Now" row) and the chart (`chart.display_band()`: bank hours drawn as the hold, the current hour as the schedule band while the bank is deferred). The 5-minute bank check and the Away/Vacation period-start timer re-render the cached Status / Next Action / Next Automation fields (`status.refresh_plan_cards`). **Display only - the decisions are unchanged:** `_resolved_comfort_band()` stays the schedule band, and its callers keep it: decision paths `_set_temperature_for_mode` restores, `_comfort_restore_family`, `preview_comfort_family` (override adoption), `_remote_band_edges` (offset cap), `target_band.comfort_band_now` (incident detection), `_emit_engine_incident` and `_append_mode_change` (records), `TimelineLive._apply_direction_veto` (the window rule judges the occupant's band; no bank coexists with an open window). `target_band.build()` keeps the #786 shape and still feeds the prediction curve, chart_log `lower`/`upper` and the v4 plan. A past bank's history view draws the hold since 0.9.6: each chart_log row also records the band the chart drew when it differs (`hold_lower`/`hold_upper`, Issue #1406, from `chart.display_band()`; see [Chart State Log Spec](chart-log-spec.md#hold-fields-issue-1406)); rows from before 0.9.6 keep the #786 shape. **The Comfort Score during a bank (Issue #1407, decision C22, reversible)** counts a minute only when indoor is outside BOTH the hold and the schedule band (each past the thermostat's swing): `_comfort_score_bank_bands()` reads the control source `tou.bank_in_force()` and builds the hold with the pure `tou_bank_band()` (pre-cool [min(floor, target), target], pre-heat [target, max(ceiling, target)]) over `_resolved_comfort_band()`, never the display resolver. A pre-cool pulling the house from 74 F toward 68 F (inside 68-76) is not a violation; a house outside both is. On the cached #786 band an Away pre-heat to 63 F read 60-63, so 70 F counted. A deferred bank and every other hour keep the cached band. Score only: it writes nothing, and `tests/test_comfort_score_tou_bank_1407.py` pins its single caller (`comfort_score.track`). **Occupancy change inside a bank window (Issue #1409).** Occupant view: leaving during a home pre-cool used to write the Away setback (cool 80: the AC stops) and then, at the next 5-minute check, the Away bank (cool 77: it can restart), a short cycle (heat mirror 76 -> 60 -> 63; coming home 63 -> 68 -> 76, Home <-> Guest the comfort restore then the bank). Every occupancy CHANGE now runs its engine handler through `occupancy.run_handler()` (the toggle, the delayed away timer), which sets `AutomationEngine._occupancy_change_in_progress`; at the handler's single band write (`_apply_occupancy_away_vacation_decision`'s setback, `_apply_occupancy_home_decision`'s restore) `_bank_takes_occupancy_write()` asks `coordinator.tou.occupancy_bank_write()`: re-resolve for the new occupancy, and if a bank is in force for it (the control source `tou.bank_in_force`: PRECONDITIONING, inside the window, `AutomationEngine.tou_bank_gates_pass()`; the display resolver `current_hold()` reads the same function through `tou.bank_hold`, never the reverse), not during start-up coalescing, write it via `tou.async_apply_bank()`; when that wrote AND the thermostat accepted it (`HvacCommandResult` EXECUTED or UNCONFIRMED, the `tou.async_apply_bank` test), the band write is skipped (one write); a failed or rejected bank write falls back to the band. The occupancy-change marker is a context variable (`AutomationEngine.occupancy_change()`), so a concurrent coroutine calling the same handler while the change awaits (a cycle's reapply, a timer) never takes the bank path. The Activity records say what was sent: `occupancy_setback` gains `tou_bank`, `target_f`, `hvac_mode`, `outcome` and a note, and `occupancy_comfort_restored` reports the bank's mode and target with `tou_bank`. Otherwise, or on any fault, the band is written as before. Every other caller of the occupancy handlers (the cycle's DEFER_OCCUPANCY reapply, the period-start timer, bedtime / pre-cool / restore redirects) never sets the flag. Pinned by `tests/test_occupancy_change_bank_1409.py` and the pending goldens `tou_home_cool_bank_owner_leaves_1404` (cool 77 once at 15:40) and `tou_away_heat_bank_home_return_1404` (+ `_surfaces`, heat 76 once).

**Around the bank (review mirrors).** After a Home/Guest bank the occupied, awake briefing HVAC Mode row quotes the family the selector armed (`CurrentHold.family`, from `_last_resolved_family`; asleep, away or unresolved: the day's mode), so a pre-cooled house answered with heat 68 (once the settling guard's window has passed) reads "Heat at 68°F", not "Cool at 76°F". During the Away/Vacation widened period (`[schedule_start, window_end)`, `expansion_f`) the briefing quotes the live band (cool 83, not 80), the chart draws it (`chart._widened_band`: the selector's rule, cool widens the ceiling, heat lowers the floor; the hour in force follows `now`), and the timeline keeps the period's end step while the period runs (both widening steps are live steps) with Next Automation labels "High-cost period starts — setback widens to …" / "High-cost period ends — setback back to …". P8 already compared those surfaces against the widened band (the resolver includes `_tou_av_expansion_f`); it did not report them because no golden ran into the widened period and the chart reader skips the hours next to a band change (steady-stretch gate). A probe into the period reports the briefing (80 vs 83), so the reader was left unchanged. Write counts and values are those of #1393/#1395 (`tests/test_current_hold_1404.py` AST-checks that only display functions read the resolver). Pinned by `tests/test_current_hold_1404.py`, `tests_ha/test_tou_bank_surfaces_1404.py`, `tests/ui/tou-bank.spec.js` and the pending goldens `tou_home_cool_bank_prefer_savings_surfaces_1404`, `tou_home_heat_bank_prefer_savings_surfaces_1404`, `tou_away_heat_bank_surfaces_1404`, `tou_vacation_cool_bank_surfaces_1404`.

**High-cost periods, comfort periods and Off while away (Issues #1983, #1984, #1985, #2004).** The briefing's HVAC Mode row, written while someone is home and awake, quotes `CurrentHold.band` when a Lower / Off period or a comfort period moves the band; outside one it is the normal awake temperature. The chart's Away / Vacation hours (`chart_setback.setback_band`) and the plan's away high-cost steps (`TimelineSnapshot.tou_av_band`) follow `select_comfort_band()`'s order: widen the setback for the period, hold an edge that is Off at the safe temperature, then bound the band by the safe temperatures. A plan step is left out when the period changes nothing.

**Away/Vacation split on the thermostat's step, frozen per window (Issue #1410, decision C23).** Occupant view: an empty house pre-cooling for a high-cost period was told cool 77.3875 °F, then 82.6125 °F at the period start, and the value crept every cycle as the indoor reading changed (the thermostat rounded each its own way, and each change was another distinct write). `scheduler.resolve_tou_away_vacation_phase()` now snaps the bank target (setback edge -/+ half the capped drift) and the widened edge (edge +/- half) to the thermostat's own step in its unit (`scheduler.quantize_split_delta()`; step = `own_write_echo.resolve_step(target_temp_step, temp_unit)`, read from the climate entity by `coordinator.readings.thermostat_step()`; 1 °F or 0.5 °C when the thermostat advertises none; nearest, half-up), and `expansion_f` is the distance from the edge to the snapped widened edge, so edge + expansion is on a step. The lead time is computed from the snapped depth. The split is frozen when its window opens: the first resolution with `precondition_start <= now < window_end` is kept on `tou._away_frozen` (`tou._freeze_split`, INFO log "Away/vacation TOU split frozen for window") and passed back as `frozen`; while its `split_key` (schedule id, window start and end, mode, occupancy, setback edge, step, unit) matches and the period has not ended, the resolver reuses its target, `expansion_f` and `precondition_start` (`frozen=True`) instead of re-deriving them from the live indoor reading. The freeze is dropped at the period end, on an occupancy change (Home/Guest clears it; Away <-> Vacation changes the key), and when the schedule, the setback edge or the step changes. No TOU state is persisted, so after a restart the first cycle re-derives the split once (from the reading then) and freezes that. Example (setback cool 80 °F, k_passive -0.1, outdoor 90 °F, a 4.75 h period, no step advertised): indoor 79 °F gives cool 77 for the whole bank and cool 83 for the whole period, while 0.9.5 sent 77.3875, 77.15, then 82.6125 down to 82.1375 as the house cooled and then drifted. The 0.6 °F hold check (`tou._holds_bank`) is unchanged. The cycle summary's `capped_delta_f` reports the told split (depth + widening). Home/Guest banks (`resolve_tou_phase()`, target = the configured comfort edge) are not snapped or frozen. Reversible: drop the `quantize_split_delta()` call and the `frozen` argument. Pinned by `tests/test_tou_av_split_1410.py`, `tests_ha/test_tou_av_split_frozen_1410.py` and the pending golden `tou_away_cool_bank_frozen_for_window_1410`.

### 5c. Predicted Temperature Graph — Physics Path

From Issue #114, when the thermal model has confidence ≥ `"low"` and `k_passive < 0`, the dashboard temperature forecast uses the ODE analytical solution to simulate future indoor temperatures instead of simple ramp interpolation:

```
T(t+dt) = T_outdoor + (T - T_outdoor) * exp(k_p * dt) + (Q/k_p) * (exp(k_p * dt) - 1)
```

`_simulate_indoor_physics()` in `indoor_prediction.py` implements one ODE time step. `_build_predicted_indoor_future()` drives the simulation forward through the schedule, switching `Q` between `k_active_heat`, `k_active_cool`, and `0` depending on the HVAC mode in each period.

`_build_predicted_indoor_future()` accepts `occupancy_mode` (default `OCCUPANCY_HOME`) and `classification` parameters. It pre-computes the band schedule once via `compute_target_band_schedule()` before iterating forecast hours. This means the predicted indoor curve uses the same sleep setpoints as the automation engine, and correctly targets setback temperatures on away/vacation days. Vacation mode propagates setback to all forecast days; away mode applies setback to today only.

**Nearest-edge arming in the predicted curve (Issue #1067), heating direction only:** the real thermostat defends whichever comfort edge the house is outside of (`decide_comfort_family()`, `docs/comfort-edge-selection-spec.md`), not just the day-level mode. On a cool mild morning (day mode `off`) that starts under the floor, the engine heats; before #1067 the curve instead drifted down with `Q=0`. Per forecast hour on the **physics path** (hours that use the ODE; the leaf is not called on setpoint-schedule fallback hours), `_build_predicted_indoor_future()` calls the same pure leaf with the running ODE state (`_t_current`), that hour's band edges from the displayed band schedule (no band math duplicated), and `COMFORT_MIN_ARMING_MARGIN_F`. Only a **below-floor breach** overrides the day mode: heat mode, the floor setpoint and `k_active_heat` are used. Inside the band the day-mode behaviour is unchanged (an armed edge exerts no force there in the ODE). **The above-ceiling (cooling) direction of this function is deliberately unchanged and stays day-mode driven** (the curve is never clamped at the ceiling). **However, downstream outcomes are NOT unchanged:** after a morning floor-heating the curve's later hours start from the floor instead of drifting below it, so they are higher. The same curve (`last_predicted_indoor`) feeds the ODE ceiling guard (`decide_ode_ceiling_guard`, with the 1.0 F bridge tolerance, section 6c), which may therefore predict an afternoon ceiling breach sooner or for the first time (measured example: band 70/75, k_passive -0.12, k_solar 0.3, outdoor peak 78, mild `off` day starting below the floor: before, `NO_BREACH_PREDICTED` with max about 74 F; after, `STANDING_BY` with max 75.6 F; hotter days breach roughly 1.5-2 h earlier). This is deliberate and more realistic (the real thermostat does heat). It also shifts the nat-vent plan cutoff, the briefing, the chart-log archive and control_quality `prediction_error`. Pinned by `tests/test_predicted_indoor_arming.py::TestCeilingGuardOutcomeShift`. The leaf is not applicable, so the day mode stands, in open-window (nat-vent) hours and during an active TOU precondition window. Documented divergences: (a) the **settling guard** (Issue #1073) is left disabled (`recency_window_min=0`), because a forecast has no equipment-run clock; (b) the setpoint-schedule **fallback** path (no calibrated model) is unchanged. Mirror not yet fixed (tracked in Issue #1079): `chart_data.walk_forward_regime()` still uses the day-mode-only shape.

**No gate bridge (removed in Issue #1512):** earlier versions promoted `k_vent_window` to stand in for an unlearned `k_passive` (Issue #126 Phase A). The open-window rate is not the closed-house leak rate, so that stand-in overstated the leak and mis-shaped the forecast. `physics_eligibility` now needs a real closed-house `k_passive < 0`; it returns `(eligible, k_passive)` (the `via_bridge` third value and the `k_passive_via_bridge` flag were removed in Issue #1512). `_build_predicted_indoor_future` has no bridge branch and `operation_timeline.model_rates` does not promote `k_vent_window`. Window-open forecast hours still use `k_vent_window` as the window rate. A home without a closed-house rate yet uses the ramp fallback below until passive windows or the duty-balance fit (§5e-vi) learn one.

| Install state | k_passive | Physics eligible? |
|---|---|---|
| Fresh — no data | `None` | No — ramp |
| Only ventilated observations | `None` | No — ramp (no bridge) |
| Closed-house rate learned (passive windows) | valid, `< 0` | Yes — when either grade is above `"none"` |

**Fallback (ramp interpolation):** When model confidence is `"none"` or `k_passive` is unavailable/non-negative, the legacy ramp path runs:

| Condition | Ramp Duration |
|---|---|
| No model data | Default 30-minute ramp |
| Model available (legacy path only) | `ramp_hours = temp_delta / rate`; minimum 15 minutes; computed by `_compute_ramp_hours()` |

`_compute_ramp_hours()` uses whichever rate applies to the transition direction (heating rate for rising ramps, cooling rate for falling ramps).

### 5d. Dynamic Target Band — `compute_target_band_schedule()`

From Issue #119, the chart's "Target Band" overlay is no longer two static scalars. `get_chart_data()` calls `compute_target_band_schedule()` once (pre-computed before the loop) to produce a time-series `[{ts, lower, upper}]` covering every forecast hour, and passes this as `target_band` in the API response.

**Function signature:** `compute_target_band_schedule(hourly_timestamps, config, occupancy_mode, now, thermal_model=None, classification=None, ...) → list[{ts, lower, upper}]`

**Per-timestamp band logic:**

| Occupancy / time condition | lower | upper |
|---|---|---|
| Away — today only | `setback_heat` | `setback_cool` |
| Vacation — **all forecast days** | `vacation_heat` if set, else `setback_heat − VACATION_SETBACK_EXTRA` (Issue #1347) | `vacation_cool` if set, else `setback_cool + VACATION_SETBACK_EXTRA` |
| Home/guest — pre-wake (`h_n < wake_h`) | `sleep_heat` | `sleep_cool` |
| Home/guest — wake ramp (2h linear) | Interpolates `sleep_heat → awake_heat` | Interpolates `sleep_cool → awake_cool` |
| Home/guest — awake (`wake_h+2h ≤ h_n < sleep_h`) | `awake_heat` | `awake_cool` |
| Home/guest — sleep ramp (1h linear) | Interpolates `awake_heat → sleep_heat` | Interpolates `awake_cool → sleep_cool` |
| Home/guest — post-sleep (`h_n ≥ sleep_h+1h`) | `sleep_heat` | `sleep_cool` |
| Away — **future days** (tomorrow+) | Normal home/guest schedule (assumes return) | Same |

**No `setback_modifier` parameter (Issue #1076):** `compute_target_band_schedule()` no longer accepts or applies the trend `setback_modifier`; the away/vacation setback edges are the raw config values, identical to `select_comfort_band()` (the engine never applied the modifier to those edges either, verified by grep in section 5). Earlier text saying the chart added it to both setback edges is superseded. The modifier is consumed only by pre-cool (`pre_cool_target`, passed in by the caller).

**Vacation scope:** Vacation mode applies deep setback to **all** forecast days (today and future), not just today. This reflects that a vacationing household is away for the entire forecast window. Away mode applies setback to today only (assumes a return by tomorrow).

`awake_heat`/`awake_cool` = `comfort_band.awake_comfort_edges()`: `comfort_heat`/`comfort_cool`, widened by `CEILING_ESCALATION_SAVINGS_MARGIN_F` on both sides when `aggressive_savings` is on (Issue #1087) -- the same helper `select_comfort_band()` arms, so the chart, the predicted-indoor curve and the thermostat agree. Away/vacation/sleep bands are never widened by it. The daily briefing is also a consumer of this helper (Issue #1091), so the temperatures it quotes for the awake home band match the chart and the thermostat.

**Comfort periods (Issue #2004):** the awake edges are worked out per timestamp, because a comfort period (`comfort_periods.comfort_setting(config, key, at=ts)`) can replace `comfort_heat`/`comfort_cool` for some hours. Hours ahead are known only for a schedule helper; any other on/off entity that is on now is taken to stay on until midnight.

**Start early (Issues #2004, #2008, #2054):** `early_start.resolve_early_start()` answers when heating or cooling must start to be at the band of a set time by that time (the time-of-use lead estimator, 30-240 min; without a confident model a fixed lead: 45 min, or 120 for radiators and room heaters and 180 for underfloor when heating). `early_start_live.EarlyStartLive` (`coordinator.early`) resolves it every cycle and at the start itself. For a wake-up it asks `schedule_times.coming_wake_up()`: the awake schedule's coming one, else the plain wake-up time, with a held change counted once the bedtime that releases it lies before that wake-up. Leads are real minutes (UTC), also on a night the clocks change. `select_comfort_band(at=)` moves only the needed edge, through `comfort_periods.early_edges()`, so the chart, the plan and the thermostat read one answer; after an early wake-up start the chart keeps the band open during its two-hour morning ramp. Precedence, highest first: away / vacation (never planned), manual change, doors, windows and outdoor-air fans, fireplace hold, a high-cost period set to Lower / Off (the start moves to its end), an overnight pre-cool for that night (no early start), then the early start. A time-of-use bank keeps its own write. A comfort period's running start holds on for one minute past the set time (`HANDOVER`), so a refresh in the instant before the schedule helper reports on does not write the normal temperature in between.

**Arrival window (Issue #1981):** while nobody is home and a window is in reach, `ArrivalSpan(start, earliest, until)` covers the hours from the resolved start to the window's end plus `arrival_grace_minutes`. A covered hour reads the home band (comfort or sleep) instead of Away / Vacation in `select_comfort_band(at=)`, so the chart, the plan, Status and the thermostat agree. Before the earliest time the band is the one of the earliest time (a warm-up over the wake-up aims at the comfort temperature). The start is `resolve_early_start(for_arrival=True)`'s, at most 240 min ahead; without a confident model its fixed lead grows with the degrees to make up (`arrival_lead_minutes()`: heating 15 min/°F forced air, 60 + 20/°F radiators and room heaters, 120 + 20/°F underfloor; cooling 18/°F; never below Start early's fixed lead). While it runs, `comfortable_at` counts only the per-degree part from now. A window that opens inside a high-cost period set to Lower / Off aims at the period's start; inside the period the period's own band holds. A time-of-use bank is not planned while a covered hour holds comfort.

**Night-owl schedule normalization:** When `sleep_time < wake_time` (e.g., sleep=01:00, wake=09:00), the schedule wraps past midnight. The function normalises by adding 24 to `sleep_h` (making it e.g. 25) and computing `h_n = h + 24 if night_owl and h < wake_h else h` for each timestamp's local hour. This maps all timestamps onto a continuous `[wake_h, sleep_h]` number line regardless of the midnight boundary.

**Sleep temperatures (Issue #2058):** the chart's sleep edges are `temperature_setting_f(config, "sleep_heat" / "sleep_cool")`: the configured value within the safe temperatures, else 64 / 72 °F. That is what `select_comfort_band()` arms and what the briefing quotes. `thermal_model` stays in the signature for existing callers and is not read.

**Notes:**
- HVAC-off days (warm/mild) still display the full target band. The system actively monitors and will engage heating or cooling if indoor temperature wanders outside the target range.
- The chart layer was renamed from "Comfort Band" to "Target Band" in Issue #119 to reflect that the band now varies over time.
- `_build_predicted_indoor_future()` pre-computes the band schedule once via `compute_target_band_schedule()` before iterating forecast hours (Issue #119 Phase 2 fix for B3 — eliminates redundant per-hour recomputation).

**External exposure — `sensor.climate_advisor_target_temperature` (unique id `<entry_id>_effective_target_temp`; the entity id follows the zone title and install language, Issue #1341) (Issue #998, removed the Issue #993 nat-vent-only variant in Issue #1001):** the always-populated effective target temperature is exposed via this sensor, computed once per cycle in `_async_update_data()` via `target_band.effective_target_now()` (3-tier priority: HVAC setpoint → WHF/fan cycling target → passive comfort-band edge) and stored as `ATTR_EFFECTIVE_TARGET_TEMP` on `coordinator.data`. Unlike the narrower nat-vent-only sensor it replaced, this value is never `None`/unavailable during normal operation, regardless of which mechanism (or none) is currently active. **Observe-only (Issue #1345):** tier 1 is the thermostat's live `temperature` attribute whenever its mode is not Off, so with the Automation switch off this sensor mirrors whatever setpoint the occupant's own controller wrote, not a value Climate Advisor computed. It also shows the commanded value (target + offset) on a remote-sensor offset night. Unchanged by design; use the threshold sensors below to graph Climate Advisor's own band.

**External exposure — Heat Threshold / Cool Threshold sensors (Issue #1345):** `sensor.<zone>_heat_threshold` and `sensor.<zone>_cool_threshold` (unique ids `{entry_id}_heat_threshold` / `{entry_id}_cool_threshold`, on the zone's device) report the band edges in force: heat = `floor`, cool = `ceiling` of ONE `resolve_active_band()` call, assembled by `current_hold.active_thresholds_for(coordinator)`. The status API's `ca_target_heat` / `ca_target_cool` read the same function, so the sensors and the API cannot disagree (parity test `tests/test_threshold_sensors_1345.py`). Native °F, `device_class: temperature`, `state_class: measurement` (HA converts to the system unit and keeps long-term statistics), `entity_category: diagnostic`, enabled by default. Read live on each state write (every update cycle and after CA's own refreshes), not from `coordinator.data`. Attributes: `context` = `ComfortBand.context`, one of `comfort`, `prefer_savings` (awake band widened by Prefer Savings), `sleep`, `away`, `vacation`, `tou_expansion` (away/vacation band widened for a TOU high-cost window), set by `select_comfort_band()` in the same branch that picks the edges; `provisional` = True before the first classification, when the edges are the `fallback_edges_without_classification()` placeholder (context `sleep`/`comfort` by the clock) and nothing is armed with them. They are band edges only: the overnight pre-cool ceiling, TOU pre-conditioning targets, the remote-sensor offset, the arming margin and the thermostat swing are not shown. Unlike Target Temperature they never read the thermostat, so in observe-only they show what Climate Advisor would hold.

**Per-hour k selection — ventilation wiring (Issue #126 Phase 2C):** For forecast hours where `classification.windows_recommended=True` and `local_ts.time()` falls in `[window_open_time, window_close_time)`, the ODE uses `k_vent_window` as the effective decay rate instead of `k_passive`. `k_vent_window` is the **total** measured k during ventilated conditions (not an incremental addend) — so it replaces, not supplements, `k_passive`. Gate bridge guard: when `_k_passive_via_bridge=True` (k_passive was `None` and k_vent_window was already promoted to proxy k_passive for all hours), per-hour substitution does not fire — k_vent_window is already in play for the entire forecast and double-substitution would be incorrect. During sunny window-open hours, the combined ODE is `dT/dt = k_vent_window*(T_out − T_in) + k_solar*solar_factor`; for a thermally inert home (k_vent_window ≈ 0) this reduces to `dT/dt ≈ k_solar*solar_factor`, correctly predicting solar-driven warming even with windows open.

### 5e. Thermal Model v3 — Observation Types (Issue #121)

The thermal model collects observations from six parallel observation types, not just
HVAC heat/cool cycles. Multiple observation types can run concurrently in a
`_pending` dict keyed by obs_type string.

**Restart mid-run (Issue #1437):** A heating or cooling run in progress during an HA restart or zone reload teaches the thermal model only from the part after the restart, by design (Issue #1437). In-flight observations (`coordinator.observations._pending`) live in memory only and are never persisted; after the restart the Issue #96 late start (`day_record._async_start_late_session`) opens a fresh observation from startup. The pre-restart part is never fitted because the thermostat keeps running while HA is down and Climate Advisor cannot see whether the run stopped and restarted in the gap, so a curve fitted across it would be invalid: a shorter clean observation beats a longer contaminated one. Non-HVAC decay observations restart on the next poll if their conditions still hold.

| Type | Trigger | Measures | Min samples |
|------|---------|----------|-------------|
| `hvac_heat` | hvac_action=heating | k_active_heat (pooled cycle model; never k_passive) | cycle ≥ 3 min, ≥ 3 sensor steps |
| `hvac_cool` | hvac_action=cooling | k_active_cool (same) | same gate |
| `passive_decay` | HVAC off, fan off, windows closed, \|ΔT\| ≥ 3°F | k_passive | 30 |
| `vent_window_decay` | Window open, fan/WHF off, HVAC off | k_vent_window | 20 |
| `vent_fan_decay` | Window open, fan/WHF on, HVAC off | k_vent_fan | 20 |
| `solar_gain` | HVAC off, fan off, windows closed, T_in > T_out, daytime | k_solar | 20 |

> **Issue #587** retired the old `fan_only_decay` type (fan on, windows *closed* →
> `k_vent`) and split the old `ventilated_decay` type into `vent_window_decay` (window
> open, fan off) and `vent_fan_decay` (window open AND fan/WHF on). The bare `k_vent`
> field no longer exists. Both new types share `THERMAL_VENT_MIN_SAMPLES = 20` and
> `THERMAL_VENT_MIN_SIGNAL_F = 0.3` (`const.py`), driven by a single shared
> `_VENT_SPLIT_TYPES` table in `coordinator.py` rather than parallel per-type logic.

**No plateau guard (Issue #1512):** the old post-run decay requirement is gone; a run is committed or rejected with a code at the off edge (§5e-vi).

**ODE (v3)**: `dT/dt = (k_passive + k_vent_eff)*(T_out - T_in) + k_solar*solar_factor + Q_hvac`
where `k_vent_eff = k_vent_window` when a window is open, `solar_factor` = sinusoidal 0→1→0
over daylight hours (8–18 local), `Q_hvac = ±k_active` when HVAC is driving toward setpoint.
`k_vent_fan` is learned and displayed (`get_engine_status()`/`get_thermal_model()`) but is
**not** wired into this ODE — a deliberate Issue #587 scope boundary, not an oversight; see
the Engine Visibility section of `docs/thermal-model-v3-spec.md`.

**Confidence grades**: `confidence_k_passive` is graded independently of `confidence_k_hvac`, from `observation_count_passive` plus the pre-upgrade evidence `rate_prior["k_passive"]["n"] × keep` (`keep` halves per 20 new passive observations, never with time alone) (passive + heat + cool counts for a cache with no prior yet): heat/cool runs never write `k_passive`.
Physics prediction activates when either confidence is > "none", enabling prediction on
homes with passive-only observations (zero HVAC cycles recorded). Grades and the eligibility
rule are computed live from the observation counts by `thermal_confidence.py` (shared with the
diagnostic tools, Issue #1277); they are not stored in the learning JSON.

`confidence_k_solar` is graded from `observation_count_solar` (fixed in Issue #308 — was hardcoded `"none"`):

| Threshold | Grade |
|---|---|
| 0–19 observations | `"none"` |
| ≥ 20 observations | `"low"` |
| ≥ 50 observations | `"medium"` |
| ≥ 100 observations | `"high"` |

`confidence_k_solar` is exposed as an alias key in the dict returned by `get_thermal_model()`.

#### 5e-i. Sampling Cadence — Per-Type Decimation (Issue #122 H1)

The coordinator polls every 30 seconds. Sampling slow decay phenomena at poll rate yields
noise — inter-sample temperature change is dominated by sensor quantisation, not the
signal. A per-type wall-clock gate in `sample()` section A limits how
often a sample is appended to each observation's `samples` list:

| Type | Sample interval | Constant |
|------|----------------|----------|
| `hvac_heat` / `hvac_cool` active phase | Every poll (no gate) | — |
| `passive_decay` | 5 min | `THERMAL_PASSIVE_SAMPLE_INTERVAL_S` |
| `vent_window_decay` | 5 min | `THERMAL_PASSIVE_SAMPLE_INTERVAL_S` |
| `vent_fan_decay` | 5 min | `THERMAL_PASSIVE_SAMPLE_INTERVAL_S` |
| `solar_gain` | 5 min | `THERMAL_SOLAR_SAMPLE_INTERVAL_S` |

The gate timestamp is stored as `"last_sample_time"` in the observation dict. HVAC
active-phase sampling is ungated — fast HVAC dynamics benefit from maximum resolution.
`THERMAL_FAN_SAMPLE_INTERVAL_S` (the old 2-minute gate for `fan_only_decay`) was retired
in Issue #587 — both vent-split types now use the same 5-minute gate as `passive_decay`.

**Convergence**: A 6-hour overnight passive window at 5-min decimation yields ~72 samples
— vs. 720 noise-dominated samples at poll rate. The 30-sample minimum for `passive_decay`
requires roughly 2.5 hours of clean uninterrupted signal to commit.

#### 5e-ii. Rolling-Window Commits (Issue #122 H2)

Long observation windows are accurate but slow to yield a commit. Rolling commits break
each long passive/vent/solar observation into consecutive 30-minute slices. When
`THERMAL_ROLLING_WINDOW_MINUTES (30 min)` elapses since the observation started (or
since the last rolling commit), `_commit_rolling_window()` fires:

1. Requires at least 3 samples in the window.
2. For `passive_decay` and `solar_gain`: requires total indoor ΔT ≥
   `THERMAL_ROLLING_MIN_DELTA_T_F (0.2°F)`. This guards against noise-fitting on
   near-flat data in short windows (< 10 samples).
3. For `vent_window_decay` and `vent_fan_decay`: the ΔT guard is skipped
   (`skip_delta_guard=True`) because the signal guarantee is the indoor–outdoor
   differential (already checked by the observation's trigger condition), not the
   temperature trend.
4. All rolling commits use `force_grade="low"` (EWMA α = 0.05).
5. After commit, the observation is popped from `_pending`. Section B of
   `sample()` restarts it on the next poll if conditions still hold.

**Convergence impact**: Rolling windows yield ~16 `passive_decay` commits per 8-hour
overnight window (480 min ÷ 30 min) vs. 1 commit per full-night window in v2. The model
reaches 5% accuracy in ~4 nights (α = 0.05) vs. ~60 nights before.

#### 5e-iii. Wall-Clock Abandon Timeout (Issue #122 H4)

`vent_window_decay` and `vent_fan_decay` abandon after `THERMAL_DECAY_MAX_WINDOW_MINUTES
(60 min)` if rolling commit has not fired and the signal has not met the minimum ΔT
threshold. Abandon reason logged: `"max_window_elapsed_low_signal"`. This prevents
stale near-equilibrium observations from persisting when a window is left open or the
fan is running with indoor and outdoor temps nearly equal.

`passive_decay` and `solar_gain` do not have this timeout — rolling commits bound their
window length naturally.

#### 5e-iv. `_update_thermal_model_cache()` — E6 Parameter Routing Fix (Issue #122; obs types renamed in #587)

Each committed observation updates the EWMA cache via `learning._update_thermal_model_cache()`.
The observation type determines which cache field is updated. `k_active_heat`, `k_active_cool` and `k_passive` are the exception to "EWMA": since Issue #1512 they are recomputed after every commit and on load as a weighted median of the retained observations (§5e-vi), each weighing half as much per 20 newer observations of its rate, so old values give way to new evidence instead of persisting forever, and never to time alone (Issue #1523). The other fields keep the EWMA:

| Obs type | Updates cache field | Count field |
|---|---|---|
| `hvac_heat` | `k_active_heat` (ageing weighted median, Issue #1512; old run-edge observations carry no `k_passive`) | `observation_count_heat` |
| `hvac_cool` | `k_active_cool` (same, Issue #1516) | `observation_count_cool` |
| `passive_decay` | `k_passive` only | `observation_count_passive` |
| `vent_window_decay` | `k_vent_window`; also `k_solar` when 2-param OLS fires (see §5e-v) | `observation_count_vent_window` |
| `vent_fan_decay` | `k_vent_fan` | `observation_count_vent_fan` |
| `solar_gain` | `k_solar` (from obs `k_solar` field) | `observation_count_solar` |

**E6 fix** (historical, Issue #122): Before Issue #122, the passive-observation branch
incorrectly wrote its rate to the ventilation parameter (`cache["k_vent"]`, the field
Issue #587 later retired). The fix removed that line — passive observations no longer
contaminate the ventilation parameter. Only ventilation-typed observations update their
own `k_vent_window`/`k_vent_fan` field.

#### 5e-v. Adaptive 2-Param Ventilated OLS (Issue #126; `vent_window_decay` only)

`vent_window_decay` observations optionally upgrade from 1-parameter OLS (solving only
`k_vent_window`) to a 2-parameter joint solve (`k_env_vent` + `k_solar`) when solar
conditions during the window provide enough variation to separate the two effects.

**Trigger condition:** At commit time, if
`max(solar_factor across samples) − min(solar_factor across samples) ≥ THERMAL_SOLAR_FACTOR_MIN_RANGE (0.30)`,
`compute_k_env_solar(samples)` runs the 2×2 normal equations:

```
[Σδ²    Σδ·sf ] [k_env ] = [Σrate·δ ]
[Σδ·sf  Σsf²  ] [k_solar]   [Σrate·sf]
```

where `δ = T_out − T_in`, `sf = solar_factor`, `rate = ΔT/Δt` for each sample pair.

**Collinearity guard:** If `|det(A)| < 1e-12`, the solve is skipped and the standard
1-param OLS path runs instead. This protects against numerical instability when `δ` and
`sf` are nearly proportional (e.g., morning window observations where outdoor temperature
and solar position track together).

**Acceptance criteria:** The 2-param result is accepted only if:
- `k_env_vent` passes the same bounds check as `k_passive` (`[THERMAL_K_PASSIVE_MIN, THERMAL_K_PASSIVE_MAX]`)
- `k_solar ≥ 0` (solar must add heat, not remove it)
- R² of the 2-param fit ≥ `THERMAL_MIN_R_SQUARED (0.2)`

**On acceptance:** `k_vent_window` in the EWMA cache is updated with `k_env_vent`
(a cleaner ventilated estimate than the 1-param result, because solar contamination is
removed). `k_solar` in the EWMA cache is updated separately via the same EWMA mechanism.
**On rejection** (collinearity, bounds failure, or low R²): the standard 1-param OLS
result for `k_vent_window` is used and `k_solar` is not updated from this observation.

**`solar_factor` in samples:** From Issue #126, `solar_factor` is recorded in each
`vent_window_decay` sample dict at collection time (not computed at commit time). Old
sample dicts without a `solar_factor` key are treated as `0.0` — the 1-param fallback
fires because `sf_range` will be 0.0 < 0.30.

**Constant:** `THERMAL_SOLAR_FACTOR_MIN_RANGE = 0.30`

**Why adaptive (not a separate obs type):** Ventilated windows are often long-duration
open events. Splitting into separate obs types would require two concurrent windows that
start and stop on the same physical event, complicating the observation lifecycle.
Upgrading the existing `vent_window_decay` observation at commit time keeps the pipeline
simple — the 2-param path is a quality improvement, not a new signal collection mechanism.

**Thermal mass lag:** The clock-based `solar_factor` (sinusoidal, peaks at solar noon) is
an approximation. Real solar heat transfer lags the solar position by 30–90 minutes due
to thermal mass (walls, floors absorbing and re-radiating heat). This approximation is
acceptable because: (a) `k_solar` is used in predictions that integrate over hour-long
periods where lag averages out; (b) the EWMA smoothing (α = 0.05 at "low" grade) further
attenuates single-observation error; (c) a cloud-aware, lag-corrected solar model is
deferred to future scope.

**`fit_solar_phase()` — structured INFO logging (Issue #308):** This method
(`coordinator.py`) estimates `solar_phase_offset_h` from passive-daytime chart_log windows
(regime: HVAC off, fan off, windows closed, local hours 8–20). As of Issue #308 it emits
structured `INFO` log lines at three points useful for diagnosing solar phase offset
learning (Issue #185):

1. **Entry** — total chart_log entries available, date range scanned, and lookback window (2 days or 30 days for backfill).
2. **Window filtering** — count of passive-daytime windows found, or an "offset unchanged" message when zero qualify.
3. **EWMA update** — per-committed-window: observed offset, old→new EWMA value, and window size. Final summary: `N/M windows committed (K rejected)`.

Individual window rejections are logged at DEBUG level with the reject reason.

##### Two-tier fit scheduling (Issue #310)

`fit_solar_phase()` is invoked on two distinct schedules so the EWMA stays current without redundant computation.

1. **One-shot backfill** (`backfill=True`, lookback up to 30 days): runs once on fresh install via `_solar_phase_backfill`, gated by a `backfill_done` flag persisted in coordinator state. This captures the full available chart_log history and produces an initial `solar_phase_offset_h` estimate before the first daily cycle runs.
2. **Periodic daily re-fit** (`backfill=False`, lookback 2 days): gated by `_last_solar_phase_fit_date` (persisted in coordinator state). Runs at most once per calendar day, and only after the one-shot backfill has completed. Each daily run folds the two most recent days of chart_log windows into the EWMA, keeping the phase offset current as new observations accumulate.

The two-tier design avoids re-scanning months of history on every coordinator cycle while ensuring that a newly deployed instance learns a reasonable phase offset from its first day of data.

#### 5e-vi. HVAC Rates — the Pooled Cycle Model and Ageing (Issues #1512, #1516)

*Replaces the Issue #130 commit path (post-heat OLS, stabilization wait, plateau guard, `k_vent_window` proxy), which asked what the room does after the equipment stops, and then a short-lived per-run estimator and a duty-balance fit, both retired. Occupant outcome: every home gets a heating and cooling rate that is never worse than the typical-house default, improves with every informative cycle, says honestly how sure it is, and does not jump at upgrade. Evidence (poc2 backtests): whole-degree sensors with 5-8 minute cycles cannot identify a rate from one run; pooled and gated, they can say "rough" and still beat the default.*

**Model** (`cycle_model.fit_cycles(cycles, mode, prior, now_ts)`, pure; used by the coordinator, `tools/thermal_replay.py --cycles` and `tools/predict_backtest.py`). Per mode, level-mode joint fit over the stored cycles:

```
T_j = a_cycle + q·Q_j + k·K_j + c·C_j(tau)
q            heating/cooling rate while the equipment runs (°F/h; cooling is negative)
k            leak (1/h), reported as k_p_cycle: a diagnostic, never read by a decision
c·tau/60     coast_area_f: °F the room keeps moving after the equipment stops (+ continues, − gives back)
tau          coast timescale, grid 1.5-20 min, profiled
a_cycle      each cycle's own starting level
```

Earlier off-edge tails are superposed back 120 min. Robust loss: Huber IRLS (threshold 1.345·scale), scale `max(1.4826·MAD/√max(dof, 0.2), max(0.3·res, 0.05 °F))` with MAD = median |residual| and `dof = max(N − cycles − parameters, 1) / N` over the N readings (`cycle_model._fit_core`; poc2 `est5`; this line said `0.6·res`, which the code never used). Hampel cleaning: half-window 5 min, at least 5 readings, threshold `max(3.5·1.4826·MAD, 2·res, 0.5 °F)`. Restart rule: after a gap longer than `max(2.5 min, 2.5 × median dt)` drop leading readings deviating more than `max(2·res, 0.8 °F)` from the following 8-min median. Ridge prior on `(q, k, c|tau)`; deff 0.5 (fine sensor), 1.0 (coarse); bounds after the fit.

**Prior** (`typical_prior`, `prior_from_cache`): fresh home `q_heat 8 ± 5 °F/h`, `q_cool −8.83 ± 5.5`, `k −0.03 ± 0.06`, coast area `0 ± 2 °F`. Existing home: its stored rates weighted by their evidence, `n_eff = 0.25 · n · keep` (`rate_prior`; `keep` below). Held fit (Issue #1512 finding 4): when the cycles behind the last usable fit are not in the pool (sensor swap, or the first cycle after a season longer than the store's 90 days), that fit (`cycle_model.held_candidate`: the current `cycle_fit_<mode>` or its `held` copy) is the q prior: `N(q_held, sd_held² / keep)` combined with the typical house, dropped once `keep < 0.01`.

**Evidence displacement** (owner decision 2026-11-11, "Fade only on new evidence"; `learning.apply_cycle_fit`, `thermal_confidence.displaced_keep`): no clock anywhere. `new` = eligible cycles of this fit with `t_on > t_seen` (the newest any earlier fit saw). For the record that was this fit's prior (legacy `rate_prior["k_active_<mode>"]` or `held`): `keep ← keep · 0.5 ** (new / 20)`, or `/ 5` when `|q − prior_q| > 2·prior_sd_q` (contradiction); the other record at `/ 20`. k_passive: `keep ← keep · 0.5 ** (1/20)` per new passive observation. Issue #1512 reopened: `new` is counted in fixed reference cycles, `Σ min(I_j, 5)` (`learning._new_information`: information time-weighted, a 10-minute run = 1; no pool median; no information = a count). Cycle weight in the fit: `0.5 ** (ΣI_newer / (20 · I_j))` (`cycle_model.information_weights`), for a cycle the newer cycles contradict (three combined sds after the over-dispersion widening, `contradicted_by_newer`, plus the pool-level refit of the cycles newer than a dominant heavy one) `min(min(1, 5 / I_j) · 0.5 ** (ΣI_newer / 5), 0.5 ** (ΣI_newer / (5 · I_j)))`: absolute for a heavy run, never slower than the relative rule for a light one; below 0.01 it leaves the refit, and contradicted cycles holding ≥ 10 % of the weighted information cap the grade at `low`; equal information = the old `0.5 ** (newer / 20)`. Information is time-weighted and in reference cycles (a 10-minute run = 1); one new cycle displaces at most 5 of carried evidence. Store retention (Issue #1512 reopened): by weight, not age: each cycle keeps its last fit weight `w` (`CycleStore.set_weights` after every refit); past 90 days back from the mode's newest cycle (capped at now) a cycle leaves only when `w < CYCLE_RETAIN_MIN_WEIGHT` (0.01); the 1500-per-mode cap evicts the lowest `w` first (unweighed = 1.0, ties oldest first).

**Gates:** resolution per entity = most common non-zero step between consecutive readings. Eligible cycle: run ≥ 3 min **and** robust reading movement ≥ 3 resolution steps within `[on, off + 3 min]` (one extreme dropped each side). No eligible cycle → the prior unchanged, grade `none`. `k` pinned at the prior for coarse pools (res ≥ 0.5 °F); for fine pools pinned until 3 eligible cycles, then prior sd 0.06. Plateau trim: reading at its final level ≥ 10 min before off → effective off is when it reached it. Coarse pools with `ne` < 3: variance × `(3/ne)²`. At most 60 eligible cycles, the 60 heaviest, weight by newer information (above; no clock). Sensor lag (Issue #1512 reopened): first-order lag profiled jointly with tau on (0, 1, 2, 3, 4.5) min, features passed through it in closed form, Bayesian-averaged; pooled over heat/cool on the same sensor (`lag_evidence` = the other mode's `lag_profile`); identified when posterior sd ≤ 0.6 min. Grade caps: `k` pinned at a typical (unlearned) prior and its share of `sd_q` > 10 % of |q| → `low` at most; lag not identified and median run < 9 min → not `high`. Prior `k`: the current learned `k_passive`. Sensor class: resolution ≥ 0.9 °F `whole`, ≥ 0.45 °F `half`, else `fine` (whole/half: maintenance cycles cannot teach the rate; notice on Analysis, Debug, AI). Excluded: windows open, fan running or paused, nat-vent, sensor swap. A setpoint change ends the cycle and keeps the run portion (Issue #1512 finding 3: off edge within 60 s of the change = the run's end; else the run ends at the change with no off edge and continues as a new cycle; nothing after the change is recorded). Not excluded: solar (the optional solar regressor is OFF behind a constant).

**Grade** (`er_q = 1 − postvar/priorvar`):

| Sensor | ne | Grade |
|---|---|---|
| any | 0 | `none` |
| coarse (≥ 0.5 °F) | any | `low`; `medium` when `er_q ≥ 0.95` and `ne ≥ 2`; never `high` |
| fine | any | `low`; `medium` when `er_q ≥ 0.6` and `ne ≥ 2`; `high` when `er_q ≥ 0.95` and `ne ≥ 4` |

**Outputs per mode** in `thermal_model_cache["cycle_fit_heat" | "cycle_fit_cool"]`: `q`, `sd_q`, `k_p_cycle`, `sd_k`, `coast_area_f`, `tau`, `ne`, `n_cycles`, `er_q`, `grade`, `resolution_f`, `prior_q`, `prior_sd_q`, `ne_w` (Σ weights of the eligible cycles), `entity`, `t_last`, `t_seen`, `fitted_at`, `applied`, `held` (with `keep`); Issue #1512 reopened adds `sensor_class`, `k_source`, `k_dependent`, `q_sd_from_k`, `lag_min`, `lag_sd_min`, `lag_identified`, `lag_profile`, `lag_pooled`, `run_median_min`, `grade_caps` (`k_typical_prior`, `lag_unidentified`, `imprecise`), `n_contradicted`, `overdispersion`, `info_ref`, `edge_delay_min`, `q_if_k_alt`, `model_version`. A fit of an older `model_version` is kept unchanged until a new eligible cycle arrives (no day-one move). On a v3-primary zone `learning.apply_cycle_fit` writes `q` into `k_active_heat`/`k_active_cool` (a held fit standing in: `keep·q_held + (1−keep)·aged`, i.e. q_held until new cycles displace it) and the grade feeds the HVAC confidence; on a v4-primary zone decisions keep v4's control rates and the fit is only shown (Analysis, Debug, AI, engines `decisions` rows with `source: "cycle"`). `k_passive` is never touched.

**HVAC confidence** (`thermal_confidence.grade_hvac_confidence`; one function for heat/cool, v3/v4; no clock): per mode the fit grade (current fit with eligible cycles; else a held fit standing in; plus the held grade while it is the prior of an agreeing fit) and the count tier of `Σ L` over the modes, `L = n_prior · keep` (`observation_count_<mode>` for a mode with no prior entry), a mode's `L` counted only when its current fit agrees (`|q − prior_q| ≤ 2·prior_sd_q`) or it has no eligible cycle: none < 5 ≤ low < 10 ≤ medium < 20 ≤ high. Result = max(count tier, best fit grade). Reported evidence (`hvac_evidence_count`) = `L + ne_w` (+ held `ne_w · keep` while it stands in or is the prior). Verified with the production recorder/store/model (synthetic home, 65 heat + 286 cool at upgrade): whole-degree short cycles (no eligible cycle) stay `high` with evidence 351 for 220 days, v3 and v4; a fine sensor idle 120 days stays `high` and resumes with no step.

**Refit cadence** (finding 7): every closed cycle is judged alone at once; the full refit of a mode runs on 3 new eligible cycles, the first eligible cycle of an unlearned mode, 30 min after the last refit (5-minute tick), and at startup; the cycle file is written periodically and at HA stop / unload (a crash may lose the most recent cycles; the next refit uses the survivors as a normal refit: the fit is held only when all the cycles it was fitted on are gone, `t_first`..`t_last`, and `t_seen` keeps the survivors from counting as new).

**Rejections** (persisted, shown on all surfaces): `cycle_too_short`, `cycle_signal_below_resolution`, `cycle_excluded_window_fan`, `cycle_setpoint_change` (the run before the change too short), `cycle_gap_restart`, `cycle_thermostat_unavailable`, `cycle_no_off_edge`, `cycle_sensor_swap`, `ols_bounds`. The old `hvac_run_too_short`, `hvac_signal_below_resolution`, `no_k_passive` remain in stored history only and age out.

**Worked example (why short whole-degree cycles are "low").** A 6-minute heat cycle on a 1 °F sensor moves the reading 0 or 1 step. That is under the 3-step gate, so it is `cycle_signal_below_resolution`: it does not move the rate, it is not an error. A 40-minute recovery run moving 4 steps is eligible; with the prior `8 ± 5 °F/h` it pulls `q` toward the measured value by how much more certain the data is than the prior, and the grade says how far (`low` until `er_q` reaches 0.95 with two eligible cycles on a coarse sensor).

**Ageing of the stored observations** (`aged_rates`): the three rates are weighted medians over the retained `thermal_observations`: weight = grade weight (high 1.0, medium 0.6, low 0.3) × method weight (1.0 for `run_edge`, `duty_balance` (both retired methods whose old observations age out) and chart_log passive fits; `THERMAL_LEGACY_OBS_WEIGHT` 0.25 for legacy observations with no `method`) × `0.5 ** (newer / THERMAL_EVIDENCE_HALF_N)` (20), where `newer` counts the observations after this one in the list (the order of arrival) that feed the same rate (Issue #1523: was `0.5 ** (age_days / 21)`; a calendar clock let one fit after a quiet season replace the whole season-old value in one step). The current cached value is kept as a `rate_prior` pseudo-observation weighted `THERMAL_LEGACY_OBS_WEIGHT × n × share`, where `n` is the number of observations behind that value at upgrade (`observation_count_heat` / `observation_count_cool`; passive + heat + cool for `k_passive`) and `share` is its newer-evidence share: for `k_passive` the prior's `keep` (halved per 20 new passive observations, also those the cap has since let go), for heat/cool `0.5 ** (retained observations of that rate stamped after the prior / 20)` (none are written any more, so 1). It carries its evidence, so the first load changes nothing; with no new observation of a rate nothing moves however long the gap; nothing falls to defaults; no wipe.

**Which observations are kept** (Issue #1523; `trim_thermal_observations`): the 200 (`THERMAL_OBS_CAP`) are shared out per kind (`hvac_mode`; `THERMAL_OBS_KIND_CAPS`: passive 80, vent_window 40, vent_fan 30, solar 20, heat 10, cool 10, other 10). A new observation can make room only by its own kind's oldest leaving; nothing leaves with time; a kind stored above its share before this rule keeps that many (one in, one out, never cut at once); loading prunes nothing. Was: 90 days back from today and the newest 200 overall on every commit of any kind, so a summer of vent fits evicted every closed-house fit and `k_passive` fell back to its pre-upgrade `rate_prior` value (on v4, `k_active_*` likewise lost its stored run-edge observations). What the occupant gets: after a season without closed-house windows, setback depth, pre-heat timing and the nat-vent thermal-floor check use the leak rate learned before it, and autumn's fits move it over about 20 fits, not one. The cycle model's prior reads the same `rate_prior` with `n × keep`, so a home's old value gives way to the new fit as new cycles arrive.

**`thermal_replay --cycles` mode:** `run_cycle_replay()` in `tools/thermal_replay.py` reads `climate_advisor_cycles.json` over SSH (same entry-scoped discovery as the learning DB), decodes it with production's `CycleStore`, builds the prior with `prior_from_cache` from the learning DB's cache and calls production `fit_cycles` per mode; there is no second copy of the math. `--hvac` keeps only the thermostat-swing replay. `predict_backtest`'s as-of v3 rebuild refits heat/cool from the cycles that began before each anchor with the same function.

```bash
python tools/thermal_replay.py --cycles --days 60   # fit the stored cycles, read-only
```

**Implementation references:**

| Component | Location |
|---|---|
| `fit_cycles()`, `clean_series()`, `infer_resolution()`, `grade()`, `typical_prior()`, `prior_from_cache()` | `cycle_model.py` |
| `CycleRecorder` | `cycle_recorder.py` |
| `CycleStore` (`climate_advisor_cycles.json`) | `cycle_store.py` |
| `LearningEngine.apply_cycle_fit()`, `aged_rates()`, `compute_k_active_single_point()` | `learning.py` |
| `run_cycle_replay()`, `fetch_cycles_ssh()` | `tools/thermal_replay.py` |

#### 5e-vii. Thermostat Swing - the thermostat's own hysteresis (Issue #102, redefined by Issue #1234)

**Formula (one-sided, per real on-transition):**
```
swing_heat_f = setpoint - indoor     at hvac_action -> heating
swing_cool_f = indoor - setpoint     at hvac_action -> cooling
```
Retired: `abs(T_end - T_start) / 2` (half the rise per run) and its `THERMAL_HVAC_MIN_SIGNAL_F` gate.

**Bounds:**
| Parameter | Min | Max | Notes |
|---|---|---|---|
| `swing_heat_f` | 0.1 F | 5.0 F | `THERMAL_SWING_MIN_F` / `THERMAL_SWING_MAX_F`; non-positive (on at/inside the setpoint) gives no sample |
| `swing_cool_f` | 0.1 F | 5.0 F | Same bounds, independent |

**Exclusions:** on-transition within `THERMAL_SWING_SETPOINT_CHANGE_WINDOW_S` of a setpoint/HVAC-mode change (startup counts as one: `async_setup` stamps `swing._last_setpoint_change_ts`, which is not persisted, so a change made just before a restart can't be learned as hysteresis — Issue #1256; at most one sample is lost per restart); phantom (mode-fallback) sessions; `hvac_action` flapping (on within `THERMAL_SWING_REARM_WINDOW_S` of the previous off, same direction); wrong-direction runs (heat that cooled / cool that warmed). Rules: `swing.evaluate_swing_cycle` (shared by `coordinator.py` and `tools/thermal_replay.py`).

**Estimator:** median of the last `THERMAL_SWING_ESTIMATOR_WINDOW` samples, using only the finest-resolution samples in that window when it mixes resolutions (`swing.finest_resolution_samples`, Issue #1477), rounded UP to the next half degree F (`swing.round_swing_up_f`):
```
swing_f     = ceil((median - 1e-6) / 0.5) * 0.5     # 1.44 -> 1.5, 1.0 -> 1.0, 1.0000001 -> 1.0, 1.01 -> 1.5
swing_raw_f = median                                 # diagnostics only
display     = swing_f                (F)   |   swing_f * 5/9, 2 decimals   (C; 1.5 F -> 0.83 C, no offset)
```
Owner decision 2026-11-08: a too-small swing makes CA expect the equipment sooner than the thermostat starts, so err up. Second owner decision (PR #1482): the #1194 bedroom outer loop and its night-strategy emulation trigger on the MEASURED swing (`swing.measured_swing_f`: `swing_*_raw_f`, else `swing_*_f`, else 1.5 F); the comfort detectors (incident scan, violation minutes, stall alert, incident payload, AI cross-validation) and the thermostat-model uses (direction rule, night-strategy and plan-list discomfort) use the rounded value. Both are in chart_data `thermal_model` (`swing_*` and `swing_*_raw`). `LearningEngine.load_state` recomputes the stored value from the retained samples (`swing.refresh_swing_cache`). `tools/thermal_replay.py` infers each replayed cycle's resolution from the nearest readings up to its stop (`_local_reading_resolution`), so a log that switched to a finer sensor gives its old whole-degree cycles 1.0 as live recorded them. Resolution is inferred from the readings themselves in the configured unit (`swing.infer_resolution_f`: whole F -> 1.0, half F -> 0.5, whole C -> 1.8 F, half C -> 0.9 F, finer such as an Ecobee's tenths -> 0.0); with fewer than 3 distinct readings it falls back to the source (sensor/input_number 0.0; `climate_fallback` one whole degree of the configured unit: 1.0 F, or 1.8 F on Celsius). A quantised sample is `setpoint - k`, true value within +/- resolution/2. The stop point is kept in `swing_*_off_point_f` and never mixed into the swing; coast overshoot (Issue #1233) is a separate quantity, below.

**Thermostats with no `hvac_action`:** sampling uses only real `hvac_action` heating/cooling edges, so a thermostat that never reports `hvac_action` never learns a swing and stays at `THERMAL_SWING_DEFAULT_F` (1.5 F, "estimated").

**Comfort tolerance (Issue #1258):** the learned swing is also the tolerance for a comfort deviation. `swing.within_thermostat_hysteresis()` (with `swing_tolerance()`: `min(max(learned or the 1.5 F default, COMFORT_DEVIATION_FLOOR_F 0.5 F), COMFORT_SWING_TOLERANCE_MAX_F 2.5 F)`, boundary inclusive, source `learned`/`default` suffixed ` (capped)` when the cap bit -- owner decision 2026-11-02; the cap applies only to the comfort tolerance, never to the learned swing; `thermostat_holds_direction()`: heat/heat_cool/auto for the heat side, cool/heat_cool/auto for the cool side -- owner decision 2026-11-02, Off/opposite/unknown keep the plain 0.5 F rule) is read by `coordinator.comfort_score.tolerates()` (nat-vent OR swing) for the incident scan, the `comfort_violations_minutes` accumulation and the #1050 stall alert (where a swing exclusion is logged as `excluded_by=thermostat_swing`, a nat-vent one as `nat_vent_tolerated`), so a room held inside the thermostat's own hysteresis is not an incident, a comfort-score violation or a stall. The AI's STATE CROSS-VALIDATION line (`ai_skills_context.build_state_cross_validation_context`) uses the same functions (`within_thermostat_hysteresis` + the `COMFORT_DEVIATION_FLOOR_F` floor, same mode gate), so it says `[FLAG]` for a cold room with the thermostat Off and `[OK] ... within tolerance` inside the swing in heat. Mirror deliberately NOT moved to it: `invariant_watchdog.check_p7_comfort_kept` (the "comfort kept" promise, its own `P7_SLACK_F` 1.0 F and 45 min) never calls these functions; since Issue #1260 (owner sign-off 2026-11-02) it has its own independent, narrower thermostat-deadband exception (matching mode, `hvac_action` exactly idle, setpoint at or inside the band edge, room within the fixed `P7_THERMOSTAT_DEADBAND_F` 2.5 F of both that edge and the thermostat's own setpoint), proven against this rule only by `tests/test_promise_numbers.py` -- see [household-promises-spec.md](household-promises-spec.md#p7-thermostat-deadband-exception-issue-1260). See [incident-classes.md](incident-classes.md).

**Unit conversion:** Swing is a temperature delta - use `convert_delta()` (multiply
by 5/9 for Celsius), never `from_fahrenheit()`. The +32 offset does not apply.

**Display rule:**
- `swing_heat_f is None` -> show `1.5 F below setpoint (estimated)` in gray italic
- `swing_heat_f is not None` -> show `X.X F below setpoint` (heat) / `above setpoint` (cool), no hint

**Constants:**
| Constant | Value | Purpose |
|---|---|---|
| `THERMAL_SWING_DEFAULT_F` | 1.5 | Default before any learning |
| `THERMAL_SWING_MIN_F` | 0.1 | Sanity lower bound |
| `THERMAL_SWING_MAX_F` | 5.0 | Sanity upper bound |
| `THERMAL_SWING_SETPOINT_CHANGE_WINDOW_S` | 120 | Setpoint/mode-change jump window |
| `THERMAL_SWING_ESTIMATOR_WINDOW` | 15 | Median window / retained samples |
| `THERMAL_SWING_REARM_WINDOW_S` | 60 | On within this long of the previous off = `hvac_action` flap, not a sample |
| `THERMAL_SWING_WHOLE_DEGREE_RESOLUTION_F` | 1.0 | Fallback quantisation of the climate_fallback reading until 3 distinct readings exist (x1.8 = 1.8 F on Celsius); otherwise inferred from the readings |
| `THERMAL_SWING_DEFINITION_VERSION` | 2 | Cache marker; older caches are nulled on load |
| `THERMAL_SWING_ROUND_STEP_F` | 0.5 | Issue #1477: the stored/used swing is rounded UP to this step (F) |
| `THERMAL_SWING_ROUND_TOLERANCE_F` | 1e-6 | Issue #1477: float noise below this does not round up |
| `THERMAL_SWING_CONF_LOW` / `_MEDIUM` / `_HIGH` | 1 / 3 / 10 | none -> low -> medium -> high thresholds |
| `THERMAL_SWING_AUDIT_CAP` | 50 | Newest judged cycles kept per mode in `swing_*_audit` (Issue #1233); `swing_*_reject_counts` are cumulative |
| `THERMAL_COAST_MAX_S` | 1800 | A coast window ends at the latest this long after the stop |
| `THERMAL_COAST_MAX_F` | 5.0 | A larger post-off rise/fall is weather or another actor, not coast (`out_of_bounds`) |
| `THERMAL_COAST_ESTIMATOR_WINDOW` | 15 | Median window / retained coast windows |

**Audit trail (Issue #1233):** each judged cycle is stored as `{ts, mode, accepted, reason, value_f, setpoint_f,
setpoint_age_s, on_indoor_f, off_indoor_f, indoor_entity, resolution_f, reading_unit, trigger, since_prev_off_s}`.
`reason` is `ok` or one of `swing.SWING_REJECT_REASONS` in check order: `missing_input`, `setpoint_change`,
`short_restart`, `wrong_direction`, `non_positive`, `out_of_bounds`. Debug with `tools/learning_db.py --swing`; check
the learned value against the equipment with `tools/swing_audit.py`. See [Learning Engine Design](05-LEARNING-ENGINE-DESIGN.md).

**Coast overshoot (Issue #1233) - NOT part of the swing:**
```
heat: coast_f = max(0, peak_after_off   - off_reading)     past_setpoint_f = peak   - setpoint
cool: coast_f = max(0, off_reading - trough_after_off)     past_setpoint_f = setpoint - trough
```
`peak`/`trough` = extreme primary indoor reading from the thermostat-chosen stop (no setpoint/HVAC-mode change in
the same event or in the `THERMAL_SWING_SETPOINT_CHANGE_WINDOW_S` = 120 s before it, `swing.coast_stop_was_commanded`) to the first of the next
equipment start, a setpoint/HVAC-mode change, or `THERMAL_COAST_MAX_S`. Needs at least one post-off reading.
Estimator: median of the last 15 windows (`coast_{heat,cool}_f`, `coast_*_past_setpoint_f`); a window cut short is a
lower bound (`ended_by` is stored). Rules: `swing.coast_thermostat_event` / `coast_feed` (the window driver, shared by the coordinator and
`tools/swing_audit.py`) / `build_coast_sample` / `coast_extreme` / `coast_timed_out`.
Not backfilled by `thermal_replay` (chart_log has no primary reading between `hvac_action_change` rows).

#### 5e-viii. Solar Phase Offset — Two-EWMA Architecture (Issue #312)

The solar phase offset (`solar_phase_offset_h`) corrects the `solar_factor` sinusoid so it peaks at the hour where heat actually reaches the interior rather than at a fixed 1 pm clock-noon. Two independent EWMAs learn this offset from different signal sources; a resolver selects the best available value at call time.

**Two-EWMA architecture:**

| EWMA | Cache key | Alpha | Source | Trust |
|---|---|---|---|---|
| Primary | `solar_phase_offset_h` | 0.10 (`THERMAL_SOLAR_PHASE_ALPHA`) | Passive-decay chart_log windows (`fit_solar_phase()`) | Higher — measures thermal response directly, no confound |
| Secondary | `solar_phase_offset_ac_h` | 0.07 (`THERMAL_SOLAR_PHASE_AC_ALPHA`) | AC duty cycle peak hour (`fit_solar_phase_ac()`) | Lower — AC cycling is an indirect proxy; alpha is slower to reflect this |

The two EWMAs never cross-update: `update_solar_phase_offset()` in `learning.py` writes only `solar_phase_offset_h`; `update_ac_duty_solar_phase_offset()` writes only `solar_phase_offset_ac_h`.

**Resolver — `_resolve_solar_phase_offset(cache)` (`learning.py`):**

**Evidence, not dates (Issue #1524, owner decision 2026-11-11 "fade only on new evidence").** The primary gives way to the secondary only as newer AC-duty days replace or contradict it. `solar_phase_offset_keep` is the primary's share (1.0 at first). Each new AC-duty day (`update_ac_duty_solar_phase_offset`) lowers it with `thermal_confidence.displaced_keep`: halved every `THERMAL_EVIDENCE_HALF_N` (20) days that agree with the primary, every `THERMAL_EVIDENCE_HALF_N_CONTRADICT` (5) days that are `THERMAL_SOLAR_PHASE_CONTRADICT_H` (1 h) or more away from it. Each new passive window (`update_solar_phase_offset`) restores it the same way: `keep ← 1 − (1 − keep) · 0.5 ** (1 / N)`, N = 20, or 5 when the window is 1 h or more from the secondary (Issue #1512 final verification: it used to return to 1.0 at once, so the expected peak could jump back by up to ~1.5 h in a day).

```
1. primary and secondary (ac_obs >= 3) → keep × primary + (1 − keep) × secondary
2. primary only                         → primary
3. secondary only (ac_obs >= 3)          → secondary
4. nothing learned                      → THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT (2)
```

Each piece of evidence counts once: the AC-duty estimator re-scans the whole chart log every day, so a day no later than `solar_phase_offset_ac_last_obs_date` is skipped (it used to be folded into the EWMA and the count again every day), and today's day, not over yet, is not read at all (counted early, it would shut the complete day out), and a passive window ending no later than `solar_phase_offset_last_window_end` is skipped (the daily re-fit scans two days). The `last_obs_date` fields are kept for diagnostics only.

Was (Issue #312): a parameter not observed for `THERMAL_PARAM_STALE_DAYS` (90) was "stale" and a fresh secondary beat a stale primary, so on the 91st day after the last passive window the expected solar peak moved to the AC-duty hour with no new measurement. Upgrade: a cache without `solar_phase_offset_keep` gets it once at load (`migrate_solar_phase_keep`): 0.0 when the old rule was already using the secondary, else 1.0, so the offset in use does not change at the upgrade; `THERMAL_PARAM_STALE_DAYS` is read only there.

The secondary requires at least 3 accepted observations (`THERMAL_SOLAR_PHASE_AC_MIN_OBS`) before it is used at all. The default prior (`THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT = 2`, peak at 3 pm local) is only returned when neither EWMA has an accepted observation.

**Learned values give way only to new evidence (Issues #314, #1524):** an EWMA frozen by seasonal inactivity is not stale; it still encodes the home's geometry and stays in use until newer measurements replace or contradict it.

`get_thermal_model()` returns `solar_phase_offset_h` as the **resolved** value — call sites (ODE, chart) receive the best available estimate without needing to know which source was used. The raw secondary EWMA is also exposed as `solar_phase_offset_ac_h` for diagnostic inspection.

**AC duty cycle quality filter — `is_ac_duty_solar_day(day_entries)` (`history_fits.py`):**

The AC duty method is only meaningful on days where the thermostat was cooling steadily in the midday window. Days that don't meet the quality criteria are rejected before estimation.

| Gate | Criterion | Constant | Reject code |
|---|---|---|---|
| 1 | At least one 11:00–18:00 chart_log entry has a `setpoint_cool` field | — | `ac_no_cool_setpoints` |
| 1b | All setpoints in [68, 80]°F | `THERMAL_SOLAR_PHASE_AC_SETPOINT_MIN/MAX_F` | `ac_setpoint_out_of_range` |
| 2 | Setpoint spread across 11:00–18:00 < 1.5°F | `THERMAL_SOLAR_PHASE_AC_SETPOINT_STABILITY_F` | `ac_setpoint_unstable` |
| 3 | ≥ 4 cool entries in 11:00–16:00 | `THERMAL_SOLAR_PHASE_AC_MIN_COOL_ENTRIES` | `ac_insufficient_midday_activity` |
| 4 | At least one 11:00–16:00 entry has indoor > median setpoint | — | `ac_no_setpoint_breach` |

Gates are evaluated in order; the first failure returns `(False, reject_code)`. A day passing all gates returns `(True, "")`. The function is a pure module-level helper — no coordinator state.

**Estimation — `estimate_ac_duty_solar_phase(day_entries)` (`history_fits.py`):**

1. For each hour in 11:00–16:00, compute `duty_fraction = cool_entries / total_entries`.
2. Identify `peak_hour = argmax(duty_fraction)`.
3. `offset = peak_hour − 13`, clamped to `[THERMAL_SOLAR_PHASE_OFFSET_MIN (0), THERMAL_SOLAR_PHASE_OFFSET_MAX (4)]`.

A `peak_hour` of 14 (2 pm) yields `offset = 1`; a peak at 16 (4 pm) yields `offset = 3`. Returns `None` if no cool entries exist in the window (should not occur after gate 3, but guards the return).

**Integration — `fit_solar_phase_ac()` (`history_fits_live.py`):**

Called once per coordinator update cycle (inside the `fit_solar_phase()` block). Iterates chart_log entries grouped by date. For each date, calls `is_ac_duty_solar_day()` then `estimate_ac_duty_solar_phase()`; on success calls `learning.update_ac_duty_solar_phase_offset(offset, date_str)`. Rejection reasons are logged at DEBUG level; accepted estimates at INFO.

**Constants summary:**

| Constant | Value | Purpose |
|---|---|---|
| `THERMAL_SOLAR_PHASE_AC_ALPHA` | 0.07 | Secondary EWMA smoothing factor |
| `THERMAL_SOLAR_PHASE_AC_MIN_OBS` | 3 | Minimum observations before secondary is trusted by resolver |
| `THERMAL_SOLAR_PHASE_CONTRADICT_H` | 1.0 | Issue #1524: an AC-duty day this far (h) from the primary contradicts it (primary share halves per 5 such days, else per 20) |
| `THERMAL_SOLAR_PHASE_AC_SETPOINT_MIN_F` | 68.0 | Setpoint range lower bound |
| `THERMAL_SOLAR_PHASE_AC_SETPOINT_MAX_F` | 80.0 | Setpoint range upper bound |
| `THERMAL_SOLAR_PHASE_AC_SETPOINT_STABILITY_F` | 1.5 | Max allowed setpoint spread across 11:00–18:00 |
| `THERMAL_SOLAR_PHASE_AC_MIN_COOL_ENTRIES` | 4 | Min cool entries in 11:00–16:00 to qualify |
| `THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT` | 2 | Default prior (resolves to 3 pm peak) |
| `THERMAL_SOLAR_PHASE_OFFSET_MIN` | 0 | Offset clamp lower bound |
| `THERMAL_SOLAR_PHASE_OFFSET_MAX` | 4 | Offset clamp upper bound (5 pm peak) |

**Test coverage:** `tests/test_solar_phase.py` — `TestAcDutySolarPhase` (quality filter reject paths, estimation, EWMA update, resolver priority)); `tests/test_solar_phase_evidence_1524.py` (no calendar switch, evidence switch, each day counted once, upgrade continuity).

---

## 6. Occupancy Mode Priority

When multiple toggles are active simultaneously, the highest-priority mode wins.

| Priority | Mode | Handler called | Behavior |
|---|---|---|---|
| 1 (highest) | `guest` | `handle_occupancy_home()` | Comfort temps — guests always get full comfort |
| 2 | `vacation` | `handle_occupancy_vacation()` | Deep setback (`VACATION_SETBACK_EXTRA` beyond normal away) |
| 3 | `away` | `handle_occupancy_away()` | Normal setback |
| 4 (lowest) | `home` | `handle_occupancy_home()` | Comfort temps restored |

**Toggle resolution logic:**
1. Read home, vacation, and guest toggle entities (respecting any invert flags).
2. If **guest** toggle is on → mode = `guest`.
3. Else if **vacation** toggle is on → mode = `vacation`.
4. Else if **home** toggle is **off** → mode = `away`.
5. Else → mode = `home`.

**Off while nobody is home (Issue #1985).** Per thermostat, `away_strategy_main` / `away_strategy_second` choose what Away and Vacation do: `setback` (the rows above), `off_vacation` (Off in `vacation` only) or `off_away_vacation` (Off in `away` and `vacation`; `guest` and `home` never). Away applies only once the away timer has fired (`safety_hold.away_delay_minutes(config)`: `away_delay_minutes`, 1-120, default 15; a running timer keeps the time it started with). While every thermostat is really off and one restarts past a safe temperature, the chart draws those temperatures (`chart.restart_limits`, display only) instead of a band. The band while a thermostat is set to Off (`safety_hold.held_edges`, before `clamp_band_to_safety`):

| Who can still do the job | Floor | Ceiling | Router |
|---|---|---|---|
| Another thermostat can heat and cool | away / vacation floor | away / vacation ceiling | the one set to Off is held out (`HOLD_AWAY_OFF`) |
| Another thermostat can heat only | away / vacation floor | `max(ceiling, safety high)` | held out of heating only (`SourceHold.modes`) |
| Nobody else (one thermostat, both Off, or the other unavailable) | `min(floor, safety low)` | `max(ceiling, safety high)` | not held out (it is kept at the safe temperatures) |

Completely off (`full_off_vacation` / `full_off_away_vacation`, never the default) is held out of every job with `HOLD_FULL_OFF`, which no release limit lifts (`RELEASE_LIMITS` returns None) and no backup takeover ignores. It is no carrier in the table above, so nothing is held at a safe temperature on its account; the families only it could do are unserved with reason `away_off` (`zone_capability.REASON_AWAY_OFF`, no safety release). `AutomationEngine._refuse_full_off_start` is the last check before a climate command leaves: only Off and fan commands pass, and its blower is not started. The forms warn with `away_full_off_warning`. Tests: `tests/test_away_full_off_1985.py`.

Off with a restart (`off_restart_vacation` / `off_restart_away_vacation`, never the default) is Completely off while the room is inside the safe temperatures; past one it makes one run and is off again. `safety_hold.next_restart` decides, stepped by `AutomationEngine.step_away_restart` on every indoor reading and update:

| Now | Room | Next |
|---|---|---|
| Off | below the lowest safe temperature | restarted for heating only (`RESTART_LOW`) |
| Off | above the highest safe temperature | restarted for cooling only (`RESTART_HIGH`) |
| Off | unreadable for `SOURCE_FAILOVER_CONFIRM_S` (120 s) | restarted for what it can do (`RESTART_UNREAD`) |
| Restarted | at the run's stop point, and on for `comfort_mode_switch_min_interval_s` | off |
| Restarted | inside the safe temperature, and the thermostat reports `idle` after it reported heating (cooling), same minimum time | off |
| Restarted | another thermostat can do the job, same minimum time | off |
| Not decided (just left, or Home Assistant restarted) | any | the live reading decides at once; unreadable counts as restarted |

The run (`safety_hold.restart_run`; heating shown, cooling mirrored), with `limit` the lowest safe temperature and `cap` the Away / Vacation floor in force (no hold, no high-cost widening):

- `span = min(max(cap - limit, RESTART_MIN_RUN_F), RESTART_STOP_F + RESTART_OVER_F)` (2.7, 3.6 and 1.8 °F)
- target `limit + span`: the band's floor while the run lasts (`SafetyHold.run`, `held_edges`)
- stop point `limit + max(span - RESTART_OVER_F, span / 2)`

So the target is never above `cap`, except where `cap` leaves less than 2.7 °F (always on vacation with a blank safe temperature, which then is the Vacation temperature). A high-cost period set to Off, or a linked zone that heats instead, holds the same edge at the safe temperature and wins over the run (`SafetyHold.merge`). `RESTART_UNREAD` has no reading to stop on and holds both safe temperatures, as Off. The chart draws the run in the hour in force only; later hours show the safe temperatures.

In a simulated house (20 °F outside, 5 °F/h of heat, vacation) the thermostat used to hold 55 °F without end; it now makes 4 runs a day of about an hour with 4.4 hours off between them, and 8 of half an hour with a blank safe temperature.

A restart starts only a family no other available thermostat can do. Nothing changes while a door or window pauses the zone, in observe-only mode, or during a manual change. The state is in memory only. While restarted, the thermostat is left out of `AutomationEngine._full_off_set`, so everything above for Off applies except the edge of the run. The form warns with `away_restart_warning`. Tests: `tests/test_away_off_restart_1985.py`, `tests_ha/test_away_off_restart_1985.py`.

The safe temperatures are `setpoint_combinations.safety_limits(config)` (a blank one is the Vacation temperature in force; the forms warn, `away_off_safety_heat_blank_warning` / `away_off_safety_cool_blank_warning`, saved on resubmit). The active edge is the ceiling on a `cool` day, else the floor. An open door or window still pauses heating, even below the safety minimum (owner decision). With the other thermostat unavailable, the one set to Off is released only when the room passes the safety minimum (maximum when cooling), whatever the Backup takeover choice (`RELEASE_LIMITS["away_off"]`), and goes back to Off when the other one returns. Tests: `tests/test_safety_hold_1985.py`, `tests/test_band_safety_hold_1985.py`, `tests/test_away_off_1985.py`.

### 6a. Occupancy-Aware Automation Guards (Issue #85)

The automation engine tracks `_occupancy_mode` internally (synced by the coordinator). All temperature-setting code paths check occupancy before applying comfort temps:

| Code Path | Home/Guest | Away | Vacation |
|---|---|---|---|
| `apply_classification()` (30-min cycle) | Apply comfort temps | Reapply away setback | Reapply deep setback (Issue #505; not skipped) |
| `handle_morning_wakeup()` | Restore comfort | Skip (no wakeup) | Skip (no wakeup) |
| `handle_bedtime()` | Apply bedtime setback | **Skip** (away setback maintained by 30-min `apply_classification()` cycle) | Skip (vacation setback preserved) |
| `_set_temperature_for_mode()` (safety net) | Apply comfort | Redirect → `handle_occupancy_away()` | Redirect → `handle_occupancy_vacation()` |

The `_set_temperature_for_mode()` safety net catches all indirect callers (door/window resume, grace expiry, economizer deactivation) so comfort temps are never applied while away/vacation.

**Paused-by-door guard (Fix #339):** When `_paused_by_door=True`, `handle_occupancy_away()` and `handle_occupancy_vacation()` record `_occupancy_mode` but skip the setback band call and return early. HVAC stays off. The setback is applied when sensors close and the resume path runs `_set_temperature_for_mode()`, which the safety net above redirects to the appropriate occupancy handler. Event emitted: `occupancy_setback_suppressed_paused` with payload `{occupancy: "away"|"vacation", reason: "paused_by_door"}`.

**`handle_bedtime()` skip paths — HVAC mode off (mild/warm nights):** When the current day classification has `hvac_mode = "off"` (mild or warm day, no heating/cooling required), `handle_bedtime()` logs a skip and emits a `bedtime_setback_skipped` event. No setpoint change is made — the comfort floor for the following morning is protected by the 30-min `apply_classification()` guard in §6b rather than a bedtime setpoint.

**Structured skip events (Issue #151):** All skip paths emit `bedtime_setback_skipped` to the event log with a `reason` field:

| `reason` value | Trigger condition |
|---|---|
| `"occupancy"` | `_occupancy_mode` is `away` or `vacation` at bedtime |
| `"manual_override"` | `_manual_override_active` is set (Issue #204) — bedtime setback is skipped to respect the user's revealed preference rather than fighting their manual adjustment |
| `"hvac_off"` | Classification `hvac_mode` is not `heat` or `cool` (mild/warm night) |
| `"no_classification"` | No current classification available at bedtime time |

**Late-bedtime recent-write guard (Issue #1050, #1048 change 20):** `handle_bedtime()` skips when a setpoint was written within the last 30 s -- the #299 startup dedup guard, which protects the sleep band a startup `apply_classification()` just applied. Before #1050 *any* write inside that window swallowed the bedtime step (debug note only), so a daytime setpoint written seconds before bedtime (seen 22:29:50 then 22:30:00) delayed the sleep band by up to 30 minutes. Now the skip applies only when the recent write itself landed **inside the sleep period** (`_in_sleep_window(_temp_command_time, config)`); a write from before the sleep period logs `handle_bedtime: proceeding -- recent setpoint write ... was before the sleep period` at INFO and runs the bedtime step. When `sleep_time`/`wake_time` are not configured the helper cannot answer, so the prior skip behavior is kept (the INFO skip line carries `sleep_window_known=False`). Tests: `tests/test_bedtime_recent_write_guard.py`.

Fire paths emit `bedtime_setback` with `{mode, floor, ceiling, active, modifier}` plus the mode-write fields. Both event types are visible in the AI investigator's structured event log.

#### Arriving-home restore hold (Issue #1050, Part of #1048)

**Occupant outcome:** coming home during a manual thermostat change (even an unconfirmed one), a door/window pause or an open window used to force comfort anyway; a pause then flipped it back off at the next cycle, and the push said "restoring comfort". The restore now waits for the reason to clear.

`AutomationEngine._occupancy_restore_hold_reason()` resolves the hold (read-only; priority order) and feeds it into `HomeInputs.restore_hold` for the pure `occupancy_fsm.decide_home_dispatch()`:

| Priority | `restore_hold` / event `reason` | Source |
|---|---|---|
| 1 | `manual_override` | `_manual_override_active` |
| 2 | `override_confirm_pending` | `_override_confirm_pending` (an unconfirmed manual change) |
| 3 | `paused_by_door` | `_paused_by_door` |
| 4 | `open_sensor` | `desired_state.decide_open_sensor_hold()` -- an open, debounced sensor that neither nat-vent nor a WHF session owns |

Nat-vent/WHF ownership is **not** a hold, so arrival behavior during nat-vent is unchanged. The hold deliberately does not reuse `decide_scheduled_band_gate()`'s nat-vent deferral or `_sync_paused_by_door_with_live_sensors()` (that one pauses HVAC and pushes).

When a restore WOULD have happened (every classification since Issue #1208: the family is the resolved band's active edge, `_comfort_restore_family()`, not the `hvac_mode` label) but is held, `HomeDecision.restore` is False and `restore_deferred_reason` is set: no `_set_temperature_for_mode()` call and no `occupancy_comfort_restored` event; INFO `Occupancy home -- restore deferred: reason=... mode=...`; event `occupancy_restore_deferred` `{mode, reason, indoor_f}` (windowed 600 s via `_recent_duplicate`, keyed on `reason`); the welcome-home push (still subject to the near-comfort and debounce suppressions) reads "Comfort temperature will resume once {your manual thermostat change / your pending thermostat change / the open door/window} clears." The restore resumes through the normal paths (grace expiry, close/resume, next 30-min cycle). Two holds clear without any event: a pending change that resolves itself (`override_self_resolved`, "no action taken") and an open window that never caused a pause. No dedicated trigger was added for them on purpose: a second restore call site would duplicate the write `apply_classification()` already makes on every regular cycle (a double-write risk) and would re-enter `handle_occupancy_home()`'s push/event dedup. The wait is bounded by the 30-minute cycle, and comfort is already served meanwhile because the held setback band is what the chart shows and what the thermostat holds. The public accessor `occupancy_restore_hold_reason()` stays non-None until the reason clears or occupancy leaves home; `compute_target_band_schedule(restore_hold=True)` shows the setback band for today's Home timestamps up to `now`, so the chart never claims comfort the engine is not commanding.

**Held only after a setback that was sent (Issue #1425).** The pending marker behind `occupancy_restore_hold_reason()` (`_occupancy_restore_deferred_pending`) is set on a deferral only when `_away_setback_sent` is True: the thermostat was actually sent an away/vacation band (`_apply_comfort_band()` with outcome `sent` while occupancy is away/vacation) or an away/vacation time-of-use bank in this away period. `set_occupancy_mode()` clears it when the house goes away from home/guest (away to vacation keeps it); a restore clears it. A door/window pause that skipped the setback on leaving (`SUPPRESSED_PAUSED`) leaves it False, so coming home with the window still open defers the restore exactly as before but draws the home band: on 2026-11-07 the chart showed the 63-79 F setback at 12:23 while the occupant was home, for a setback the thermostat never received. The marker and the flag live in memory only (a restart clears both, as before).

**Leaving home with an unconfirmed change:** `AwayVacationInputs.override_confirm_pending` makes `decide_away_vacation_dispatch()` set `clear_override = manual_override_active or override_confirm_pending`, so away/vacation cancels the pending change (reusing `clear_manual_override()`) and applies the setback, exactly as for a confirmed override. A door pause still suppresses the setback (Fix #339, above).

Tests: `tests/test_occupancy_restore_hold.py`, `tests/test_phase2_coordinator_followups.py` (chart band, accessor). See [occupancy-dispatch-spec.md](occupancy-dispatch-spec.md).

**The away setback waits for the away timer (15 minutes by default, Issue #1433).** Occupant view: a short errand or a phone dropping off the network never sets the heat or the AC back. While the coordinator's away timer runs, `AutomationEngine._away_setback_pending` is True and `handle_occupancy_away()` (the 30-minute cycle's Away reapply, bedtime, pre-cool, the time-of-use period-start timer) and `apply_tou_away_vacation_precondition()` (the Away bank) send nothing; the timer clears the flag and applies the setback. After coming home every periodic cycle resolves the home band (`_resolved_comfort_band()` reads the live occupancy; no Away band or expansion is cached). The chart rows at 12:23 and 14:15 on 2026-11-07 (Away band 63-79 F while home, reported as #1433) were the #1425 "restore held after a setback never sent" case, written by 0.9.4/0.9.5 before 0.9.7 was deployed at 15:27; the thermostat was off and nothing was sent. Details: [Occupancy Dispatch Spec](occupancy-dispatch-spec.md#state-transitions).

**Occupancy and wakeup events (Issue #240):** The following events are emitted by occupancy handlers when a setpoint change is actually applied, making these actions visible in the dashboard timeline and AI activity report:

| Event type | Handler | Condition | Payload |
|---|---|---|---|
| `occupancy_setback` | `handle_occupancy_away()` / `handle_occupancy_vacation()` (via `_apply_occupancy_away_vacation_decision()`) | The away/vacation band was decided (windowed 600 s dedup on mode + band edges) | `{mode: "away"\|"vacation", floor, ceiling, occupancy, indoor_f}`; with a time-of-use bank (Issue #1409) also `tou_bank`, `target_f`, `hvac_mode`, `outcome`, `note`. The row is emitted BEFORE the band write on the normal path and carries no `outcome` there -- Issue #1267 (pending an owner decision on two goldens): it should follow the write with `outcome` / `held_reason` like the bedtime and wake-up rows below. The renderer already says "NOT sent" for a row whose `outcome` is not `sent`. |
| `occupancy_comfort_restored` | `handle_occupancy_home()` | Any classification (Issue #1208: warm/mild days, label `off`, restore their armed band too) and no restore hold, and a write was made (Issue #1245) | `{mode: "cool"\|"heat", target_f: float, indoor_f}` (`mode`/`target_f` = the family and resolved band edge `_set_temperature_for_mode()` actually wrote -- sleep band, aggressive savings -- recorded in `_last_mode_write`; `outcome` = `hvac_outcome_label()` of that write: `sent` / `dry_run` / `failed` / `superseded`, rendered "comfort restore NOT sent" when not `sent`) |
| `occupancy_comfort_restore_held` | `handle_occupancy_home()` | The restore ran but wrote nothing (Issue #1245): `whf_session` (WHF owns the thermostat), `blower_hold` (blower ventilating through an open window, Rule 3), `occupancy_redirect`, `no_family` -- `occupancy_comfort_restored` is NOT emitted then | `{mode, reason, indoor_f}` (windowed 600 s, keyed on `reason`). Ends the invariant watchdog's P7 away timeline like `occupancy_comfort_restored` (the occupant is home; only the write was withheld) |
| `occupancy_restore_deferred` | `handle_occupancy_home()` | Same condition, but a restore hold is active (Issue #1050, above) -- `occupancy_comfort_restored` is NOT emitted then | `{mode, reason, indoor_f}` |
| `morning_wakeup` | `handle_morning_wakeup()` | Wake-up armed the daytime band (any day type) | `{mode (day label), floor, ceiling, active, outcome, held_reason?}`. Issue #1596: emitted AFTER `_apply_comfort_band()`; `outcome` = `hvac_outcome_label()` of the band write (`sent` / `blocked` / `dry_run` / `failed` / `superseded` / `not_sent`), `held_reason` (from `_last_band_write`) when nothing was written: `whf_session`, `blower_hold`, `window_open`, `no_capable_mode`. Both are in the 600 s dedup signature, so a held wake-up followed by a sent one is two rows. Rendered "Morning wake-up ... -- NOT sent ({why})" when not `sent`; rows without `outcome` (older versions) keep their wording. `bedtime_setback` follows the same rule (no dedup). |

`occupancy_comfort_restored` is emitted on warm/mild days (label `off`) too, because their armed band is restored on arrival (Issue #1208). All of these event types are categorised as `source_label=automation` by `_event_source_label()` in `ai_skills_context.py`. The skip path (HVAC off, occupancy away at wakeup) continues to emit `morning_wakeup_skipped` as before.

**DailyRecord setback fields (Issue #151):** `handle_bedtime()` writes the following fields to `DailyRecord` on every bedtime pass — fire or skip:

| Field | Type | Set when | Value |
|---|---|---|---|
| `setback_heat_applied_f` | `float \| None` | Fire path, heat mode | Applied heat setback setpoint (°F) |
| `setback_cool_applied_f` | `float \| None` | Fire path, cool mode | Applied cool setback setpoint (°F) |
| `setback_depth_f` | `float \| None` | Fire path | Depth of setback from comfort setpoint (°F) |
| `setback_skipped_reason` | `str \| None` | Skip path | One of `"occupancy"`, `"manual_override"`, `"hvac_off"`, `"no_classification"` |

All five fields default to `None` at record creation. On a fire night, `setback_skipped_reason` stays `None`; on a skip night, all applied-value fields stay `None`. Accessible via `learning_db.py --daily` (see §Diagnostic Tools).

**Test coverage:** `tests/test_occupancy_automation.py` — 18 tests covering all cells above; `tests/test_bedtime_setback.py` — full fire/skip/field coverage.

---

<a id="dailyrecord-persistence-invariant-issue-176"></a>

> **DailyRecord Persistence Invariant (Issue #176)**
>
> `DailyRecord` counters accumulate throughout the day and are persisted to
> `climate_advisor_state.json`. When the briefing send (`_async_plan_day_for_briefing()`) creates an updated record
> after classification (e.g., after HA restart), it **MUST preserve all already-accumulated
> counters** from the existing same-day record before replacing it.
>
> Fields that must be preserved:
> `hvac_runtime_minutes`, `comfort_violations_minutes`, `manual_overrides`,
> `thermal_session_count`, `occupancy_away_minutes`, `windows_opened`,
> `window_open_actual_time`, `override_details`.
>
> **Violation:** creating a fresh `DailyRecord(...)` unconditionally resets all counters to
> zero, causing `hvac_runtime_today` to show `0.0` after a mid-day HA restart.
>
> **Fix pattern:** before constructing the new record, check whether `day_record.record`
> already exists for today's date, and carry forward all accumulated counter fields into
> the new `DailyRecord(...)` constructor call. Additionally, `_async_save_state()` must be
> called on every HVAC on→off transition (after `day_record.flush_hvac_runtime()`) so that state is
> never more than one HVAC cycle stale at restart time.
>
> **Test coverage:** `tests/test_daily_record_accuracy.py` —
> `test_daily_record_survives_briefing_after_restart`

### HVAC session / runtime edge detection (Issue #1240)

**What the occupant experiences:** switching the thermostat to heat/cool (or fan_only) while it stays idle must not be logged as hours of heating or cooling. Before the fix, `hvac_runtime_minutes` (and `thermostat_fan_only_runtime_minutes`) were credited for the whole idle window and a phantom heat/cool thermal observation was opened, skewing the briefing, the high-runtime learning pattern and `k_active`.

**Owner decision 2026-11-13 ("Never, remove it."): a heating or cooling run exists ONLY when the thermostat reports `hvac_action` `heating` or `cooling`.** A `fan`, a missing/empty hvac_action, or "a mode is selected and it is not idle" never counts as a run, for any thermostat. The #93 mode fallback and its #1240 refinement below are superseded (owner: "just because running the fan warms the house doesn't mean the heater is running ... It could just be fan on a hot day").

`coordinator._async_thermostat_changed` derives `was_running` / `is_running` from each side with `hvac_action.is_session_running`: `heating`/`cooling`, or the thermostat's own fan_only session (mode `fan_only` and hvac_action not `idle`/`off`, #912, unchanged). CA's own fan or nat-vent is never that fan_only session (Issue #986). `day_record._session_still_running` (the #1241 rollover) uses the same rule (`thermostat_reports_running`), and the chart log records the hvac_action as reported (the #109 fan->heating remap is gone).

| hvac_mode (old -> new) | hvac_action (old -> new) | Result | Why |
|---|---|---|---|
| off -> heat/cool/fan_only | idle -> idle | no session, no runtime | idle is not running |
| off -> heat | idle -> heating | session starts at the `heating` edge | reported |
| heat | heating -> idle | session ends, runtime flushed | reported |
| off -> heat | missing/empty -> missing/empty | **no session, no runtime** | owner decision 2026-11-13 (was: started by the #93 fallback) |
| heat | fan -> fan | **no session** | a fan is never a run (was: counted, #93/#986) |
| fan_only -> heat | fan -> idle | fan session ends, no heat timer started | #1240 glide case |
| heat/cool | heating -> idle, then idle -> fan (Ecobee overrun), or heating -> fan | one session, ends at the burner stop; the blower adds no runtime, no session, no observation, no cycle edge | Issue #1512 reopened |
| heat/cool | idle -> fan (lead-in) -> heating | session starts at `heating` | reported |
| heat -> off mid-run | heating -> fan -> idle | session ends at the stop | the Off-mode overrun is not a state contradiction (fan start within `BLOWER_OVERRUN_LINK_S`, 60 s, of the stop) |
| fan_only | fan | fan_only session as before | #912, unchanged |

A thermostat that never reports heating/cooling therefore has no heating/cooling runtime, no HVAC observations, no cycles and no HVAC-rate learning. Only while this climate entity has NEVER reported heating/cooling (`hvac_action_report.ever_reported` false; a re-pointed zone starts again) is the time it spends in a heating/cooling mode counted on the 5-minute tick; after `THERMOSTAT_NO_ACTION_NOTICE_S` (3 days) an occupant notice appears on Analysis, Debug and in the AI context (`coordinator.thermostat.no_report_notice`, a `debug.decision_rates` row with `source: "notice"`), naming what the decisions use instead (another primary engine in control; the defaults while it still learns; else the rates learned before, or the defaults). An entity that has reported a run never gets the notice, however long a mild spell or a vacation lasts. Its daily cost estimate is unknown (None) from day one rather than 0 (the watch is restored before yesterday's record is recovered at startup). Issue #1536: while the mode is heat/cool/heat_cool/auto and hvac_action is missing or `fan`, the sun-gain and closed-house observations are not started (a running one is abandoned with `hvac_unreported`), and `_extract_passive_windows` treats a `fan` chart row as not closed-house: excluding unknown data, not inferring a run.

Historical (superseded): Regression origin: ebbf5ab (Fix #93, 2026-04-08) widened the fallback guard from `if new_action and old_action` to "neither side heating/cooling", which swept in idle/off. The resolved session mode (`heat`/`cool`/`fan_only`, Issue #912) selects which counter the timer feeds; only `heat`/`cool` open a thermal observation.

**Day rollover (Issue #1241):** `_async_end_of_day` (23:59) flushes the running session into the day's record, which resets its timer to 23:59, and then keeps the session: the rest of the run lands in the next day's record and the live getters (`day_record.hvac_runtime_today()`, `day_record.thermostat_fan_only_runtime_today()`) keep counting, even before the first post-midnight cycle creates the new record. Before, it cleared `day_record._hvac_on_since` / `day_record._thermostat_fan_only_on_since` / `day_record.session_mode`, so a 23:00–01:00 run credited 59 min and then 0 (regression origin 239cc20; 55c81ff/#912 extended the clear). Stale-session guard: the clear was also the only daily bound on a session whose off-edge was missed (an off-edge dropped during startup coalescing), so the session is kept only while the live thermostat state still reports it running by the edge rule above (`hvac_action.thermostat_reports_running`: heating/cooling, or the fan_only session without CA's own fan or nat-vent; the mode fallback is gone, owner decision 2026-11-13). An idle, off, unavailable or missing thermostat ends it at the rollover. The in-progress thermal observation never depended on the clear; it ends at the real off-edge.

**Restart during a run (Issues #1434, #1437):** runtime and learning are treated differently on purpose. The minutes a heating, cooling or fan-only run had already run are kept in today's record: the `EVENT_HOMEASSISTANT_STOP` task flushes the runtime and saves the state, as a zone reload does (#1434, see [state-persistence.md](state-persistence.md)). The thermal model does not learn from the run's pre-restart part at all (#1437, see §5e): Climate Advisor cannot see what the equipment did while Home Assistant was down, so a fit across that gap would be invalid. After the restart, the Issue #96 late start opens a fresh observation from startup.

**Startup coalescing (Issue #1286):** the edge rule above runs in `coordinator.day_record.async_follow_run()`, which `_async_thermostat_changed` calls **before** the startup-coalescing return. Runtime and session edges are equipment facts, not occupant changes; the return exists to suppress override detection only (#321, owner decision #1235 below). Before, the session block sat after that return. If HA restarted mid-run, the Issue #96 late start armed the session at the first refresh, and if the equipment stopped inside the ~300 s window CA missed the stop. "HVAC runtime today" then kept growing for idle equipment (any flush credited it), and the heat/cool observation kept sampling idle decay. The mirror case: a start inside the window was not counted until coalescing ended (about 4 min lost). Regression origin: b17104d (Fix #321, v0.4.18) placed the early return above the existing runtime block. Pinned by `tests_ha/test_restart_stop_during_coalescing_1286.py` (heat and cool, stop and start, revert-proofed against b22acec). A whole-house fan that stops inside the window is reconciled at coalesce end by `fan_owner.reconcile()`.

| Thermostat at 23:59 | Session | Today's record | Tomorrow |
|---|---|---|---|
| `heating`/`cooling`, or `fan_only` + `fan` | kept | credited to 23:59 | rest of the run |
| mode heat/cool, no `hvac_action` | none (owner decision 2026-11-13: no run without a report; was kept by the #93 fallback) | nothing | nothing |
| `idle`/`off`, mode off, unavailable, no state | ended | credited to 23:59 (as before) | 0 |
| mode cool + `fan` while CA's fan/nat-vent runs (#986) | ended | credited to 23:59 (as before) | 0 |
| no session armed | nothing | — | — |

> **Test coverage:** `tests/test_rollover_runtime_1241.py` (heat/cool/fan_only across 23:59, live getters after the rollover, stale-session guard); `tests/test_phantom_runtime_1240.py` (idle windows, real edge after idle, cool mirror, fan_only and glide symmetry, stop-side mirror, no run without a report: the #93 fallback removed, owner decision 2026-11-13); `tests/test_hvac_session_detection.py`; real HA: `tests_ha/test_phantom_runtime_1240.py`.

---

### 6b. Warm-Day Comfort-Floor Guard _(passive safety backstop — Issue #249)_

> **SUPERSEDED (verified by grep, Issue #1073).** No production code emits `warm_day_comfort_gap` and there is no `hvac_mode == "off"` warm-day heat-up branch: `warm_day_comfort_gap` survives only as a legacy renderer/log-classification entry in `ai_skills_context.py` for old persisted events. The comfort floor on warm/hot days is now guarded by the nearest-edge selector (§6f, [comfort-edge-selection-spec.md](comfort-edge-selection-spec.md)): below the floor arms heat, and (Issue #1073) a shallow undershoot right after cooling is held for up to the window. The text below is historical context only; do not implement against it.

> **Issue #249 role change:** This guard is no longer the primary defense against the home falling below the comfort floor on warm/hot days. The comfort-band model (§6e) arms the thermostat with an explicit heat floor (`setback_heat` or `comfort_heat` depending on context) as part of every scheduled state update — the thermostat will heat the home back up without CA polling. §6b remains as a lightweight always-on safety net that fires if the band is somehow not in place or the floor is transiently breached during a transition.

When `apply_classification()` runs and the day type is `warm` or `hot` and the indoor temperature is below `comfort_heat`, the automation engine applies a comfort-floor guard to prevent the home from sitting below the comfort floor.

| Condition | Action | Event emitted |
|---|---|---|
| `day_type in (warm, hot)` AND `indoor_temp < comfort_heat` | Set HVAC to `heat`, target = `comfort_heat` (backstop) | `warm_day_comfort_gap` |
| `day_type in (warm, hot)` AND `indoor_temp >= comfort_heat` | Apply comfort band normally (§6e) | — |
| `day_type in (warm, hot)` AND indoor temp unavailable | Apply comfort band normally (fail-open) | — |

**Why this guard still exists (as backstop):** Even with the band armed, a mid-cycle transition (HA restart, manual mode change, thermostat reconnect) can briefly leave the home below the comfort floor before the next 30-minute cycle re-arms the band. §6b catches that window and fires a `warm_day_comfort_gap` event so the situation is visible in the event log.

**Primary defense (Issue #249):** The comfort-band model in §6e arms the heat floor on every `apply_classification()` call — `comfort_heat` while the occupant is home + awake (any day type), or the setback floor when away/asleep. The thermostat holds that floor autonomously between 30-minute cycles — no supervisor polling needed for normal operation. §6b activates only when the band has lapsed.

**Interaction with occupancy guards:** The comfort-floor heat command goes through `_set_temperature_for_mode()`, so occupancy-away and vacation redirection (§6a) still applies.

**Legacy events — `warm_day_state_confirmed` / `warm_day_setback_applied` / `warm_day_comfort_gap`:** retired with the comfort band (Issue #249); nothing emits them today and they appear only in old logs (Issue #1269). Before #249 `warm_day_state_confirmed` was a 30-minute heartbeat (60+ firings in 48 hours on a sustained warm day was normal). Today a warm or mild day's `hvac_mode` "off" is a day-plan label: CA arms the comfort band every cycle (`select_comfort_band`, event `comfort_band_applied`), and the nearest-edge selector picks heat or cool, so a heat or cool start inside the band is expected. The AI context (`_OPERATIONAL_DESIGN_TEXT`) says the same.

**Event frequency — `incident_detected`:** Emitted at most once per 30-min cycle per incident class (deduplicated within each call to `watch.detect_incidents()`). The proactive variant (`setpoint_mode_inconsistency`) may fire at command time inside `_set_temperature()` rather than post-cycle, once per inconsistent command issued. See [Incident Classes](incident-classes.md) for the full list of classes and their detection timing.

**Test coverage:** `tests/test_warm_day_comfort_gap.py`

### 6c. Warm-Day ODE Ceiling Guard (Issue #136) _(passive safety backstop — Issue #249)_

> **Issue #249 role change:** This guard is no longer the primary defense against the home exceeding `comfort_cool` on warm/mild days. The comfort-band model (§6e) arms the thermostat with an explicit cool ceiling (`comfort_cool`) as part of every scheduled state update — the thermostat will cool the home back down without CA polling the ODE. §6c remains as a lightweight always-on safety net. In normal operation the ODE curve, built against the armed setpoint, predicts no breach — so the guard is naturally dormant. It activates only when the band has lapsed (HA restart, manual override, thermostat reconnect) or when outdoor conditions change sharply mid-cycle before the next 30-minute re-arm.

When the day classification is `warm` or `mild` and the thermal model has a calibrated `k_passive`, the automation engine evaluates a **ceiling guard** on every 30-minute coordinator cycle. The guard fires proactively to prevent indoor temperature from breaching `comfort_cool` in situations where the comfort band is not currently holding.

#### Purpose

The guard closes the "read-render split" gap: `_build_predicted_indoor_future()` feeds the chart every 30 min with an accurate indoor forecast, but prior to Issue #136 that forecast was never routed into `apply_classification()`. The ceiling guard routes it: if the ODE curve predicts a `comfort_cool` breach and free cooling cannot keep up, the guard sets HVAC to `cool` at `comfort_cool` before (or as soon as) the breach occurs.

With the comfort band armed (Issue #249), the ODE curve is constructed against the armed ceiling setpoint and therefore predicts no breach under normal conditions — the guard is dormant. It becomes active again if the band lapses for any reason.

#### Dormancy: when the guard defers to free cooling (3-condition — Issue #247)

The guard goes **dormant** (defers to natural ventilation) only when **all three** of these hold:

1. `outdoor <= indoor` — outdoor air can in principle cool the home, **and**
2. `natural_vent.active` — windows are actually open and nat-vent is running (not merely *eligible*), **and**
3. `indoor <= ceiling threshold` — indoor is still at/under the ceiling, so free cooling is keeping up.

If any condition fails, the guard **evaluates** (and fires if the breach scan confirms a breach):

- **indoor already exceeds the ceiling** — the #247 reactive case: solar/internal gains are out-pacing the breeze, so the guard escalates to AC **even though `outdoor < indoor`**. Free cooling stays the first remediation; AC fires only when ventilation is demonstrably losing.
- **nat-vent is NOT running** (windows closed, fan override) — the #215 case: do not defer to a ventilation that is not happening.
- **outdoor has risen above indoor** — the original #136/#218 path (airflow would add heat).

> **Regression note:** Issue #218 specified this 3-condition dormancy *plus* the escalation-on-fire that clears nat-vent, but the committed fix (`676daa4`) landed only the escalation half. The dormancy stayed one-condition (`outdoor <= indoor`), so on a day where outdoor stayed below indoor the guard never woke and the escalation code was unreachable — the home sat above the ceiling for hours (re-filed as #247). The escalation-on-fire is now reachable because the dormancy correctly lifts.

**`aggressive_savings` widens the ceiling the guard defends (Issue #1093, supersedes the dormancy-only widening of earlier versions).** In normal mode the guard ceiling is `comfort_cool`. With Prefer savings on it is `comfort_cool + CEILING_ESCALATION_SAVINGS_MARGIN_F` (2.0°F) — the awake ceiling the thermostat's comfort band is armed with while awake (`awake_comfort_edges()`, Issue #1087); at night the band is armed with the sleep range but the guard still defends this awake ceiling (unchanged). Before #1093 only the dormancy test used the widened number; the breach scan, the lead time and the cool setpoint the guard wrote still used the plain `comfort_cool`, so with comfort 70-75 and savings on (armed ceiling 77) a WARM day's guard pre-cooled for a 75 breach and wrote a 75 cool setpoint underneath a 77 band. Now ONE resolved value (`ceiling_threshold`, from `_ceiling_threshold()`) feeds all four uses:

| Use | Value |
|---|---|
| Dormancy condition 3 (`indoor <= ceiling`) | guard ceiling |
| Breach scan (`temp > ceiling`) | guard ceiling |
| Lead-time `delta_t` (`ceiling - indoor`) | guard ceiling |
| Cool setpoint the guard writes (and the `ceiling_guard_fired.new_setpoint_f` / `nat_vent_ceiling_escalation.ceiling` event values; the same value is also written under the legacy key `comfort_cool` for persisted events and older readers) | guard ceiling (`OdeCeilingGuardDecision.ceiling`) |

Savings off: the guard ceiling is `comfort_cool`, so behaviour is unchanged. Scenario: comfort 70-75, savings on, trained model, WARM `off` day, non-WHF fan mode — the guard escalates for a predicted 77 breach (not a 75 one) and writes 77. `_ceiling_threshold()` takes the margin from `awake_comfort_edges()` (`comfort_band.py`), the only place the savings margin is added; it keeps its own WHF/BOTH `None` branch (unchanged by #1093; the sealed-WHF `house_sealed` exception is described below). The sleep/night band is not part of this: the guard has never read it and still does not.

**Followers that quote the same handoff (Issue #1093):** the warm-day briefing sentences ("Indoor temps are forecast to reach X around T", "AC can take over above X", "The AC will step in above X") print `awake_comfort_edges()`' ceiling; `compute_nat_vent_plan(ceiling=...)` measures `ceiling_breach_time`/`precool_start_time` (the plan's twin of the guard's scan and lead time, and the time on the Next Automation card's "AC turns on to hold the ceiling") against it; `chart_data.walk_forward_regime()` reaches the guard through `_ceiling_threshold()` (with the same `house_sealed` decision) so the forecast chart follows. `nat_vent_cutoff` and `evening_open_time` are outdoor-vs-indoor / outdoor-vs-`comfort_cool` window decisions, not the guard's handoff, and are unchanged.

#### `_ceiling_threshold()` is archetype-aware (Issue #392 Fix 1)

The ceiling threshold used in the dormancy check (condition 3 above) is computed by `_ceiling_threshold(comfort_cool)` in `automation.py`, not inlined. The helper returns a different answer depending on the configured fan archetype:

```python
def _ceiling_threshold(self, comfort_cool: float | None, *, house_sealed: bool = False) -> float | None:
    fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
    if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH) and not house_sealed:
        return None
    if comfort_cool is None:
        return None
    return awake_comfort_edges(
        {**self.config, "comfort_cool": comfort_cool},
        aggressive_savings=bool(self.config.get("aggressive_savings", False)),
    )[1]  # Issue #1093: the margin lives only in awake_comfort_edges()
```

| fan_mode | Return value | Why |
|---|---|---|
| `FAN_MODE_HVAC` | `comfort_cool` (or `comfort_cool + CEILING_ESCALATION_SAVINGS_MARGIN_F` if `aggressive_savings`) | The HVAC blower and the compressor **coexist** — the comfort band stays armed the whole time nat-vent is active (§6e / Issue #249), so handing off to AC once indoor crosses the ceiling is safe and correct. Nothing fights: the thermostat itself decides whether the compressor needs to run. |
| `FAN_MODE_WHOLE_HOUSE` / `FAN_MODE_BOTH` | `None` while any monitored door/window is open, or when no sensors are configured; **the same ceiling as `FAN_MODE_HVAC` when the whole-house fan cannot run** (Issue #1093/#1177, see below) | A whole-house fan (WHF) is **mutually exclusive** with the compressor by construction (`fan_owner.activate()` forces HVAC to `off` while a WHF session is active; see §9). A WHF is also physically guaranteed to keep converging toward outdoor temperature for as long as `outdoor < indoor` — the ceiling number says nothing about whether the WHF *will* succeed, only about how long it will take. So there is no ceiling-based handoff point for WHF: convergence is governed purely by outdoor/indoor direction, not by how far indoor has drifted above `comfort_cool`. |

**Sealed whole-house-fan homes (Issue #1093).** The WHF reasoning above only holds while a window is open: a WHF never runs on a sealed house (the sealed-house guard stops it within 30 s), so with every monitored sensor known closed it cannot help and the home behaves exactly like a non-WHF home — the guard pre-cools to the savings-aware ceiling (77 with Prefer savings on comfort 70-75, otherwise 75). Rules:

| WHF/BOTH home state | Guard ceiling |
|---|---|
| >=1 monitored sensor configured and none counts open (all closed, or a sensor unreadable for over 60 s) | same as non-WHF (`awake_comfort_edges()` ceiling) |
| any monitored sensor open | `None` — no compressor handoff (unchanged) |
| a monitored sensor unavailable / unknown / missing for under 60 s (and none open) | `None` — still counted open by the enforcer |
| a monitored sensor unavailable while Home Assistant is still starting (Issue #1389) | `None` — counted open; its 60 s start when HA has started |
| no monitored sensors configured | `None` — "no sensors" is unknown, not sealed (unchanged) |

"Sealed" here means exactly what the WHF safety enforcer means (Issue #1177, owner decision D3: "the fan cannot run" is reason enough to pre-cool): `whf_safety.house_sealed_with_known_sensors()` (name kept for history) is `whf_safety.start_blocked_by_sealed_house()`, i.e. `whf_safety_decision.house_is_sealed()` over the coordinator's one sensor reading `whf_safety.sensor_readings()`. At least one sensor is configured and none counts open, where an unavailable / unknown / missing sensor counts open for `WHF_SENSOR_UNKNOWN_GRACE_S` (60 s) and closed after. **The 60 s cannot run before Home Assistant has finished starting (Issue #1389):** a sensor reads unavailable from the shutdown until its integration loads on the next start (a group helper waits for its members; ~96 s after Climate Advisor on the production install, 2026-11-06), and its `last_changed` age includes the downtime, so it was counted closed 60 s into the start and the fan ventilating the open house was stopped. `sensor_reading(readable_for_s=)` clamps the dark time to the seconds since HA started: set up with `hass.is_running` False, the coordinator holds `whf_safety._ha_starting` (dark time 0, counted open) until `async_at_started` runs `whf_safety._on_ha_started()`, which stamps `whf_safety._sensors_readable_at` and re-arms the 60 s recheck so a dead sensor is still acted on a minute later. A reload (HA already running) passes `None`: the sensor's own age decides, unchanged. So a sensor that has been dead for over a minute -- which makes the enforcer refuse or stop the fan -- also arms this guard; before #1177 it kept the guard dormant ("unknown is not sealed", the #1093 `_all_sensors_known_closed()` / `_state_is_known_closed()` predicates, now removed), a home with neither a runnable fan nor a pre-cool. The same reading feeds the P9 promise, so the three judges cannot disagree. `_any_monitored_sensor_open()` is unchanged (a dark sensor is not "open" for the nat-vent/fan-start decisions). Only the guard and the chart forecast pass `house_sealed=`; the nat-vent activation gate (`nat_vent_gate._resolve_ceiling_threshold`, a window-open decision evaluated for a window that is opening or forecast to open) keeps the archetype-only `None`.

**Chart forecast (Issue #1093).** `chart_data.walk_forward_regime()` receives the ceiling from `_ceiling_threshold(..., house_sealed=whf_safety.house_sealed_with_known_sensors())`, the same predicate and the same number the live guard uses, so the predicted activity and forward effective target show the escalation a sealed WHF home gets. Sensor state is only known now, so the walk **holds the current sealed state for every forecast hour**, with one exception: in a forecast hour where the walk plans a nat-vent/WHF session the windows are open and the fan owns the cooling, so the guard step is skipped for that hour (the FSM's `NOT_EVALUATED_WHF_ARCHETYPE` defer in `classification_fsm.py`). An unsealed WHF home has `ceiling_threshold=None` and never escalates in the walk, as before. Reader audit for a sealed WHF home: guard resolver (`_resolve_classification_fsm_state`) and the coordinator forecast walk -- both now a number, which is the change; guard dormancy -- cannot apply (needs nat-vent running, impossible sealed) so the breach scan decides; nat-vent gate -- unchanged. The guard never starts the AC under a running fan: the classification FSM defers before the guard whenever a WHF session owns the thermostat (`fan_owner.owns_hvac()`), and `_set_hvac_mode`/`_set_temperature` refuse an active mode while one does (Issue #392 Fix 1b). A window opening after the guard fired pauses HVAC through the unchanged door/window path.

The ODE ceiling guard's dormancy check (condition 3, above) treats `ceiling_threshold_val is None` as "ceiling condition satisfied" — i.e. for WHF, dormancy collapses to `outdoor <= indoor AND natural_vent.active` (no ceiling term at all). For `FAN_MODE_HVAC`, dormancy still requires `indoor <= ceiling_threshold` exactly as before Issue #392.

**Why this had to change (Root Cause of Issue #392):** before this fix, the guard applied the same ceiling-based dormancy rule to both archetypes. For `FAN_MODE_WHOLE_HOUSE`, this meant that once indoor ticked one degree past `comfort_cool`, the guard would escalate to `cool` — which deactivates the WHF and forces HVAC to `cool` (per the mutual-exclusion contract) — even though outdoor was still comfortably below indoor and the WHF would have converged on its own. The very next reactivation check (any of the four gate sites in §17) would then see `outdoor < indoor` still holds and turn the WHF back on, which forces HVAC back to `off`, undoing the guard's `cool` command. That produced the `off→cool→off→cool` oscillation reported in #392 (repeating roughly every 5 minutes between 18:53 and 18:58). Making `_ceiling_threshold()` archetype-aware removes the false ceiling trigger for WHF entirely — see §17 for the matching change to the four reactivation gate sites, and "Structural WHF/AC Mutual Exclusion" below (§9, Issue #392 Fix 1b) for the structural guard that also closes a related but separate gap (mutual exclusion not being enforced everywhere HVAC mode is written).

**Test coverage (Issue #392):** `tests/test_nat_vent_activation.py`, `tests/test_fan_control.py`, `tests/test_whole_house_fan_hvac_suppression.py` — exact function names pending as of this doc pass; see those files directly for current coverage of archetype-aware ceiling behavior.

**On escalation the guard clears nat-vent** (Issue #218 part 2): if `natural_vent.active` is true when the guard fires, it deactivates the fan, sets `natural_vent.active = False` (via `natural_vent.end_nat_vent_session()`, gated on the fan command's actual result — see Issue #931 note above), and emits `nat_vent_ceiling_escalation` before switching to `cool` — so free cooling does not fight the compressor. As of Issue #934, that event emission is itself gated on the `fan_owner.deactivate()` result: it is skipped when the result is `FanCommandResult.RATE_LIMITED_DUP` (the fan-stop command was deferred by the 300s anti-cycling floor and never actually executed — already reported once by the deferral itself), matching the away-ceiling exit sites' identical gate (§ above, "sole writer of the session flags"). A `RATE_LIMITED_NEW` result (the first report of a new deferral window) still emits the event, same as those sibling sites. Observe-only (Issue #1304) emits no `nat_vent_ceiling_escalation` at all, and a `DRY_RUN` fan stop keeps the session (see §17 "Observe-only fan commands record nothing").

#### Guard conditions

| Condition | Action |
|---|---|
| `k_passive is None` OR `k_passive >= 0` | Skip — no calibrated passive model |
| `confidence_k_passive == "none"` | Skip — model not yet trustworthy (the bridge exception was removed in Issue #1512) |
| Occupancy away or vacation | Skip — handled by upstream occupancy guards (§6a) |
| `predicted_indoor` is empty or None | Skip — no ODE curve available (fresh install, no physics gate) |
| Outdoor temp unavailable or missing | Skip |
| `outdoor <= indoor` **AND** `natural_vent.active` **AND** `indoor <= ceiling threshold` | Dormant — free cooling is actually viable; guard defers to nat-vent (see 3-condition dormancy below) |
| `_find_ceiling_breach_time()` returns None | Dormant — no breach predicted above threshold |
| Breach threshold | Guard fires at the plain ceiling (`comfort_cool`, or `comfort_cool + 2 F` with Prefer savings, Issue #1093); the former bridge-home `+1.0°F` tolerance was removed in Issue #1512 |
| `k_active_cool` not learned (None) | Guard fires with `CEILING_PRECOOL_FALLBACK_MIN = 120` min lead time |
| All conditions met | Evaluate lead time; fire if breach is within window |

#### `_find_ceiling_breach_time()` — module-level helper in `indoor_prediction.py`

Scans `predicted_indoor` (a list of `{"ts": ISO-string, "temp": float}` dicts from the ODE curve) for the first entry where `temp > comfort_cool + tolerance`. Returns the `datetime` of that entry, or `None` if no entry exceeds the threshold or the curve is empty.

```
signature: _find_ceiling_breach_time(predicted_indoor, comfort_cool, tolerance=0.0) → datetime | None
```

The guard inlines this scan inside `automation.py`'s `apply_classification()` to avoid a circular import between `automation.py` and `coordinator.py`. The standalone function in `coordinator.py` is used by `tests/test_prediction.py` and the morning briefing path.

#### Lead time formula

When the breach timestamp is found, the guard computes how far in advance to start cooling:

```
if k_active_cool is not None and abs(k_active_cool) > 0:
    lead_time_min = ((comfort_cool − current_indoor) / abs(k_active_cool)) × 60 × 1.3
    # Issue #1517: with k_passive and an outdoor reading this is instead the leak-aware time (§5b) x 1.15
else:
    lead_time_min = CEILING_PRECOOL_FALLBACK_MIN  # 120 min

lead_time_min = clamp(30, 240)
```

The `1.3×` safety margin ensures cooling begins early enough even on hotter-than-modeled days. The clamp floor (30 min) prevents firing immediately on a trivially small delta; the clamp ceiling (240 min) prevents over-committing 4+ hours in advance.

**`k_active_cool = None` is the normal case** for any home in its first cooling season (including non-bridge homes that have never recorded a cooling cycle). The 120-minute fallback is the common path, not an edge case.

#### Fire condition

```
if hours_to_breach <= lead_time_min / 60:
    → set HVAC to "cool", target = comfort_cool
    → emit "ceiling_guard_fired" event
```

HVAC is set to `cool` at `comfort_cool` (not below — this is ceiling defense, not pre-cooling below comfort). The target deliberately avoids the `-2°F` offset used for hot-day pre-conditioning (§4).

#### Already cooling at or below the ceiling: the guard sends nothing (Issue #1230 R6, X1)

Occupant view: on a warm "off" day the thermostat is already cooling at 74 F because the comfort band armed it. The guard used to re-send `cool` and the same setpoint every 2 hours (and write an Activity row "ODE ceiling guard fired ... setpoint 74 -> 74"), and from bedtime, when the house was still at or above 74 F, every 30-minute cycle the sleep band wrote 72 and the guard wrote 74 in the same second, so the bedroom was held at 74 F instead of the 72 F sleep ceiling, with 2-3 extra thermostat commands per half hour (a counted write on a cloud thermostat).

Rule (one rule, v3 and v4 alike), evaluated after the breach is confirmed and the lead time reached, and after any nat-vent end: **if the thermostat mode is `cool` and its setpoint is `<=` the guard ceiling (+0.05 F), whoever set it (the comfort band, the sleep band, an occupant), the guard writes no mode, no setpoint and records no `ceiling_guard_fired`; it only arms the cooling family and returns.** The guard never raises a cool setpoint. It still acts exactly as before when the thermostat is `off` (a lapsed band: HA restart, thermostat reconnect), in `heat` (subject to the selector-preview gate, Issue #1066) or `cool` above the ceiling. Observe-only (Issue #1304) is unchanged (the skip needs real writes). There is no timer and no stored state: the R6b `_ceiling_guard_fired` record and its 2-hour window were removed; the test reads the thermostat's own state, so an occupant's change is respected automatically.

Origin: an original design gap since Issue #1093 (0.8.8: the guard defends the awake ceiling and never read the sleep band), exposed by R6b because v4's no-AC baseline predicts the breach on every warm cycle (v3's curve rarely does; 0.9.3 with a v3 curve that predicted a breach gave 23 mode writes on the synthetic day). It is not a heat/cool alternation: `mode_flips` were equal for v3 and v4 on every recorded day. Mirror (activate/deactivate): the guard has no exit writer, once cool is armed at the ceiling the comfort-edge selector owns the thermostat and the selector-preview gate stops the guard writing cool while the selector guards the floor; there is no predictive HEAT writer (§6f), so there is no heat-side mirror to fix. **Known expected behaviour: same-moment comfort-band repeat (Issue #1394, won't fix).** At bedtime (and wake-up) the bedtime/wake-up handler arms the sleep/wake band and the classification re-arm of the same half hour arms the identical band about a second later, so the thermostat receives the same `set_temperature` twice (the two paths log different reasons, "bedtime — sleep band" then "daily classification"). This is intended: the owner-confirmed rule (Issue #590 Finding D) is that the thermostat command is never deduped — only the `comfort_band_applied` announcement is — so there is no extra Activity row, the setpoint is identical, and the second write is a free retry for cloud thermostats that occasionally drop a write. Cost: about two extra writes a day, no comfort or control effect, no drift. A same-tick skip was tried in #1230 R6 and reverted (it broke the real-HA positive control `tests_ha/test_escaped_bugs.py::test_positive_control_automation_on_commands_thermostat`); the owner closed #1394 as won't fix on 2026-11-06. It is not the Ecobee dedup bypass (the `hvac_mode` kwarg on every `set_temperature`). Pinned by `tests/test_ceiling_guard_state_skip_r6.py::test_bedtime_band_then_the_same_half_hours_re_arm_writes_twice` and the golden pair `r6b_warm_off_day_no_redundant_guard_writes__v3/__v4` (after 22:29 exactly `[72, 72, 72, 72]`).

Tests: `tests/test_ceiling_guard_state_skip_r6.py`; golden drafts `tools/simulations/pending/r6b_warm_off_day_no_redundant_guard_writes__v3.json` / `__v4.json` (exact mode and setpoint writes over a warm off day); the signed golden `warm_day_ceiling_breach_ac_defense` now asserts the thermostat state at 12:30 instead of a redundant firing.

#### Weather-change resilience (stateless design)

The guard is fully stateless — no `_ceiling_precool_scheduled` flag. On each 30-min cycle, `apply_classification()` recomputes the ODE curve from fresh forecast data and re-scans for breach. Consequences:

- **Forecast improves** (cold front arrives, outdoor temperature drops): `_find_ceiling_breach_time()` returns `None` → guard goes dormant automatically on the next cycle, no cancellation logic needed.
- **Forecast worsens** (heat dome arrives): breach crosses into the lead time window → guard fires on the cycle when it first qualifies.
- **HVAC already cooling** (guard or band put it there): the guard sends nothing while the thermostat cools at or below the guard ceiling (above). Warm-day classification (`hvac_mode="off"`) will naturally stop cooling on the next cycle once indoor drops below `comfort_cool`, because the comfort-floor guard (§6b) will not re-heat at that point.

#### Bridge homes (removed)

Bridge homes (`k_vent_window` standing in for `k_passive`) and their breach tolerance were removed in Issue #1512: the `k_passive_via_bridge` input and `CEILING_BRIDGE_TOLERANCE_F` constant no longer exist.

#### Constants

| Constant | Value | Purpose |
|---|---|---|
| `CEILING_PRECOOL_FALLBACK_MIN` | `120` | Lead time (minutes) when `k_active_cool` is not learned |
| `CEILING_ESCALATION_SAVINGS_MARGIN_F` | `2.0` | Overshoot tolerated above `comfort_cool` before escalating in `aggressive_savings` mode (Issue #247) |

Both are defined in `const.py`.

#### Interaction with §6b comfort-floor guard

The ceiling guard runs **after** the comfort-floor guard in `apply_classification()`. The comfort-floor guard runs inside the `hvac_mode == "off"` branch; the ceiling guard is a separate block also gated by `classification.hvac_mode == "off"`, so it evaluates regardless of whether the floor guard fired.

In practice the two guards do not conflict: if indoor is below `comfort_heat` (floor guard fires), indoor is well under `comfort_cool`, so `_find_ceiling_breach_time()` finds no breach above the ceiling and the ceiling guard is dormant via that row (regardless of the 3-condition dormancy). A home simultaneously below the comfort floor and predicted to breach the ceiling is a degenerate condition that resolves naturally — the floor guard heats, the next cycle re-evaluates both guards with updated temperatures.

#### Emitted event

`ceiling_guard_fired` — payload: `{breach_time: ISO, hours_to_breach: float, lead_time_min: int}`. Visible in the Daily Record's event list. Used by the morning briefing to determine pre-cool start time for the warm-day narrative (§Part 2 of the plan).

**Observe-only (Issue #1301).** With automation switched off the guard still decides, but its `set_hvac_mode`/`set_temperature` writes come back `DRY_RUN` (nothing reaches the thermostat). Then no `ceiling_guard_fired` is emitted (before, the row claimed `mode: off->cool` for a switch that never happened); the decision is logged at INFO as `[DRY RUN] ODE ceiling guard would switch to cool at <ceiling> (breach predicted at HH:MM, ...)`. Nothing is stamped as commanded and no `ode_guard` mode change is recorded, so the selector's "cool ran recently" clock does not move. The `arm_comfort_family("cooling")` call (Issue #843) still runs: `_comfort_mode_family` is a compatibility attribute that no production decision reads (the selector reads the thermostat's real mode, and in observe-only `_last_resolved_family`, Issue #1066 F2c), and the selector itself writes it in observe-only too; the harness `comfort_family` assertion reads it. Tests: `tests/test_ceiling_guard_observe_only_1301.py`.

**Test coverage:** `tests/test_warm_day_comfort_gap.py` — `TestCeilingDefenseActive`, `TestCeilingPreCoolFallback`, `TestCeilingWeatherChange`, `TestCeilingDefenseManualOverride`. `tests/test_prediction.py` — `TestFindCeilingBreachTime`.

---

### 6d. MILD Day Dynamic Window Close Time (Fix C, Issue #147)

Prior to Issue #147, MILD day window scheduling used hardcoded `time(10, 0)` (open) and `time(17, 0)` (close) in `classifier.py`. These values were magic literals that could not be overridden by the thermal model, even on days when the ODE could predict the actual indoor–outdoor crossover time.

#### Before Fix C

```python
# classifier.py (pre-v0.3.46) — lines 118–119
self.window_open_time = time(10, 0)  # always 10am
self.window_close_time = time(17, 0)  # always 5pm
```

These literals were correct as a starting guess but systematically incorrect for any home whose indoor–outdoor crossover does not fall at 5pm.

#### After Fix C

**Constants moved to `const.py`:**

```python
MILD_WINDOW_OPEN_HOUR = 10  # MILD-day window open fallback (was hardcoded in classifier.py)
MILD_WINDOW_CLOSE_HOUR = 17  # MILD-day window close fallback
```

**`classifier.py` now uses the constants:**

```python
self.window_open_time = time(MILD_WINDOW_OPEN_HOUR, 0)
self.window_close_time = time(MILD_WINDOW_CLOSE_HOUR, 0)
```

**`briefing.py` applies ODE timing when available:**

**Correction (Issue #534, 2026-07-28):** this section previously described a shared helper,
`_derive_natural_vent_events(predicted_indoor_future, predicted_outdoor_future, comfort_cool,
k_active_cool)`, as wired into the MILD day briefing path. That was aspirational, not actual —
the function existed and was unit-tested but had zero production call sites, and `_mild_day_plan()`
used the static `c.window_close_time` unconditionally. It has now been wired up, but via
`_derive_warm_day_events()` directly (the same function warm days use), not
`_derive_natural_vent_events()` — that helper's documented input shape (`list[float]`,
hour-indexed) does not match what `_build_predicted_indoor_future()` actually produces
(`list[{"ts", "temp"}]`, the same shape warm-day curves use), so it remained unused/dead code
until **Issue #535** removed it outright (see below). `generate_briefing()` computes
`mild_events` for MILD days the same way it already computes `warm_events` for warm days
(identical call shape), and passes it to both `_generate_tldr_table()` (header row) and
`_mild_day_plan()` (conversational body).

**Comfort-floor hardening (Issue #535, 2026-08-30):** `nat_vent_cutoff` previously came from a
bare `outdoor >= indoor - 1°F` scan (`_nat_vent_cutoff_reached()`) — only half of the real
activation gate's predicate. The live gate, `decide_nat_vent_gate()` in `nat_vent_gate.py`
(Issues #411/#417), requires **four** conditions, including `indoor > comfort_heat`.
`_derive_warm_day_events()` now takes optional `comfort_heat_raw`/`sleep_heat`/
`in_sleep_window_fn` params; when supplied, it also scans `predicted_indoor` for the first
timestamp where indoor drops to `resolve_comfort_heat(comfort_heat_raw, sleep_heat,
in_sleep_window_fn(ts))` (the same sleep-aware floor resolver `decide_nat_vent_gate()` uses,
extracted to a standalone function in `nat_vent_gate.py`). `nat_vent_cutoff` becomes whichever
of the outdoor-crossing or floor-crossing timestamps is earlier, and a new
`nat_vent_cutoff_reason` field (`"outdoor_rise"` / `"comfort_floor"`) records which one won —
`_warm_day_plan()` uses it to pick between two close-time sentences ("...after that the outdoor
air will be warmer than inside" vs. "...to hold the heat in"). `generate_briefing()` resolves
the three optional params from its `runtime_config` argument for both `warm_events` and
`mild_events`; when `runtime_config` is omitted (direct test calls), the floor scan is skipped
and behavior is identical to before #535.

**UPDATE — Issue #847 (2026-09-04):** the "no confirmed production incident" caveat below is
now historical, not current status. #535's own note that this branch shipped as *preemptive
hardening with no live-outdoor sanity check* turned out to predict exactly the drift class that
#847 found in production: a WARM-day briefing froze a `comfort_floor` reason at generation time
("hold the heat in," 8:00 AM) while the Next Automation card recomputed live every cycle and
had already moved to `outdoor_rise` ("outdoor will stop helping," 11:00 AM) — two contradictory
framings of one fact, on the same dashboard. #847's five-whys chain traced this to the same
recurring duplication-drift pattern documented in project memory
(`project_natvent_duplicate_threshold_logic`): the *time* half of this value had already been
unified onto one shared `window_advice.plan` object (#814/#817/#818), but the *reason→phrase*
mapping was still two independently-written inline branches, and the briefing's staleness check
(`BriefingLive.regenerate_if_stale()`) never watched `nat_vent_cutoff`/`nat_vent_cutoff_reason`
for drift at all.

The fix, landed in #847:
- **One shared phrase helper**, `nat_vent_plan.describe_nat_vent_cutoff_reason(reason: str |
  None) -> str` (next to `compute_nat_vent_plan()`), is now the single source of truth for
  reason→sentence wording. It returns a phrase *fragment*, not a full sentence — each caller
  interpolates it into its own sentence shape: `"comfort_floor"` → `"since indoor's already down
  to your comfort floor"` (reworded by Issue #869 — see the UPDATE below; was `"to hold the heat
  in"` at the time #847 landed); `"outdoor_rise"` or `None` → `"before outdoor air warms past
  indoor"`. `_warm_day_plan()` and
  `_mild_day_plan()` (which previously had no reason branch at all — always said "to trap the
  warmth" regardless of the underlying cutoff reason) interpolate this same fragment instead of
  maintaining independent branches or wording. **`status.next_automation_action()` was a third
  call site until Issue #849 removed it**: the candidate it fed (`nat_vent_cutoff` → "Close
  windows...") told the occupant to physically operate windows, an action CA has no actuator for
  — a distinct ontology violation from the phrasing-drift bug this section fixes, not a reason to
  reintroduce the branch. The shared helper's two remaining call sites (`_warm_day_plan()`,
  `_mild_day_plan()`) are unaffected.
- **A live sanity check** on the `comfort_floor` reason reuses the **existing**
  `free_cooling_direction_ok(outdoor_temp, indoor_temp)` in `temperature.py` — the same #428
  guard already used by the `next_human_action` sensor and the economizer gate — no new
  predicate was written. Before the helper's call sites emit the `comfort_floor` fragment, they
  confirm the comfort-floor risk still holds against current live readings; if it no longer
  does, the phrase falls back to the `outdoor_rise` fragment instead of asserting a stale claim.
  Each override site logs a WARNING with the indoor/outdoor temps and the original→displayed
  reason. This is the check #430 asked for and never got — #847 closes #430 as its direct fix.
- **A third staleness trigger** in `BriefingLive.regenerate_if_stale()`, alongside the
  existing `day_type` and `today_high` triggers: new frozen-comparison state
  `_nat_vent_cutoff` (datetime|None) / `_nat_vent_cutoff_reason` of the briefing part
  (str|None) — mirroring the existing `_today_high` pattern exactly, persisted as
  `briefing_state.briefing_nat_vent_cutoff` / `briefing_state.briefing_nat_vent_cutoff_reason`
  in the state JSON — triggers regeneration when the live `nat_vent_cutoff` drifts by more than
  `const.BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES = 45.0` (half the ~60-min
  forecast-hour step size, well below the 3-hour drift the reported incident showed) or when
  `nat_vent_cutoff_reason` flips, so a frozen briefing can no longer silently fall behind the
  live card the way it did in the reported incident.
- **Issue #788 (reopened) — reopen/recovery sentence was a computation bug, not a wording
  gap:** an earlier round on this issue (see history below) treated the contradiction as a
  phrasing mismatch and patched `briefing.py`'s reopen sentence to say "once outdoor air cools
  back below indoor" for a `comfort_floor` cutoff instead of "this evening." That shipped a
  self-contradictory briefing anyway ("Close up at 8:00 AM to hold the heat in" ... "Reopen
  windows around 9:00 AM once outdoor air cools back below indoor") because the deeper bug was
  never in the wording — it was in `compute_nat_vent_plan()` (`nat_vent_plan.py`) computing
  `recovery_time`/`nat_vent_recovers` the same way for both cutoff reasons. A `comfort_floor`
  cutoff fires only in the branch where the `outdoor_rise` crossing did **not** win the race
  (`elif floor_crossing is not None`) — meaning outdoor is *already* below indoor at cutoff
  time. Scanning forward for "outdoor drops back below indoor" from that starting point finds a
  false "recovery" minutes to ~1 hour later, not because anything changed, but because the
  condition was never really unmet. No wording fix can repair this: reopening windows shortly
  after closing them specifically to protect indoor temperature from dropping further would
  undo the very reason they were closed.

  **Fix (this round):** `compute_nat_vent_plan()` now gates the `recovery_time` scan on
  `result["nat_vent_cutoff_reason"] == "outdoor_rise"` — `recovery_time`/`nat_vent_recovers`
  stay at their `None`/`False` defaults for `comfort_floor` cutoffs. `briefing.py`'s
  `_warm_day_plan()` needed no branch of its own once this landed: `_nat_vent_recovers` is
  simply `False` for `comfort_floor` cutoffs, so the reopen sentence is omitted entirely rather
  than reworded. The dead `_nat_vent_cutoff_reason == "comfort_floor"` phrasing branch this
  section previously described was removed as part of the same fix — see `nat_vent_plan.py`'s
  `compute_nat_vent_plan()` docstring and the comment above its `recovery_time` block for the
  authoritative statement of this restriction.

  **Known gap, intentionally not addressed here:** there is no `comfort_floor`-specific reopen
  signal in the codebase today (e.g., "reopen once indoor rises N° above the comfort floor") —
  reopening was never a modeled part of that gate's off-ramp. Suppressing the invalid
  `outdoor_rise`-shaped signal is the correct scope for this bug fix; designing a new,
  indoor-floor-based reopen signal for `comfort_floor` days is a separate feature/design
  decision, not attempted here.

**UPDATE — Issue #869 (2026-09-06):** on a WARM day the `nat_vent_cutoff_reason` flipped between
`comfort_floor`/`outdoor_rise` within the same morning, jumping the displayed close time (7:00 AM
→ 9:00 AM) and producing contradictory briefing framing ("hold the heat in" vs. "before outdoor
air warms past indoor" for the same underlying fact) minutes apart.

Five-whys root cause: `window_advice.plan` — meant to be a stable, single-per-cycle cache
(#817) — was actually being recomputed dozens of times between 6:00–8:21 AM, confirmed against
live logs (`tools/ha_logs.py`). The 30-min `update_interval` is not the only rebuild trigger:
`coordinator.py`'s indoor/outdoor temperature state-change listeners (predates #817, traces to
Fix #327) call `async_request_refresh()` on every sensor update (Issue #1032 correction: they never did — the outdoor listener refreshes the cached outdoor value through `readings.refresh_outdoor_temp()` → `_apply_outdoor_temp()`, the indoor listener only runs `natural_vent.fan_thermostat_check()`), and those sensors report far
more often than every 30 minutes. `compute_nat_vent_plan()` races two independent crossing scans
(`nat_vent_plan.py`) — `outdoor_crossing` (outdoor rises above indoor) vs. `floor_crossing`
(indoor drops to the comfort floor) — and on a knife-edge day these two crossings land within
minutes of each other, so small shifts in the live sensor reading between recomputes flip which
one wins. Nothing sustained a reason transition before accepting it, unlike the time-drift check
next to it in `BriefingLive.regenerate_if_stale()`.

**Fix:** a new `_stabilize_cutoff_reason()` method (now in `window_advice_live.py`) wraps every
`compute_nat_vent_plan()` call in `compute_plan()`. It sustain-confirms a
`nat_vent_cutoff_reason` transition — via `confirmed_transition.py`'s existing
`resolve_candidate_since()`/`is_confirmed()` primitive, the same shared sustain-confirmation
mechanism `nat_vent_exit.py`'s exit reasons and the comfort-family switch lockout already use
(project-owner DRY mandate: one implementation, not a new hand-rolled debounce tracker for a
third consumer) — requiring the new reason to be the standing candidate for
`NAT_VENT_CUTOFF_REASON_SUSTAIN_S = 90.0` seconds (`const.py`) before accepting it.
Acceptance is checked only when a recompute actually happens, so on an install with
sparse sensor-triggered recomputes (only the 30-min timer firing), a genuine change can
be accepted later than 90 seconds after it first appeared — the guarantee is "at least
90 seconds of standing candidacy," not "within 90 seconds." Until confirmed, the
previously-accepted `nat_vent_cutoff`/
`nat_vent_cutoff_reason` pair is held. A transition where either side is `None` (the nat-vent
window appearing/disappearing entirely, not a race between two live reasons) bypasses the sustain
window and applies immediately, mirroring the "one side has a cutoff and the other doesn't →
always regenerate" precedent already established in `BriefingLive.regenerate_if_stale()`.

**Scope — deliberately narrow:** only the `nat_vent_cutoff`/`nat_vent_cutoff_reason` pair is
stabilized. Every other key in `window_advice.plan` (`comfort_floor_crossing_time`,
`ceiling_breach_time`, `precool_start_time`, `any_nat_vent_window`, `nat_vent_recovers`,
`recovery_time`) continues to update fresh every cycle, unstabilized. This is intentional, not an
oversight: `comfort_floor_crossing_time` is consumed for display and nat-vent planning (the ODE floor guard that once read it was removed in Issue #1066, §6f), and must never lag behind the live
computation — freezing the whole cached dict while a reason flip settles would silently stall
that input. Only the display-facing (and, see below, control-boundary) cutoff/
reason pair is protected.

**Blast radius beyond display text:** `automation.py`'s `_is_within_planned_window_period()` (see §16) reads
`self._nat_vent_cutoff` and `self._nat_vent_cutoff_already_reached` — propagated from
`window_advice.plan["nat_vent_cutoff"]` / `["nat_vent_cutoff_already_reached"]` via
`apply_classification()` (Issues #817, #1231) — as a real control boundary: the end of the planned window
period, not just briefing text. A cutoff-*reason* flip therefore moved that boundary on knife-edge mornings;
the sustain-confirm above holds the cutoff/reason/evening-open trio during a pending flip, so both the display
value and the boundary share the fix. It does **not** freeze the cutoff time against ordinary recomputes, and
`nat_vent_cutoff_already_reached` is held with them (Issue #1231): it describes the held cutoff, and the engine
ends the period on it.

**Wording (separate from the stabilization fix, same issue):**
`describe_nat_vent_cutoff_reason()`'s `comfort_floor` phrase was reworded away from
`"to hold the heat in"` — see the mapping update above — since it read backwards on the WARM/MILD
day framing (both day types are banking coolness for later; "hold the heat in" sounds like a
winter/heating framing).

*(Superseded text retained below for historical context — do not treat "no confirmed production
incident" as current status; see the Issue #847 update above.)*

No confirmed production incident motivated this fix —
see project memory `feedback_verify_before_confirmed_bug` — it closes a latent gap the
recurring nat-vent duplication-drift pattern (`project_natvent_duplicate_threshold_logic`)
predicted would eventually reappear in a forecast-curve consumer.

> **DOC RULE (Issue #847; scope corrected by #849):** any new `nat_vent_plan` field that is
> rendered as user-facing text in more than one place MUST go through
> `describe_nat_vent_cutoff_reason()` (or its successor, if the mapping's scope grows beyond
> cutoff reasons) — do not add a second inline `if nat_vent_cutoff_reason == "..."` branch
> anywhere else. This is the guardrail the #847 five-whys found missing after three prior rounds
> of fixes on this exact pair of briefing call sites (#428/#430, #518/#528,
> #535/#788/#814/#817/#818) — each prior fix solved its own reported symptom without leaving
> behind an enforcement mechanism for the next field. If you are adding a new field to
> `nat_vent_plan` and it needs user-facing phrasing in two places, extend the shared helper;
> if you are tempted to write a second branch "just for this one case," that temptation is
> exactly how this bug recurred four times. **The "Next Automation card" was originally listed
> as a consumer alongside the briefing body; Issue #849 removed the card's cutoff-reason
> candidate entirely** (an occupant-action ontology violation, not a phrasing bug this rule
> would have caught), so the phrasing-symmetry guarantee this rule provides now applies only
> within briefing.py's own two call sites (`_warm_day_plan()`, `_mild_day_plan()`) — a future
> third consumer would still need to route through this same helper, but the card is not one.

When a predicted indoor/outdoor forecast curve is available (thermal model calibrated):
- MILD day window close time = `nat_vent_cutoff` (earlier of: outdoor temp ≥ indoor − 1°F, or
  indoor ≤ the sleep-aware comfort floor — Issue #535)
- Fallback when no forecast curve is available = `time(MILD_WINDOW_CLOSE_HOUR, 0)` (5pm), unchanged
  from before this fix

#### Impact Cascade from Solar Phase Offset Correction

The following cascade applies to both warm and MILD days when `solar_phase_offset_h` is correctly learned:

1. `solar_phase_offset_h` corrects `_solar_factor` → ODE models solar input peaking at 3–5pm instead of 1pm
2. ODE predicts indoor rise more slowly through the morning (less solar input before 3pm)
3. `nat_vent_cutoff` (the hour when outdoor ≥ indoor − 1°F) shifts **~1–2 hours later** → windows stay open longer, more free cooling is captured
4. `ceiling_breach_time` (the hour when indoor > `comfort_cool`) also shifts later → AC starts later
5. `precool_start_time` shifts with it → no wasted early AC run while natural ventilation still has capacity
6. **Net effect:** extended natural ventilation window, reduced AC runtime, improved energy efficiency

#### Decision Table

| Condition | MILD day open time | MILD day close time | Source |
|---|---|---|---|
| ODE unavailable (fresh install, no physics gate) | `time(MILD_WINDOW_OPEN_HOUR, 0)` | `time(MILD_WINDOW_CLOSE_HOUR, 0)` | `const.py` constants |
| ODE available, `nat_vent_cutoff` computable | `time(MILD_WINDOW_OPEN_HOUR, 0)` | `nat_vent_cutoff` (dynamic, ~12–17 depending on solar offset) | ODE curve |
| ODE available, `nat_vent_cutoff` returns None (outdoor always > indoor) | `time(MILD_WINDOW_OPEN_HOUR, 0)` | `time(MILD_WINDOW_CLOSE_HOUR, 0)` | Fallback |

The open time is always `MILD_WINDOW_OPEN_HOUR` (10am). Only the close time is dynamic.

#### Constants

| Constant | Value | File | Notes |
|---|---|---|---|
| `MILD_WINDOW_OPEN_HOUR` | `10` | `const.py` | Was hardcoded literal in `classifier.py:118` |
| `MILD_WINDOW_CLOSE_HOUR` | `17` | `const.py` | Was hardcoded literal in `classifier.py:119` |

**Test coverage:** `tests/test_solar_phase.py` — `TestMildDayDynamicScheduling`:
- `test_mild_day_uses_const_fallback_when_no_ode`
- `test_mild_day_close_time_uses_ode_crossover`
- `test_mild_day_constants_in_const_py`

---

### 6e. Comfort-Band Programming (Issue #249)

The home is held inside the comfort band continuously by the thermostat itself — recurring afternoon ceiling drift (Issues #136/#218/#247) becomes structurally impossible because the ceiling setpoint is always armed, not re-armed reactively 30 minutes later.

> **`ComfortBand.active` is the day-type default edge, and since Issue #1066 it is only a tie-break.** `select_comfort_band()` still sole-owns `ComfortBand.floor`/`ComfortBand.ceiling`/`ComfortBand.active`, but which HVAC family is actually commanded is decided each evaluation by [§6f](#6f-comfort-family-nearest-edge-arming-issue-1066--supersedes-827843858867-settling-guard-issue-1073)'s nearest-edge selector from indoor temperature and the thermostat's real mode. `active` is used only when that mode is unknown. The band edges (and therefore the chart's Target Band) do not move; only which edge is armed does.

#### The One-Decision / One-Actuation Model

Every scheduled state handler (classification apply, bedtime, morning wakeup, occupancy change) does two things and only two things:

1. **Decide the band** — call `select_comfort_band(...)` to produce a `ComfortBand(floor, ceiling, active, reason)`.
2. **Actuate the band** — call `_apply_comfort_band(band)` to emit the right command shape for the thermostat's capabilities.

There is no `off` sentinel, no off+setback divergence, and no per-handler HVAC-mode branching. The thermostat's own deadband holds the home inside `[floor, ceiling]` between 30-minute cycles; CA's role is to keep the band programmed, not to supervise the thermostat every cycle.

#### `select_comfort_band` — Band-Edge Rules

`select_comfort_band(classification, config, *, occupancy_mode, in_sleep_window, aggressive_savings) → ComfortBand`

`ComfortBand(floor, ceiling, active, reason)` where `active ∈ {"ceiling", "floor"}`.

**Occupied + awake = the full comfort band.** While the occupant is home/guest and awake, the band is `[comfort_heat, comfort_cool]` on **any** day type — the "lazy posture" the thermostat runs itself with: it pre-heats the cold morning up to `comfort_heat` and cools the warm afternoon down to `comfort_cool`. Both edges are held at comfort; suppression to a setback edge happens **only** when away or asleep. The **`active`** field (`"ceiling"` on warm/hot/mild days, `"floor"` on cool/cold days) does **not** change the band for a dual thermostat — it only tells `_apply_comfort_band` which single edge a single-mode device should defend.

| Context | floor | ceiling | active | Notes |
|---|---|---|---|---|
| Home/guest — any day type (awake) | `comfort_heat` | `comfort_cool` | `"floor"` if heat day else `"ceiling"` | Full comfort band; thermostat pre-heats the morning and cools the afternoon |
| Home/guest — `aggressive_savings=True` | `comfort_heat − CEILING_ESCALATION_SAVINGS_MARGIN_F` | `comfort_cool + CEILING_ESCALATION_SAVINGS_MARGIN_F` | as above | BOTH edges widened so the system runs less |
| Home/guest — `hot` day | `comfort_heat` | `comfort_cool` | `"ceiling"` | No pre-cool offset — the daytime `hot` day ceiling-lowering mechanism was removed in Issue #558; hot-day thermal-mass banking happens exclusively via the overnight pre-cool phase (§5a-i), not this band |
| Sleep window (any day type) | `sleep_heat` | `sleep_cool` | `"floor"` (cool/cold) or `"ceiling"` (warm/hot) | Configured `sleep_heat`/`sleep_cool` band |
| Away occupancy | `setback_heat` | `setback_cool` | `"ceiling"` | Setback band — suppression only applies when nobody is home |
| Vacation occupancy | `vacation_heat` if set, else `setback_heat − VACATION_SETBACK_EXTRA` (Issue #1347) | `vacation_cool` if set, else `setback_cool + VACATION_SETBACK_EXTRA` | `"ceiling"` | Deep-setback band |

**`aggressive_savings` edge widening:** widens **both** comfort edges by `CEILING_ESCALATION_SAVINGS_MARGIN_F` (2.0°F) — `floor − margin`, `ceiling + margin` — so the system tolerates a wider band before heating or cooling. Setback and sleep bands are unaffected.

**Single-mode devices:** a cool-only thermostat is always armed on the ceiling (it has no heat to give); a heat-only thermostat is always armed on the floor (§6f picks the device's one mode). CA programs one setpoint at a time (single-setpoint since Issue #301); it does not program a `heat_cool` dual band, even on dual-capable thermostats. The thermostat's own cycling holds the home inside the band between evaluations because the selector re-arms the nearer edge as indoor moves.

#### `_apply_comfort_band` — Command Shapes

`_apply_comfort_band(band)` reads `self._get_thermostat_capabilities()` and emits exactly one service call (or none if the device cannot serve the active edge):

| Thermostat capability | Command shape |
|---|---|
| Dual-capable (`heat_cool` advertised) | Treated like any other thermostat: single `heat` or `cool` per §6f (Issue #301; no `heat_cool` / `target_temp_low`/`target_temp_high` write) |
| Cool-capable, family = cooling | `_set_hvac_mode("cool")` (if mode changed) + `_set_temperature(band.ceiling)` |
| Heat-capable, family = heating | `_set_hvac_mode("heat")` (if mode changed) + `_set_temperature(band.floor)` |
| Device cannot serve the selected family (e.g. heat-only thermostat when cooling is selected; in practice §6f picks the device's one mode) | No-op — skip this cycle (defensive; not a fallback path) |

Mode changes are issued only when the thermostat is not already in the target mode — the existing idempotent `_set_hvac_mode` setter (line ~1258) enforces this. Dry-run mode is respected throughout.

**Emitted event:** `comfort_band_applied` — payload: `{floor, ceiling, active, mode, reason, outcome}`. `outcome` (Issue #1049) is derived from the write's `HvacCommandResult` via `hvac_outcome_label()`: `sent` (accepted or answer still unknown), `blocked` (whole-house fan owns the thermostat), `dry_run`, `failed`, `superseded` (a newer write replaced it), or `not_sent`; the event is emitted AFTER the write so it no longer claims "applied" for a write that was blocked or failed. See [Command shapes since #301](#command-shapes-since-301--explicit-mode-switch-issue-1049-part-of-1048). Every call to `_apply_comfort_band` that reaches a write attempt emits this event. Visible in the Daily Record's event list and the AI activity report.

**Bedtime / occupancy payloads updated:** `bedtime_setback`, `morning_wakeup`, `occupancy_setback` event payloads now also carry `floor/ceiling/active/mode` so the timeline shows the full band context, not just a single setpoint.

#### Command shapes since #301 — explicit mode switch (Issue #1049, Part of #1048)

**Occupant outcome:** a Sensi (or HA-core ecobee) thermostat left Off kept the house cold/hot all day while the Activity Log said the band was "applied". Those integrations ignore the `hvac_mode` kwarg of `climate.set_temperature` (and Sensi rejects/null-reports setpoints while Off), so the mode embedded in the single-setpoint write (#301) never took effect.

The write path is now (all in `automation.py`, `_set_temperature()` and the nudge/retry path):

| Step | Behavior | Anchor |
|---|---|---|
| 1. Decide | `desired_state.decide_explicit_mode_switch(commanded_mode, live_state, advertised_modes, recent_switch_to_mode)` is true only when the commanded mode is single `heat`/`cool`, the thermostat advertises it, the live state is a *real* different mode (off/auto/heat_cool/opposite; `None`/non-string/`unavailable`/`unknown` never trigger), and no successful switch to that mode went out within `MODE_SWITCH_DEDUPE_SECONDS` (120 s). It adds no pause/override/window guard of its own. | `desired_state.py` |
| 2. Switch | `_ensure_hvac_mode_for_write()` awaits `climate.set_hvac_mode` BEFORE the setpoint call; it stamps `_hvac_command_pending` / `_last_commanded_hvac_mode` first so the echo is never read as a manual change, and re-stamps the command times after the (possibly slow) await. Returns False (stop; no setpoint write) on FAILED, REJECTED, in observe-only mode (before any stamp, no note; Issue #1108) or when a newer write superseded it. | `automation.py` `_ensure_hvac_mode_for_write` |
| 3. Dedupe marker | A successful (or TIMEOUT-unconfirmed) switch records `_mode_switch_marker = (mode, now)`; cloud thermostats echo the new mode 30-120 s late, so the write that immediately follows must not send a duplicate `set_hvac_mode`. FAILED/REJECTED clear the marker. | `_mode_switch_marker_recent` |
| 4. Setpoint | The setpoint call (still carrying `hvac_mode` for obedient thermostats) follows. | `_set_temperature` |

**Fitted to the thermostat's limits (Issue #1367).** Every setpoint CA sends (any writer, the retry and the #411 nudge) is first fitted to the thermostat's advertised `min_temp`/`max_temp` by `AutomationEngine._fit_to_thermostat_limits()` inside `_set_temperature_impl()`: below `min_temp` it sends `min_temp`, above `max_temp` it sends `max_temp` (INFO log `Setpoint ... is outside the thermostat's limits`). Home Assistant's `climate.set_temperature` refuses an out-of-range value (`temp_out_of_range`, classified `REJECTED`), so before the fix an away heat of 42 F on a 45 F-minimum thermostat never landed and the empty house stayed at the comfort setpoint, the refused write repeated every cycle. The limits are in HA's system unit, the unit the setpoint is sent in, so the limit itself is sent (no unit round trip that could land a hair outside it); its internal-F value is what the read-back verify, the #1232 echo memory and the retry compare, so the fitted value is confirmed, never a rejection or an override. Unreadable, non-numeric or inconsistent (`min_temp > max_temp`) limits leave the value unchanged. The comfort target (sanity check, remote-offset target) is not changed. Config page warning for such values: #1347. Tests: `tests/test_setpoint_thermostat_limits_1367.py`, real-HA `tests_ha/test_setpoint_outside_thermostat_limits_1367.py` (heat/min and cool/max, away and vacation, both fan modes).

**Awaited, classified commands.** Every `climate.*` call in this path goes through `AutomationEngine._call_climate()`: `blocking=True` (so an integration rejection reaches CA instead of being swallowed), wrapped in `wait_for(shield(task), CLIMATE_CALL_TIMEOUT_S = 10)` so a slow cloud thermostat is not torn down mid-command. `ClimateCallOutcome`: `OK`; `TIMEOUT` (no answer in 10 s — state **unknown**, deliberately not a failure; the read-back below is the safety net); `REJECTED` (HA validation: `incident_payload.is_climate_validation_error()` — out-of-range setpoint, mode not offered — logged WARNING and skipped, never an `hvac_command_failed` episode); `FAILED` (anything else, ERROR logged on every failure); `DRY_RUN` (Issue #1108: observe-only backstop, nothing sent; every caller stops with no note, no verify and no retry).

**Unavailable thermostat (Issue #2173).** Home Assistant skips an `unavailable` entity in a service call without raising, so `_call_climate()` would report `OK` (the 5-minute revisit was lost the same way when the outage lasted longer, leaving the 30-minute cycle). `_refuse_while_unavailable()` therefore stops `_set_hvac_mode()`, `_set_temperature()` and the rejected-setpoint retry before any stamp, read-back or retry: nothing is sent and the result is `FAILED` (WARNING `Command not sent: thermostat unavailable` once per outage, then DEBUG). A setpoint write and the retry check again after the mode switch they await, since the thermostat can drop out in between. It opens and closes no `hvac_command_failed` episode: entity health announces the outage ([entity-health-brief](entity-health-brief.md)). When the thermostat is back, `_async_thermostat_changed()` calls `resend_after_outage()`, which asks for one ordinary update cycle if a command was withheld, so overrides, open windows and the fan are respected and a plan that moved on is not overwritten. `unknown` is still sent to, as Home Assistant delivers it. In a zone with a second thermostat the guard does nothing: commands keep going to the silent one during the takeover wait and its return re-routes the job (Issue #1983).

**`HvacCommandResult`** (returned by `_set_hvac_mode()`; recorded in the frozen `HvacWriteRecord`): `EXECUTED`, `DRY_RUN`, `WHF_BLOCKED`, `FAILED`, `UNCONFIRMED`, `SUPERSEDED`. `hvac_outcome_label()` maps these to the Activity Log `outcome` field (`EXECUTED`/`UNCONFIRMED` -> `sent`).

**Mode read-back.** After a single-setpoint write, `_check_mode_alignment()` runs twice through the pure `setpoint_verify_decision.decide_mode_alignment()`: at ~10 s (`announce=False` — only starts the mismatch clock; it runs first inside the 10 s setpoint check because Sensi's `temperature: null` while Off would otherwise make that check exit early) and at `MODE_ALIGNMENT_RECHECK_S = 130` s (`announce=True`, own cancel slot; a mode-only `_set_hvac_mode()` write arms the same re-check). A MISALIGNED re-check whose write is still unanswered (the thermostat still reports the mode it had before the write and the write is still outstanding in the #1246 mode echo memory) waits for the end of the 180 s echo window before announcing (Issue #1595, `_mode_echo_wait_s`; see [grace-periods-spec](grace-periods-spec.md#setpoint-echo-recognition-by-value-issue-1232)). Evaluation order: stale write seq, nothing requested, dry-run, manual override / confirm pending, WHF owns HVAC, door/window pause (non-`off` requests only), command in progress, unreadable live state, then ALIGNED vs MISALIGNED. Excluded/unreadable outcomes are stored as `HvacWriteRecord.apply_skip_reason` and never announce.

**Events (episode-gated via `next_fallback_episode`):**

| Event | Emitted when | Closes with |
|---|---|---|
| `hvac_mode_not_applied` (`kind="not_obeyed"`) | The >=130 s check is MISALIGNED (an unanswered write: at the end of the 180 s echo window, Issue #1595); once per episode (re-announced only if the requested mode changes) | `hvac_mode_applied_recovered` (`requested_mode`, `minutes_down`) when a later check is ALIGNED |
| `hvac_mode_not_applied` (`kind="rejected"`) | A mode command is REJECTED by HA validation (mode not offered); windowed to once per hour; opens no episode | — |
| `incident_detected` / `hvac_command_failed` | A `climate.*` call FAILED; announced once per failure episode (not every 30-min cycle) | `hvac_command_recovered` (`hvac_mode`, `minutes_down`) on the next OK climate call — mode, setpoint, or (Issue #1121) the retry setpoint nudge |

The Status card surfaces open episodes through `coordinator.data["hvac_control_issues"]` (`mode_not_obeyed`, `command_failing`; see [rest-api.md](rest-api.md)). Both entries share one self-contradiction guard in `coordinator.status.hvac_control_issues()`: hidden while the occupant owns the thermostat (`_manual_override_active` / `_override_confirm_pending`) or when the live thermostat mode already equals the mode the entry is about (requested mode / last failed mode). `command_failing` is additionally held until the failure episode is `HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN` = 5 min old (Issue #1121), so one brief cloud error the next command fixes never shows a red banner. The per-failure ERROR log and the once-per-episode `hvac_command_failed` incident are not held.

**Availability recovery is not an override (change 4).** `const.is_availability_recovery(old_state)` is true when the previous state was in `UNAVAILABLE_STATES` (`unavailable`, `unknown`). `coordinator._async_thermostat_changed()` computes it once and excludes it from the four override-detection sites (door/window-pause mode override, re-override during grace, plain mode override, setpoint-only override); the contact-sensor reconnect-blip check uses the same helper. A thermostat waking up reporting Off or a missing setpoint is a reconnect, not an occupant action. See [grace-periods-spec.md](grace-periods-spec.md).

**Tests:** `tests/test_hvac_mode_switch_decision.py` (pure `decide_explicit_mode_switch`), `tests/test_hvac_mode_switch_sensi.py` (end-to-end on the `sensi_like` harness quirk), `tests/test_hvac_mode_alignment.py` (read-back, episodes, exclusions), `tests/test_hvac_command_visibility.py` (`_call_climate` outcomes, `HvacCommandResult`, episode-gated failures, `outcome` field), `tests/test_availability_recovery_override.py`, `tests/test_hvac_control_issues.py`.

#### House-off-target stall alert (Issue #1050, Part of #1048)

**Occupant outcome:** a cold (or hot) house can go unnoticed for days when the equipment never starts -- a thermostat left Off, one that ignores the mode, a dead heat source. The existing comfort incident only records it; nothing told the owner. After 3 hours outside the active band by more than a margin with no equipment running in the needed direction, the owner gets one push (no email), a Status line and an Activity Log entry, then a reminder every 12 hours.

| Piece | Where |
|---|---|
| Pure decision | `comfort_stall_decision.decide_comfort_stall()` -> `StallDecision(direction, since, effective_since, reason, excluded_by, confirmed)`; reuses `confirmed_transition.resolve_candidate_since` / `is_confirmed` for the clock |
| Constants | `COMFORT_STALL_MARGIN_F = 1.0`, `COMFORT_STALL_SUSTAIN_SECONDS = 3 h`, `COMFORT_STALL_REMINDER_SECONDS = 12 h` (`const.py`; not user-configurable) |
| Shell | `coordinator.comfort_stall.check()`, called (exception-isolated) from the comfort block of `watch.detect_incidents()` with the same active band (sleep/away/vacation aware) |
| Equipment signal | `day_record.note_equipment_activity()` stamps the last `hvac_action` of `heating`/`cooling` per direction (`day_record.equipment_last_active`); fed by the thermostat state listener before any early return and by the shell itself, so a short cycle between two 30-min updates is never missed. Only `hvac_action` counts, never the thermostat mode. Equipment that ran in the needed direction after the house left the band restarts the 3 h count |
| Not persisted | A restart restarts the clock |

**A thermostat that refuses (Issue #2170).** Occupant view: the thermostat was off and refused every request to heat, and the owner heard of it only after 3 hours, without the reason. When a command-failure episode (`hvac_command_failed`, `AutomationEngine.refused_for_s()`) has been open for `HVAC_CMD_REFUSED_ALERT_S` (30 minutes) and the house is off target, the alert is raised at once and its text says that the thermostat refuses and must be turned on by hand (`notify.stall_refused_message`). Until the house has been off target for 3 h the event carries no `hours` and Status shows only the existing `command_failing` line. All the quiet rules below still apply.

Direction: indoor < `comfort_heat` - `heat_margin` is `heat`; indoor > `comfort_cool` + `cool_margin` is `cool`. **The margin is direction-aware (`stall_margins()`):** with the day's grain (heat on a cool/cold day, cool on a hot/warm day) it is the flat 1 F; **against** the grain it is the day-type comfort-family deadband (`comfort_deadband_{day_type}_f`, via `HeatOrCool.comfort_deadband_for_day_type`; native direction from `comfort_family_decision._native_family`, so a mild day, which has no native family, uses the deadband both ways) **plus** 1 F -- the alert only fires for a direction Climate Advisor itself would have acted on. (Issue #1073: `comfort_deadband_{day_type}_f` again means the tolerance after the opposite side ran; this stall margin still reads the same key through `comfort_deadband_for_day_type`. Verified in #1073: `coordinator.py` passes `_native_family(day_type)` and `comfort_deadband_for_day_type(day_type)` to `stall_margins()`, the same helpers and keys the settling guard reads; nothing else to change.) A warm house on a cold sunny day with the thermostat idle in Heat is therefore not reported; a thermostat stuck Off below the floor on a cold day (the #1048 case) still is. **Quiet (clock resets) while:** manual override or confirm pending, a door/window pause or an open sensor, startup coalescing, thermostat or indoor unavailable, the thermostat reports no `hvac_action` (cannot prove idleness), the thermostat does not offer a mode for the needed direction (an unknown mode list does not exclude), an in-tolerance nat-vent deviation, or (Issue #1258) a deviation only inside the thermostat's own swing while it is in the matching mode (a room beyond the swing with no equipment still alerts; Off keeps the 1 F margin). **Held (no push, no Status line) while a `mode_not_obeyed` episode (Issue #1049) is open**, but the clock keeps running, because that entry already explains the idle equipment.

**An exclusion never closes or re-opens an announced episode:** the 3 h pending clock restarts when the exclusion ends, but the announced state and the 12 h reminder cadence carry over (no recovery row, no second alert). Recovery is reported only when the house is back inside the band (or crossed to the opposite side) or equipment actually ran in the announced direction after the alert.

Outputs: `hvac_output_stall` `{direction, indoor_f, edge_f, hours, thermostat_mode, thermostat_action}` once per episode (WARNING log `Comfort stall detected: ...`), a push via `_notify_in_background(..., email=False)` ("Climate Advisor -- house off-target"), a `hvac_control_issues` entry `{"issue": "output_stall", "detail": ...}` (diagnostic text in the user's unit), and a reminder push ("house still off-target", INFO log, no new event) every 12 h. `hvac_output_stall_recovered` `{direction, reason: in_band | equipment_ran, minutes_down}` closes an *announced* episode; both transitions trigger one `async_request_refresh()` so Status updates immediately. Both event types are excluded from dedup (`_NO_DEDUP`), listed in `LEGITIMATELY_REPEATING_EVENT_TYPES` and `UNMAPPED_PRODUCTION_EVENTS` (the fake thermostat sets no `hvac_action`, so scenarios cannot meaningfully assert them). Tests: `tests/test_comfort_stall.py`. Stall events are not incidents -- see [incident-classes.md](incident-classes.md).

#### Nat-Vent and Economizer with the Band Armed

Natural ventilation and the economizer **no longer set `hvac_mode=off`** when they activate (Issue #249 Design §4). They manage only the fan; the comfort band remains armed throughout:

- **Nat-vent active (windows open, outdoor cooler than indoor):** fan on, `natural_vent.active = True`, band re-armed via `natural_vent.apply_nat_vent_hvac_state()` (see below). The thermostat self-arbitrates: if the breeze keeps the home below the ceiling, the compressor idles for free. If the breeze fails and indoor rises above `comfort_cool`, the thermostat cools without waiting for the next CA 30-minute cycle.
- **Economizer (both phases):** fan on (or HVAC fan mode), band unchanged. The band holds `comfort_cool`, so the economizer never sets the HVAC mode/setpoint (Issue #264) — cool-down assists with the fan while the band cools; maintain holds it via ventilation.
- **Escalation:** when the ODE ceiling guard (§6c) fires, nat-vent is cleared (`natural_vent.active = False`) and a `nat_vent_ceiling_escalation` event is emitted — the band was already armed at the cool ceiling, so "escalation" means allowing the compressor to run rather than re-programming the setpoint.

**Why no more HVAC off on nat-vent:** Turning HVAC off on nat-vent activation disarmed the floor. If outdoor conditions changed mid-night (cold snap), CA would not re-heat until the next 30-minute cycle noticed the floor breach — up to 30 minutes of the home sitting below the comfort floor. With the band always armed, the thermostat heats immediately.

#### `natural_vent.apply_nat_vent_hvac_state()` — Thermostat Off While the Blower Ventilates (Fix #338, replaced by Issue #1142 D7)

`natural_vent.apply_nat_vent_hvac_state()` is called at every nat-vent activation site — initial activation, re-activation from paused state, grace-expiry re-check — and on every 30-minute `apply_classification()` cycle while nat-vent is active. Fix #338 used it to arm the full comfort band ("AC assist"). **Issue #1142 D7 removed that**: rule 3 is no heat/cool with a window open after the debounce unless the occupant overrides.

| Fan archetype | `aggressive_savings` | Result | Rationale |
|---|---|---|---|
| `FAN_MODE_WHOLE_HOUSE` or `DISABLED` | any | No-op | HVAC already suppressed by the fan activation path |
| `FAN_MODE_HVAC` | any | Thermostat switched **Off** (blower on); no band, no setpoint | A window is open; heat/cool would run into it. Away: nothing is written below the away setback on any start path (window open, reactivation after a pause, grace-expiry reactivation) |
| `FAN_MODE_HVAC`, occupant changed the thermostat | any | Left alone | The occupant's change is protected (the one exception to rule 3) |

**Away/vacation (and every other band writer):** `_apply_comfort_band()` refuses to arm heat or cool while a blower session is live with a monitored window open (`natural_vent.blower_session_holds_hvac_off()`), so the 30-minute cycle's away/vacation setback redirect, bedtime, wake-up and TOU keep the thermostat Off; the setback lands when the window closes or the session ends with the windows closed. There is no exception for a setback above/below the comfort band. `apply_classification()` returns right after the call for the blower (like WHF); `classification_fsm` reports `NOT_EVALUATED_BLOWER_NAT_VENT`, so the ODE ceiling guard never escalates to cool through open windows. **Close-the-windows guidance:** once per ventilation session, when indoor exceeds `comfort_cool` while the blower ventilates, `_advise_close_windows_if_too_warm()` pushes (no email, notification type `door_window_pause`): "It's {indoor} inside, above your {ceiling} comfort limit, and the windows are open. Climate Advisor won't run the air conditioning with the windows open. Close the windows and it will cool the house." and emits `close_windows_advised`.

**Exits with a window still open (Issue #1142 D4/D8):** the outdoor-rise and ceiling exits, the comfort-floor exit (slow and fast loop) and the away-ceiling exit (slow and fast loop) all route through `natural_vent.exit_nat_vent()`'s sensor-open branch: session ended, window pause recorded, thermostat switched Off right then (`_hold_thermostat_off_for_open_window`), reactivation lockout armed. Closing the window re-arms comfort in ONE write through the selector (away: the setback), so modes do not flap. **Observe-only (Issue #1295, mirror of #1293):** with automation switched off the thermostat may be heating/cooling (nothing turned it Off). Since Issue #1304 no session starts or ends on paper (`fan_owner.activate()`/`fan_owner.deactivate()` return `DRY_RUN`, the session is kept while its fan runs), so this branch is reached only when the session ends without a fan command (fan already off, or an occupant fan override) -- defense in depth. The Off-hold's `_set_hvac_mode("off")` then comes back `DRY_RUN`; `_hold_thermostat_off_for_open_window()` returns None and `natural_vent.exit_nat_vent()` records NO window pause (INFO `[DRY RUN] Nat-vent exit (...): window still open -- pause not recorded`). The session has ended, so session and pause are still never both set (#1141 ordering unchanged: session first, pause only after, here none). Leaving observe-only runs `async_reconcile_after_automation_enabled()`, which pauses for real within seconds (rule 3). Before, a pause with nothing to restore was recorded while the AC ran, and the re-enable reconcile read "already paused". Test: `tests_ha/test_observe_only_nat_vent_exit_1295.py` (hvac_fan and whf).

**Prediction surfaces (Issue #1142 step 7):** the Next Automation card's "Natural ventilation at HH:MM" asks `natural_vent.nat_vent_start_decision(NAT_VENT_START_PREDICTION, at=<forecast time>)` -- the same nat-vent FSM answer the engine acts on (full gate, soft start, a fan exists, forecast-peak and thermal-floor guards, lockout, override) -- so it never promises a start the engine would veto (the humid-air guard, which has no forecast humidity, is applied as the live verdict: no prediction while it blocks, Issue #1691); it is offered only while a sensor reads open (not dark), since a dark sensor never starts a fan (Issue #1299). The chart's forecast walk (`chart_data.walk_forward_regime`) no longer draws the ODE ceiling guard escalating to cool inside a planned blower (`hvac_fan`) session, matching the runtime rule.

**Sleep window (Issue #341) — historical:** the sleep-window deference only existed to avoid a double band write; with no band written it is moot.

**Path B fix (re-activation from paused state):** Before Fix #338, when nat-vent re-activated from a paused state (all conditions met again after the 300 s lockout), `natural_vent.apply_nat_vent_hvac_state()` was not called on that path. The band was not re-armed until the next 30-minute `apply_classification()` cycle — a window of up to 30 minutes during which the thermostat ran with no CA-programmed ceiling. Fix #338 calls `natural_vent.apply_nat_vent_hvac_state()` in `natural_vent.check_natural_vent_conditions()` at the re-activate node (§12b in the flowchart).

**Sensor-close fix (warm/mild days):** When all sensors close while nat-vent is active on a warm or mild day, `handle_all_doors_windows_closed()` re-arms the full comfort band immediately. Previously the warm/mild path skipped the re-arm because the `if c.hvac_mode in ("heat", "cool")` check failed for the classifier's `"off"` label — the thermostat ran without an armed ceiling for up to 30 minutes until the next `apply_classification()` cycle.

#### Scheduled Handlers That Use the Band

All scheduled state handlers now route through `select_comfort_band` + `_apply_comfort_band`. The old per-handler divergent off/heat/cool/setback bodies are replaced:

| Handler | Band context |
|---|---|
| `apply_classification()` (30-min cycle) | Daytime band, or sleep band when `_in_sleep_window()` matches |
| `handle_bedtime()` | Sleep band (`sleep_heat` / `sleep_cool` / adaptive) |
| `handle_morning_wakeup()` | Comfort band (home/guest) |
| `handle_occupancy_away()` | Setback band |
| `handle_occupancy_vacation()` | Deep-setback band |
| `_apply_current_scheduled_state()` | Comfort band for current time context |

#### Interaction with §6b and §6c

With the band armed, both the comfort-floor guard (§6b) and the ODE ceiling guard (§6c) are naturally dormant under normal conditions — the thermostat holds both edges between CA cycles. Both guards remain in place as lightweight always-on safety nets that activate if the band lapses (HA restart, manual override recovery, thermostat reconnect). Neither guard is gated or disabled; they simply find no condition to act on when the band is programmed. **Issue #1066:** the ODE ceiling guard's decision is unchanged, but its `cool` WRITE is skipped while the comfort-edge selector is guarding the floor (indoor at or below `floor + m`, unless the settling guard holds cooling, Issue #1149); see [§6f](#interaction-with-the-ode-guards).

#### Constants

| Constant | Value | Purpose |
|---|---|---|
| `CEILING_ESCALATION_SAVINGS_MARGIN_F` | `2.0°F` | Ceiling tolerance above `comfort_cool` for `aggressive_savings` mode |
| `VACATION_SETBACK_EXTRA` | `3°F` | Extra depth beyond normal away setback for vacation bands |

**Test coverage:** `tests/test_thermostat_program.py` (`select_comfort_band` band-edge rules across all occupancy / sleep / aggressive cases; `_apply_comfort_band` dual/cool/heat/no-op command shapes, idempotent mode, dry-run); `tests/test_warm_day_setback.py::TestWarmDayBandArming` + `tests/test_warm_day_comfort_gap.py` (warm-day band arming); `tests/test_occupancy_setback_mode.py`, `tests/test_occupancy_automation.py`, `tests/test_bedtime_setback.py` (handler band integration); `tests/test_window_hvac_interaction.py`, `tests/test_door_window.py`, `tests/test_fan_control.py`, `tests/test_economizer.py` (nat-vent/economizer band-stays-armed); `tests/test_production_harness.py` + `tools/simulations/golden/cold_morning_warm_day_no_breach.json`, `…/startup_indoor_below_heat_floor_warm_day.json` and the `p3_*` pending scenarios (end-to-end band arming on the real engine).

### 6f. Comfort-Family Nearest-Edge Arming (Issue #1066 — supersedes #827/#843/#858/#867; settling guard Issue #1073)

> **Issue #1073 — read [comfort-edge-selection-spec.md](comfort-edge-selection-spec.md) first.** That Tier 3 spec is the single authority for the context matrix, the variable table, invariants R1-R9 and the new events. This section keeps the nearest-edge mechanics and records what #1073 added: (1) a **settling guard** that HOLDS an against-the-grain switch (breach zone up to the tolerance AND the margin zone inside the band) right after the opposite side ran or the user acted, while going deeper than the tolerance past the edge still switches at once; (2) the **tolerance vs margin split**: `comfort_deadband_{hot,warm,mild,cool,cold}_f` again means the tolerance after the opposite side ran (hot/cold 5 F, others 2 F, natural side 0, mild both sides), and the arming margin is a fixed 2 F clamped to one third of the band (not a setting); (3) **one clock**: every mode writer feeds one persisted mode-change clock; (4) **one "ran" source**: equipment activity, commanded mode changes and user overrides, persisted, read by both the guard and the ODE ceiling guard; (5) new events `comfort_switch_held` and `thermostat_mode_set`, and `comfort_family_switch` also for an unknown prior mode. Text below marked *(superseded by #1073)* describes the #1066 behavior that #1073 changes.

**What the occupant experiences:** a single-setpoint thermostat guards only one edge of the comfort band at a time, so it must be sitting on the edge the house is about to need. Before #1066, a mild or warm day always defaulted to cool at the ceiling, so a cold morning left the house below the floor with the thermostat still in cool until a breach, a deadband, a 90 s sustain wait and a 10-minute lock had all passed (about 11 minutes of wrong-mode time on 2026-10-11, the seventh recurrence of the same class: #821, #823, #827, #843, #858, #867, #1048 comment). Now the thermostat is armed on whichever edge is nearer to indoor, and a breach switches it immediately.

**History (kept so the retired names are recognizable):** #821/#823 added a confidence-gated fallback and a separately-armed dwell lock; #827 consolidated them into `comfort_family_fsm.py` + `comfort_family_decision.py` with a day-type default ("base") edge, an against-grain state, a day-type deadband, recovery-margin hysteresis and a 90 s sustain; #843 made the deadband conditional on a recency window; #858 added the reactive per-tick check; #867 fixed that check's `hvac_mode` gate. Design D replaces all of that with one stateless rule. **Deleted, not deprecated:** the against-grain flag, the #843 recency-gated deadband (restored in a new form by the #1073 settling guard, which holds an against-the-grain switch shortly after the opposite side ran), the recovery margin, the family sustain clocks, the ODE floor guard (`ode_floor_guard.py`) and its input to the family decision, and the unused crossing-time parameter on the family path.

#### The rule

`decide_comfort_family()` (pure leaf, `comfort_family_decision.py`) is evaluated against the resolved band `[floor, ceiling]` (already widened by `aggressive_savings` and sleep/away/vacation-aware) and one indoor reading. Since Issue #1541 the day's native family and the current outdoor reading are inputs, but only to the MARGIN rows (a breach never reads them); see the "Margin against the grain" row.

| Indoor vs band | Armed family | Notes |
|---|---|---|
| `indoor < floor` | heating | Breach: immediate; **ignores the 600 s dwell lock** |
| `indoor > ceiling` | cooling | Breach: immediate; ignores the dwell lock |
| `indoor <= floor + m` (and not below floor) | heating | Inclusive at `floor + m` |
| `indoor >= ceiling - m` (and not above ceiling) | cooling | Inclusive at `ceiling - m` |
| **Margin against the grain (Issue #1541):** a margin reading (rows 3 and 4 above) that would arm the against-grain side | keep the current mode (default when unknown) | Native-family day (`native_family`: hot/warm cooling, cool/cold heating): the other edge's margin never arms. Mild day: outdoor (current reading, internal F) below indoor does not margin-arm cooling, above indoor does not margin-arm heating; outdoor unknown keeps the plain rule. Breaches switch at once as before. The sleep band's ceiling minus `m` lands on the daytime floor, which is how a cold night used to flip heat to cool at bedtime |
| strictly between `floor + m` and `ceiling - m` | the thermostat's **actual current mode** | Hysteresis. The day-type default edge (`ComfortBand.active`) is used only when the current mode is unknown (off, `heat_cool`, unavailable). It is the floor on a heating day and the ceiling otherwise, Away and Vacation included (Issue #2081). Mild day in Away / Vacation: heating when the outdoor reading is below indoor and indoor is in the lower half of the band (`_default_family()`) |
| band too narrow (see below) | current mode (else the default); breaches still switch | Interior switching disabled |
| **Settling guard (Issue #1073):** an against-the-grain switch (target is not the day's native side; mild has none) away from a family that ran (equipment, a deliberate user / TOU / ODE-guard / pre-cool mode command, or (Issues #1416, #1417) a deliberate command for that side in the unchanged mode: a TOU bank write, the overnight pre-cool and its re-assert, the ceiling guard's cool write; not an occupant's setpoint-only change; `note_deliberate_command`) within `comfort_family_recency_window_min`, while the house is not more than the tolerance PAST the target edge. **This covers the margin zone (inside the band, signed distance <= 0) as well as the breach zone.** | HOLD the current mode; emit `comfort_switch_held` (`zone` = `breach` / `margin`, non-negative `depth_f`) | Releases when the window lapses (the margin switch then proceeds, 600 s lock still applies to non-breach switches) or the house goes deeper than the tolerance past the edge (then switches at once, R1). Natural side tolerance 0. **Unknown live family (Issue #1149):** when the thermostat is Off / heat_cool / auto / unavailable, the family that ran or was deliberately commanded most recently inside the window stands in as the family being left (newest wins when both ran; no hold when the newest is the target family; no hold when nothing ran) and the HOLD arms that family (e.g. cool at the ceiling). A hold never moves the dwell clock. Tests `tests/test_comfort_settling_guard.py::test_R1_...` / `test_R2_...`, `tests/test_comfort_settling_margin_zone.py`, `tests/test_comfort_settling_unknown_family.py` |
| heat-only thermostat | heating | Picks its one mode |
| cool-only thermostat | cooling | Picks its one mode |
| neither heat nor cool | not applicable | No change |

**Margin `m`** *(superseded by #1073: now a fixed 2.0 F, not derived from the `comfort_deadband_*` keys)*. The #1066 text was: `comfort_deadband_{day_type}_f` raised to at least `COMFORT_MIN_ARMING_MARGIN_F = 2.0` F (1 F thermostat resolution and reading flicker), then clamped to at most one third of the band width. Since #1073 the margin is `COMFORT_MIN_ARMING_MARGIN_F` clamped to one third of the band; the five `comfort_deadband_*` keys are the settling-guard tolerance. If the result is below `COMFORT_MIN_USABLE_MARGIN_F = 1.0` F the band is too narrow (for example a tight pre-cool band) and only breaches switch. (Under #1066 hot/cold's 5 F default became a 2 F margin on a 68–74 F band and the old extra tolerance was lost; #1073 restores that tolerance as the settling guard.) `effective_margin()` is the only place this is computed.

| Config key | Default | Role since #1066 |
|---|---|---|
| `comfort_deadband_hot_f` / `_cold_f` | 5.0 F | **#1073:** tolerance after the opposite side ran (was the arming-margin base under #1066) |
| `comfort_deadband_warm_f` / `_mild_f` / `_cool_f` | 2.0 F | **#1073:** tolerance after the opposite side ran |
| `comfort_mode_switch_min_interval_s` | 600 s | Anti-chatter dwell between non-breach switches. **#1073:** one clock fed by every mode writer (selector, TOU, restore, ODE guard, user), persisted |
| `comfort_family_recency_window_min` | 120 min | #1066: not used by the family decision. **#1073:** used again, by the settling guard AND the ODE ceiling guard (§6c), from one persisted "ran" source |

#### Before / after

| Situation | Before (#827–#867) | After (#1066) |
|---|---|---|
| Mild/warm day, indoor falls below the floor | Stays in cool; heat only after breach + deadband (if cooling ran in the last 120 min) + 90 s sustain + dwell; woke only on a temperature change | Heat armed on the first reading below the floor |
| Indoor drifts to floor + m on a warm day | Cool (day-type default) | Heat, before the floor is reached |
| Indoor between the margins | Day-type default edge | Whatever mode the thermostat is actually in |
| After a restart, door close, nat-vent exit, WHF stop | Restore a mode or re-arm the day-type default without asking where indoor is | Next evaluation arms the nearer edge; restart reads the thermostat's real mode |
| Away/vacation, empty house below the setback floor | Cool at the setback ceiling | Heat (behavior change) |
| Reactive check | Only while indoor was outside the band, then a full sustain | Every temperature change; calls `apply_classification()` only when the selector disagrees with the armed family and the dwell lock would not block it |

**Mixed day, floor 68 F, ceiling 74 F, m = 2 F** (heat at or below 70 F, cool at or above 72 F, 71 F keeps whatever is running):

| Time | Conditions | Before | After |
|---|---|---|---|
| 06:30 | 66 F, cold outside | cool/74 until the next temperature tick plus 90 s | heat/68 on the first reading |
| 10:30 | sun; house rises through 70, 71, 72 | stays heat until a 30-minute cycle confirms the revert | flips to cool/74 at 72 F |
| 14:00 | 73–75 F | cool/74 | cool/74 (a reading above 74 F arms cool at once, regardless of the lock) |
| 18:00 | falls through 72, 71, 70 | cool; heat waits on breach + deadband + sustain + lock | flips to heat/68 at 70 F, ahead of the floor |
| after a restart or door close | any | re-arms cool | keeps the correct side; no flip, no cut-off furnace |

#### What keeps priority (unchanged)

The selector runs inside `resolve_comfort_family_via_fsm()`, which `_apply_comfort_band()` and `_set_temperature_for_mode()` call, so everything that runs before it still wins:

| Higher-priority owner | Behavior |
|---|---|
| Nat-vent / whole-house-fan session owns HVAC | Leaf returns not-applicable; the selector defers |
| Door/window pause (Issue #629 choke point in `_apply_comfort_band()`) | Pause runs first |
| Manual override / override grace | `comfort_family_temperature_check()` returns early while an override or override confirmation is pending |
| Occupancy redirect (away/vacation setback, `decide_scheduled_band_gate()`) | Re-checked on every `apply_classification()` call; the selector then works on the setback band |
| TOU pre-conditioning | While a TOU precondition window is active (Home/Guest or Away/Vacation) the selector returns not-applicable, the reactive check is skipped and the plain band write is pinned to the bank direction. The coordinator pushes the window each cycle (`AutomationEngine.set_tou_precondition_window()`); the push is sticky once PRECONDITIONING has been seen for a schedule, so the scheduler's per-cycle lead-time recomputation cannot open a gap in which the selector flips to the other side mid-bank, and it lapses on its own at the cost-window start. After the bank the selector arms the nearer edge (a house banked at the floor is inside the heat margin, so heat is armed idle at the floor); a bank overshoot below the floor is an ordinary floor breach. There is deliberately no breach carve-out while banking: the bank target is itself a comfort edge, and the selector resumes when the window ends (comfort wins from then on, per Issue #786). |

**Restore paths** (door/window close, nat-vent exit, WHF stop, occupancy home, economizer deactivation, startup coalesce, grace expiry) funnel through the same call sites and no longer re-arm a day-type default. The door/window auto-resume deliberately still restores the pre-pause mode first: that restored mode is the "current mode" memory the selector needs in the hysteresis gap, and if indoor crossed a margin during the pause the selector's follow-up write corrects it in the same call. The nat-vent comfort-floor exit, the user resume service and economizer deactivation no longer write a blind mode before the selector for heat/cool classifications: the explicit mode switch comes from the setpoint write (`_set_temperature_for_mode()` -> `_set_temperature(mode=...)`), which needs a readable live thermostat state and advertised `hvac_modes`. The WHF-stop restore of `fan_owner.pre_fan_hvac_mode` and non-heat/cool modes (for example `heat_cool`) are still restored as before; the next reactive evaluation (every temperature change) corrects a wrong-side mode. `_set_temperature_for_mode()` used the flat `comfort_heat`/`comfort_cool` band before Issue #1073, a limitation that predated #1066 (Issue #1070). **Since Issue #1073 (S6) every restore resolves through the selector and the resolved sleep/away/aggressive band (`_resolved_comfort_band()`), and manual-override adoption compares against the selector's family and that band's edge (`_override_decision_mode_and_target()`), not `classification.hvac_mode`** (see the spec's context matrix).

#### Reactive evaluation, dwell lock, decision memory

- `HeatOrCool.comfort_family_temperature_check()` is called from `coordinator._async_thermostat_changed()` on **every** thermostat temperature change (the same event stream the nat-vent and fan checks use). It returns early when no classification or band is cached, when a manual override is active or pending, or when nat-vent/WHF owns HVAC. Otherwise `_comfort_family_would_switch()` previews the selector; only when it disagrees with the armed family (and the dwell lock would not block it) does the check re-enter `apply_classification()` in full, which inherits the pause and occupancy guards. Retry limit: after a selector write attempt the reactive check does not re-enter `apply_classification()` for the same wanted family within `COMFORT_REACTIVE_RETRY_S` (120 s); a different wanted family, including an opposite-side breach, is not limited. This bounds service calls and events when a thermostat ignores a command, and in observe-only (dry-run) mode the last resolved family stands in for the live mode. `comfort_family_switch` is emitted only when the resolved family actually changes.
- `comfort_family_fsm.transition()` is the anti-chatter wrapper. A **non-breach** switch within `comfort_mode_switch_min_interval_s` of the last genuine transition is held (`locked_out`; the shell emits `comfort_family_switch_locked_out`, payload `candidate_family`, `reason`, unchanged). A **breach** switch always proceeds and restarts the clock. *(Superseded by #1073: the clock is fed by every mode writer through the `_set_hvac_mode`/`_ensure_hvac_mode_for_write` choke points, not only selector transitions, and is persisted. A shallow breach inside the tolerance and window is HELD before the dwell lock is consulted; a deep breach still bypasses the lock.)*
- **Decision memory is the thermostat's real mode.** The only FSM bookkeeping is the dwell timestamp. #1066 did not persist it; since #1073 the dwell clock reads the newest entry of the persisted mode-change ring buffer (R3/R4), so it survives a restart (a restart right after a bank/pre-cool/override is exactly when the flip-flop recurred). Only deliberate mode changes (`user`, `tou`, `ode_guard`) count as "the opposite side ran" for the settling guard; selector/restore writes do not. `self._comfort_mode_family` stays as a compatibility attribute written via `arm_comfort_family()` for the harness and the nat-vent/WHF callers.

#### Interaction with the ODE guards

- **ODE floor guard: removed.** `ode_floor_guard.py` and its use in the family decision no longer exist. `nat_vent_plan` still computes `comfort_floor_crossing_time`, but only for display and nat-vent planning.
- **ODE ceiling guard (§6c): decision unchanged, cool write conditional.** Its dormancy, standing-by and heating-recency-defer logic is as before. Just before it would write `cool`, it asks the same selector preview (nat-vent, WHF and TOU ownership masked out, because this guard is the nat-vent escalator) whether the target family is heating: below the floor, inside the heat margin, or in the gap with heat armed. If so the **cool write is skipped** and `ODE ceiling guard write skipped: comfort edge selector is guarding the floor` is logged at INFO; otherwise the selector would flip straight back and the occupant would get AC while cold. **Issue #1149:** when the thermostat is Off / heat_cool / auto / unavailable and the AC ran (or cool was deliberately commanded) inside `comfort_family_recency_window_min`, the preview HOLDS cooling for a dip within the tolerance (settling guard), so the cool write is NOT skipped: it arms cool at the ceiling, which is what the selector itself does, and the AC idles below the ceiling (test `tests/test_comfort_settling_unknown_family.py::TestOdeCeilingGuardGateWithUnknownFamily`). There is no predictive heat writer any more (the ODE floor guard is removed): the nearer-edge rule pre-arms heat at `floor + m`, so there is no mirror gate. **Issue #1093 symmetry:** the Prefer savings ceiling fix has no heat-side counterpart for the same reason — there is no predictive heat writer to widen; the savings floor (`comfort_heat - 2`) is already armed by the band itself. The selector preview this write reads (`_last_comfort_band`) carries the savings-widened band edges, so the guard's 77 write and the band's 77 ceiling now agree. The two locked goldens covering the guard (indoor 73.5 F and 76 F on a 70/74 band) are in the cool zone and are unaffected.

#### Events and observability

`comfort_family_switch` is emitted only on a genuine change from a known family and rendered by `ai_skills_context._render_comfort_family_switch()`:

| Key | Meaning |
|---|---|
| `resolved_family` | `"heating"` or `"cooling"` |
| `reason` | Short selector reason (for example `floor breach — arming heat immediately`, `within heat arming margin`) |
| `margin_applied_f` | Effective margin `m`, or `null` when the band was too narrow |
| `indoor_f`, `floor_f`, `ceiling_f` | Values the decision used (F) |
| `breach` | `true` when indoor was already outside the band |

**Issue #1073 additions:** `comfort_family_switch` is now also emitted when the prior thermostat mode was unknown (`from_family` = `unknown`). New `comfort_switch_held` `{candidate_family, zone, depth_f, tolerance_f, opposite_ran_min_ago, window_min, indoor_f, floor_f, ceiling_f}` (once per genuine hold, deduped 600 s, a re-entry within 10 minutes reopens the previous episode; INFO log). New `thermostat_mode_set` `{zone, from_mode, to_mode, reason, source, indoor_f, floor_f, ceiling_f, outcome}` for every actual thermostat mode write (re-affirms excluded); `reason` is a FIXED label keyed by `source` (never free text, which can contain an entity or schedule id) and `source` is exactly the ring reason code. "Real change" is judged against the LIVE thermostat mode (a CA write that reverses an occupant's mode change is recorded; a re-affirm of the live mode is not). See the spec's section 7 and [activity-report-table.md](activity-report-table.md).

Retired keys: `deadband_applied_f`, `minutes_since_cooling_ended`, `minutes_since_heating_ended`. Events persisted by v0.7.96 and earlier still render (the renderer shows a legacy `deadband_applied_f` when present).

Logging: INFO `Comfort edge switched: zone=… from=… to=… indoor=… floor=… ceiling=… margin=… breach=… reason=…` on each switch; WARNING `Comfort edge switch locked out: …`; an unconditional DEBUG `Comfort edge tick: …` trace per evaluation (outcome, target, current family, indoor, floor, ceiling, margin, breach, nat-vent/WHF flags).

**Mode-change ring buffer and control-quality report.** The single writer of the commanded mode, `AutomationEngine._record_commanded_mode()`, appends one entry each time the commanded HVAC mode changes value: `ts`, `from_mode`, `to_mode`, `indoor_f`, `floor_f`, `ceiling_f`, `margin_f`, `reason` (`selector` / `pause` / `restore` / `other`), and logs `Commanded HVAC mode changed: …` at INFO. The buffer is capped at `COMFORT_MODE_CHANGE_LOG_CAP = 200`, exposed read-only as `AutomationEngine.comfort_mode_changes`, and persisted in the existing state file (type-validated on restore). `control_quality.py` turns it plus the chart log into the `control_quality` block of the diagnostic snapshot (Download Logs / Download Full Logs / HA Download diagnostics / investigator footer): misarmed minutes, mode changes per day, edge-to-armed latency, run statistics, would-have-deferred minutes and prediction error. How to read each metric: [Debugging Guide — Control quality report](09-DEBUGGING-GUIDE.md#control-quality-report-issue-1066). **Band quoted in `floor_f` / `ceiling_f` (Issue #1120, display only):** the band the thermostat is holding when the row is written. A write `_apply_comfort_band()` just armed (pre-cool's lowered ceiling) quotes that band; otherwise, while the pre-cool band is held (`_pre_cool_band_in_force`, set by `handle_pre_cool()` after its write is sent), every row (user change, door pause, blind restore mode, ODE guard) quotes it; otherwise the clock-resolved band (`_resolved_comfort_band()`), so a skipped wake-up or bedtime never leaves a stale band. The pre-cool band is superseded by any later setpoint write (`_set_temperature()`: wake-up, selector, occupancy setback, restore, TOU) and ends at the first wake time after it was armed; it is in memory only, so a restart quotes the clock band. An occupant's own change does not end it (the row after it still quotes what CA armed). The nat-vent AC assist band is the awake comfort band and equals the clock band, so it needs no state. Readers of `floor_f` / `ceiling_f` (diagnostics and display only, none drives control): `control_quality.py` (scores misarmed minutes and edge-to-armed latency against the quoted edges, so a row quoting the pre-cool ceiling is scored against it), `ai_skills_context.py` (renders the range), `diagnostic_snapshot.py` (passes the buffer to `control_quality`).

#### Preserved contracts

`ComfortBand.active` is still computed by `select_comfort_band()`'s day-type logic (§6e) and is now only the tie-break when the thermostat's mode is unknown. `floor`/`ceiling` are unchanged, so the chart's Target Band is unchanged; only which edge is armed moves. Commands are single-setpoint only (Issue #301): the selector chooses `heat` or `cool`, never `heat_cool`.

**Test coverage (Issue #1073):** `tests/test_comfort_settling_guard.py::test_R1_deep_breach_switches_immediately`, `::test_R2_shallow_breach_after_opposite_ran_holds`, `::test_R3_ran_source_includes_equipment_commands_and_user_and_survives_restart`, `::test_R4_single_clock_fed_by_every_writer_and_persisted`, `::test_R5_override_expiry_does_not_undo_user_action`, `::test_R6_same_rules_in_every_context`, `::test_R7_model_confidence_does_not_change_control`, `::test_R8_every_decision_logged_and_event_once`, `::test_R9_variable_table_matches_const` (names are the contract; created by the Craftsman agents).

**Test coverage (#1066):** `tests/test_comfort_family_decision.py` (pure leaf: breach, margin clamp, narrow band, heat-only/cool-only, unknown mode, nat-vent/WHF); `tests/test_comfort_family_fsm.py` (dwell lock, breach bypass, unknown state); `tests/test_comfort_family_shell_events.py` (event contract); `tests/test_control_quality.py` (report derived from the ring buffer); `tests/test_production_harness.py` plus the scenarios under `tools/simulations/` (real engine). Per-test names for the #1066 tests are not enumerated here; see those files.

---

## 7. Window Recommendations

Window advice is set by the classifier at classification time, based on `day_type` and forecast lows.
As of Issue #876, the morning **open** time is computed but no longer shown to the user in any of
the three surfaces below (briefing text, TLDR table, "Next User Action" status card) — it carries
no actionable information once display starts. The **close** time and (new, Issue #876) an
**evening reopen** time are computed dynamically for all three day types via the same shared
crossing-search mechanism, `nat_vent_plan.compute_nat_vent_plan()`, falling back to a static hour
when ODE forecast curves aren't calibrated yet.

| Day Type | Windows Recommended? | Displayed Close Time | Displayed Evening-Open Time | Condition |
|---|---|---|---|---|
| `hot` | Not a traditional recommendation — window *opportunities* only | `nat_vent_cutoff` when ODE available, else `ECONOMIZER_MORNING_END_HOUR` (9:00 AM fallback) | `evening_open_time` when ODE available (only for an `outdoor_rise` cutoff — see below) **and it resolves strictly after the close time** (Issue #878 — see "Window timing invariants" below), else `ECONOMIZER_EVENING_START_HOUR` (5:00 PM fallback), unless that fallback would itself be at/before the close time, in which case no open time is shown at all | Morning opportunity: `today_low <= 80` **or** a real ODE-computed close crossing exists; evening opportunity: `tomorrow_low <= 80` **or** a real ODE-computed reopen crossing exists (Issue #878: real forecast data always overrides this coarse heuristic — see below) |
| `warm` | Only when outside air helps (shared rule below) | `nat_vent_cutoff` when ODE available, else `WARM_WINDOW_CLOSE_HOUR` (10:00 AM fallback) | `evening_open_time` when ODE available and cutoff reason is `outdoor_rise`; **no fallback shown** if unavailable (sentence is simply omitted, same as before #876) | `outdoor_air_helps()`: `today_high >= comfort_heat` and `today_low <= comfort_cool - ECONOMIZER_TEMP_DELTA` (= `today_low <= 71°F` at the default 74°F ceiling), configured comfort values |
| `mild` | Only when outside air helps (shared rule below) | `nat_vent_cutoff` when ODE available, else `MILD_WINDOW_CLOSE_HOUR` (5:00 PM fallback) | Same as WARM — new sentence added by #876, MILD never had one before | Same `outdoor_air_helps()` rule: the day's high (`max(forecast, observed so far)`) reaches `comfort_heat`. Times stay set either way; only the recommendation is conditional |
| `cool` | No | — | — | — |
| `cold` | No | — | — | — |

**Shared outside-air rule (Issue #1211, `temperature.outdoor_air_helps()` / `outdoor_direction_ok()`):** one rule answers "would outside air help today?" for warm AND mild days, with the occupant's configured comfort band (the old warm rule used the DEFAULT ceiling, and mild days were always recommended).

- **Stage A, forecast range (classifier):** `today_high >= comfort_heat` and `today_low <= comfort_cool - ECONOMIZER_TEMP_DELTA` (= `comfort_cool - 3`; **71°F at the default 74°F ceiling** — the earlier "75 - 3 = 72°F" here was stale). `today_high` is already `max(forecast high, outdoor seen so far)`, so the recommendation recovers on its own as the day warms (the forecast ran 5-10°F low on every recorded flip day). `WINDOWS_RECOMMENDED_HYSTERESIS_F = 1.5°F` of slack keeps an already-recommended day recommended so a forecast on a threshold does not flip every 30-minute cycle. A missing or estimated forecast low (`low_is_estimated`, the old `outdoor - 15` stand-in) returns `None` → **not recommended**; the stored value is unchanged so the ODE and outdoor curve keep working, and the daily record stores no forecast low for it.
- **Stage B, direction (live gate and Next User Action card):** with an indoor reading, indoor above the ceiling needs outdoor cooler, indoor below the floor needs outdoor warmer, indoor in the band does not veto — **except at a band edge the thermostat holds (Issue #1276):** within one heat swing above the floor (`swing.swing_tolerance(swing_heat_f)`, default 1.5°F) while the thermostat's mode holds heat (`swing.thermostat_holds_direction`: heat/heat_cool/auto), cooler air is vetoed like below the floor — it would only start the heat; mirror at the ceiling with the cool side held and warmer air. During a door/window pause the mode the pause interrupted (`_pre_pause_mode`) stands in for CA's own Off. Thermostat Off (not a pause) holds nothing, so the plain band applies. One coordinator helper, `_outdoor_direction_ok()` (margins passed to `temperature.outdoor_direction_ok(..., heat_margin=, cool_margin=)`), is used by **every** branch of the card. The live gate keeps the plain band rule (no held-edge margin): clearing `windows_recommended` also ends the planned-window period and removes the morning "Open windows at" plan, a control change left to the owner. Before, the windows-day evening branch used the raw `free_cooling_direction_ok` (outdoor < indoor; since d646727, #428) and told a house at its 68°F floor with the heat on to "Open windows — outdoor's cooler now (61°F vs 68°F)"; it now says "Keep windows closed to hold heat …" (closed) or "Close windows to hold heat …" (open). Pinned by `tests/test_next_action_evening_direction_1276.py` (all three fan modes). Open owner question: whether stage A's hysteresis should keep a day recommended when the observed high never reached the floor (here the live rule handles the symptom either way). `window_advice.apply_outdoor_gate()` clears `windows_recommended` when outdoor > `comfort_cool` or stage B fails (no indoor reading: the old floor−15°F extreme-cold cutoff). Stage A is never applied to a live reading (outdoor only reaches the floor around midday).
- `DayClassification.forecast_windows_recommended` keeps the classifier's own answer (hysteresis seed, briefing drift trigger #4); `windows_recommended` is what the live gate may clear. The restore path puts the persisted values back (`__post_init__` would recompute and resurrect a gate-cleared flag).
- The record flag (`DailyRecord.windows_recommended`) means "recommended at any point today" (credit and denominator agree: both use the live-gated flag, so the record is created/upgraded after the outdoor update that runs the gate).
- Briefing: header `Comfort band 68–74°F` plus ` (windows day)` only when recommended and someone is home; no window tip, fan-ventilation sentence, "close up by" or "reopen" line otherwise, and none at all for away/vacation on **any** day type (hot, warm, mild, cool, cold — Issue #1231; #1211 had covered only warm/mild; the lead line is "A <day> day, and the house is empty, so the away settings below are what apply."); a mild forecast high within `WINDOWS_NEAR_MISS_F` (5°F) below the floor says outside air may help later. Pinned by `tests/test_briefing_window_corpus_1211.py`.

Constants: `WARM_WINDOW_OPEN_HOUR = 6`, `WARM_WINDOW_CLOSE_HOUR = 10`. The static `WARM_WINDOW_CLOSE_HOUR` is only a fallback — `generate_briefing()`'s single per-day-type call into `nat_vent_plan.compute_nat_vent_plan()` overrides it with the ODE-derived `nat_vent_cutoff` whenever a forecast curve is available, the same cascade §6d documents for MILD days.

**MILD-day window times (v0.3.46+):** Open time is always `MILD_WINDOW_OPEN_HOUR = 10` (computed, no longer displayed as of #876). Close time uses `nat_vent_cutoff` when the ODE is calibrated, otherwise falls back to `MILD_WINDOW_CLOSE_HOUR = 17` (5:00 PM). See [§6d. MILD Day Dynamic Window Close Time](#6d-mild-day-dynamic-window-close-time-fix-c-issue-147).

**HOT-day window times (Issue #876):** Before this fix, HOT's morning-opportunity close (9:00 AM)
and evening-opportunity open (5:00 PM) were the only remaining fully-hardcoded times in this table
— `ECONOMIZER_MORNING_END_HOUR`/`ECONOMIZER_EVENING_START_HOUR` displayed unconditionally, with zero
connection to the actual forecast, unlike WARM/MILD's close time which had been ODE-dynamic since
#518/#534. HOT's own classifier fields (`window_opportunity_morning_start/end`,
`window_opportunity_evening_start/end`) are structurally distinct from WARM/MILD's
`window_open_time`/`window_close_time` — see `classifier.py`'s `_compute_recommendations()` — and
stay that way; they were not unified, since HOT never sets `windows_recommended=True` and unifying
would have newly routed HOT through `automation.py`'s door/window pause-exemption gate, an
unrelated live-control behavior change outside this fix's scope. **HOT's live economizer control
(`window_cooling.py`'s `window_cooling.build_fsm_inputs()`, the function that actually turns HVAC off for
natural ventilation) still runs on the original static `ECONOMIZER_*_HOUR` schedule, deliberately
untouched by #876** — only the *displayed* text in the briefing/TLDR/status-card surfaces above
became dynamic. This is a known, intentional divergence between what's shown and when live control
actually acts, not a defect this fix was scoped to close.

**Evening-open time asymmetry (Issue #876, extends Issue #788's reasoning):** the evening-open
crossing search (`_nat_vent_reopen_reached()` in `nat_vent_plan.py`, the symmetric opposite of the
morning-close predicate) is **only meaningful when the morning close was `outdoor_rise`-driven**.
When the close was `comfort_floor`-driven (indoor fell too low, independent of outdoor temperature),
outdoor cooling further is the same bad direction that caused the close in the first place — not a
signal that reopening helps. `compute_nat_vent_plan()` therefore only populates `evening_open_time`
for an `outdoor_rise` cutoff, exactly mirroring the restriction Issue #788 already established for
this field under its previous name (`recovery_time`/`nat_vent_recovers`, retired by #876). Generalizing
this to `comfort_floor` cutoffs was evaluated and rejected during #876's implementation — it
reproduces the exact "Close at 8am, reopen at 9am" contradiction #788 was filed to fix (verified
against that issue's reported scenario numbers).

**Reason wording for the close time (Issue #847; extended to HOT by #876; card consumer removed by
#849 for windows-recommended-only cards):** all three day types' close-time sentences derive from
the shared `describe_nat_vent_cutoff_reason()` helper (see §6d's Issue #847 update above), not
independent per-consumer branches — this is what keeps the briefing body and the TL;DR header from
drifting into contradictory framing of the same `nat_vent_cutoff_reason` value. **The "Next
Automation" status card was originally a third consumer of this helper for WARM/MILD; Issue #849
removed its cutoff-reason candidate entirely for the `windows_recommended` branch** (it instructed
the occupant to close/reopen windows, an action CA cannot execute — a distinct ontology violation,
not a phrasing bug this helper would have fixed). HOT's separate branch on that same card (never
part of #849's `windows_recommended` cleanup, since HOT never sets that flag) does **not** phrase a
cutoff reason at all — it only shows the threshold/time, so this helper's phrasing symmetry
guarantee applies only within `briefing.py`'s own three call sites (one per day type). See the DOC
RULE in §6d before adding user-facing text for any new `nat_vent_plan` field. A previously
independent third computation of `threshold = comfort_cool + ECONOMIZER_TEMP_DELTA` on that same
HOT status-card branch, and a fourth hand-rolled "dynamic value or static fallback" check pattern
across `briefing.py`/`coordinator.py`, were consolidated by #876 onto one shared
`resolve_with_fallback()` helper in `nat_vent_plan.py` — see that module's docstring for the
single-source-of-truth rationale this pattern follows (Issues #518/#528/#817).

### 7a. Window timing invariants — read before touching this feature (Issue #878)

**The physical model, in plain terms:** windows stay open while outdoor air is
favorable. Close them once outdoor temp rises above the comfort ceiling. Reopen them
once outdoor temp falls back below that ceiling later. Two forecast facts, one shared
calculation mechanism (`nat_vent_plan.compute_nat_vent_plan()`) — no day-type
reinvents this.

**The one hard invariant, and where it's enforced:** a rendered *open* time is never
shown unless it is strictly after the rendered *close* time it's paired with. This is
enforced in exactly one place — `resolve_window_pair()` in `nat_vent_plan.py` — which
every caller that needs a close/open pair (not just a single fallback value) must call
instead of resolving each side independently with two separate
`resolve_with_fallback()` calls. If the resolved open would land at or before the
resolved close, `resolve_window_pair()` drops the open value and logs a WARNING rather
than ever displaying the pair. As of #878 this covers both `briefing.py` (TLDR row and
`_hot_day_plan()`) and `status_live.py`'s `status.next_action()` HOT branch — the
latter had the identical unguarded-pairing shape but hadn't yet produced a live
incident when it was found and fixed alongside the reported one.

**Prior incidents in this feature** (why this section exists — recognize the shape,
don't re-diagnose from zero):

| Issue | Symptom | Root cause |
|---|---|---|
| #428 | Next Action suggested opening windows/fan even when outdoor was hotter than indoor | No outdoor-vs-indoor direction guard before window/fan advice |
| #518 | Warm-day briefing self-contradictory across header/body/footer close times | Close time computed independently in multiple sentences |
| #528 | "Reopen windows" shown before the actual heat peak | Forecast curves paired by list index, not timestamp |
| #535 | `nat_vent_cutoff` only modeled outdoor-rise, ignoring the comfort-floor half of the real gate | Predictive scan didn't model the full live activation gate |
| #788 (both) | Reopen sentence fired minutes after a comfort-floor close, self-contradicting it | Reopen time computed the same way regardless of *why* the close fired |
| #814-818 | Various — including a zero-width "Open 6:00 AM – 6:00 AM" | Cutoff scan unbounded below `window_open_time` |
| #817 | Same close/cutoff computed three independent ways across three surfaces | No single source of truth for the computation |
| #847 | Briefing and Next Automation card disagreed on close time and reason wording | Two independent phrasing branches for one shared value |
| #849 | Next Automation card told the occupant to close/open windows — CA has no window actuator | Category error: an occupant instruction on the automation-action card, not a wording bug |
| #869 | Briefing flip-flopped between contradictory guidance on noisy recomputes | No hysteresis on a value recomputed every cycle (fixed for the cutoff *reason* flip only — it does not freeze the cutoff time, see §16) |
| #876 | Hot's close time was a hardcoded 9:00 AM, disconnected from the forecast | Hot never got the ODE-crossing treatment Warm/Mild had since #518 |
| #878 | "Close by 6:00 PM / Open 5:00 PM+" — reopen time before close time; "this morning" applied to a 6:00 PM crossing | No primitive resolved a close/open pair *together* — each side resolved independently, so a late dynamic close could pair with an earlier static-fallback open with nothing checking the two against each other |
| #1218 / #1231 | Status card said "windows open (as planned)" and the background open-window pause (600 s debounce) was skipped for hours after the briefed 17:00 close; production logged "Planned window period ended" at 20:02, ~3 h late. The briefing separately printed "Close by 11:00 AM" today for a cutoff dated tomorrow, and away/vacation briefings promised at-home behavior on hot/cool/cold days | `_is_within_planned_window_period()` compared `self._nat_vent_cutoff.time()` (a bare time of day) and ignored `nat_vent_cutoff_already_reached`: once the crossing was behind us the forward-only scan's cutoff is only "the next grid point after now", which kept sliding later and kept the period open; a cutoff dated tomorrow was read as today's clock time. Fixed by one dated helper, `nat_vent_plan.effective_window_close()`, shared by the engine and the briefing, plus `apply_classification(nat_vent_cutoff_already_reached=...)` at all 7 production call sites (see §16). Same single-facts change (`_BriefingFacts`) closed the away/vacation promises. No case was found where heat or cool ran into an open window. Out of scope: #1230 (per-day latch, drift-proof live recompute, regenerate-on-change) |
| #878-followup (A) | A legitimate overnight reopen (close 7:00 PM today, reopen 2:00 AM the next morning) was silently dropped | `resolve_window_pair()`'s ordering check compared date-stripped `.time()` values (`time(2,0) <= time(19,0)` reads "before" on a bare clock face) instead of the real dated datetimes — and the very invariant matrix built to catch this bug held the date constant across every test case, hiding the exact defect |
| #878-followup (B) | "Close by 7:00 PM" shown hours after outdoor had already risen past indoor that morning — a stale future claim | The ODE crossing scan is forward-only from "now"; when the close condition is already true at compute time, the scan can only return the nearest future grid point, and every consumer rendered that identically to a genuine future prediction |
| #878-followup (D) | "Open 2:00 AM+" shown when outdoor had already dropped well below the comfort ceiling by ~9-11 PM — the app's own stated reopen condition was satisfied hours before it acted | `evening_open_time`'s reopen predicate compared outdoor against the live `predicted_indoor` curve, which an unrelated feature (pre-cool banking ahead of a hotter following day) can pull well below `comfort_cool` overnight — reactivation eligibility was accidentally answering "has outdoor caught up with tonight's banking depth" instead of "is it cool enough to skip the AC" |
| #878-followup (C) | "(<77°F)" shown next to the reopen time, implying that number gated reopening | The close-side `threshold` constant (`comfort_cool + ECONOMIZER_TEMP_DELTA`) was reused verbatim in the open-side text at five call sites because it was the nearest value in scope — no code path has ever actually gated reopening on that number |
| #878-followup (E) | The chart's `predicted_activity`/"windows recommended" indicator never showed a nat-vent window on any Hot day, contradicting the briefing | `chart_data.walk_forward_regime()` (built for Issue #802) hard-coded `nat_vent_active=False` for every hour of any day whose mode wasn't `"off"` — it was scoped to Warm/Mild days only and never extended when Hot's own intraday close/reopen cycle (#876) was added elsewhere |
| #948 | Two paired defects on a Mild (72°F) day: (1) briefing claimed "I warmed to 68°F before sunrise — now HVAC is off" when thermal mass alone held the temperature (no heat ever ran), and a sibling unconditional claim in `_warm_day_plan()`'s "HVAC is off this morning."; (2) "Reopen windows around 12:00 PM when the evening air cools back down" — a noon reopen mislabeled "evening" | (1) The day-type sentences asserted a past-tense HVAC action purely from classifier/window state, with no check against a real runtime signal — fixed by gating on `coordinator.day_record.hvac_runtime_today() > 0` (threaded through `briefing.build_text()` as `overnight_heat_engaged`); `_leaving_home_section()`'s away+cool/away+heat "I've applied setback..."/"I've dropped to X..." claims had the identical shape and were gated on a separate `automation_overridden` signal (disabled/manual-override/paused — the same inputs `status.automation_status()` reads). (2) `evening_open_time`'s reopen scan had no requirement that outdoor's peak actually exceeded `comfort_cool` before treating a dip as "safe to reopen" — a pre-peak forecast dip satisfied the reopen predicate at the very next forecast grid point, hours before the real peak. Fixed via a new margin-based `nat_vent_ceiling_breach_reached()` predicate (reuses the existing `_NAT_VENT_CUTOFF_MARGIN_F` against `comfort_cool` instead of `indoor`), applied via `find_temperature_crossing()` to bound the scan, and — per this section's own **structural fix, not another patch** rule — applied identically to `chart_data.walk_forward_regime()` so the chart and briefing text can't newly disagree on the reopen hour |

**Structural fix, not another patch:** every fix before #878 added a test that
reproduces *that* incident's exact reported numbers — proving the specific fix works,
never establishing the general invariant, which is why a structurally identical bug
shipped in a new shape (Hot, not Warm/Mild) the day after #876. **Any new incident in
this feature must add a case to the existing invariant matrix
(`TestResolveWindowPairInvariant` in `tests/test_briefing.py`) or a new curve shape to
the existing per-day-type end-to-end tests — never a new standalone test file or class
that only reproduces that one incident's numbers.** The matrix tests the *shape* of
this bug (an ordering relationship) independent of which day type or which specific
hour triggered it; a numbers-only regression test cannot catch a sibling occurrence in
a different code path.

**#948's ceiling-breach guard was validated against #788's own regression guard:**
`nat_vent_ceiling_breach_reached()` uses a strict `outdoor >= comfort_cool - margin`
comparator rather than a bare `outdoor > comfort_cool` check specifically so it does
not regress Issue #788's case — a legitimate reopen following a *sub-ceiling* close
(a comfort-floor-triggered close that never required outdoor to actually cross
`comfort_cool`) must still be reported. A bare strict-ceiling requirement would have
rejected that case outright, re-breaking #788 while fixing #948. Both
`nat_vent_plan.py`'s `evening_open_time` scan and `chart_data.walk_forward_regime()`'s
`ceiling_breached_today` tracking apply the same margin-based predicate for this
reason — see `nat_vent_ceiling_breach_reached()`'s own docstring for the exact
comparator and `tests/test_nat_vent_plan_single_source.py`/
`tests/test_walk_forward_regime.py` for the paired #788/#948 coverage.

**Lesson from #878-followup (A) — vary the date axis, not just the hour axis:** the
original matrix enumerated {present/absent} × {before/equal/after} combinations of
*clock hour*, but every fixture derived from one fixed calendar date — itself a form
of verification-by-example one level deeper than the pattern this section already
warns about. A hot day's evening reopen is *definitionally* an overnight event,
commonly landing after midnight; any new test fixture for `resolve_window_pair()`
must include at least one case where the dynamic close and dynamic open fall on
different calendar dates, not only different hours of the same date.

**`nat_vent_cutoff_already_reached` (Issue #878-followup B):** `compute_nat_vent_plan()`
exposes this bool — `True` when the winning cutoff equals the very first timestamp the
scan could possibly have examined, meaning the close condition was already true when
the (forward-only) curve was built, not a genuine future prediction. Every consumer
that renders a close time must branch on it via the shared `describe_close_timing()`
fragment (mirrors `describe_nat_vent_cutoff_reason()`'s treatment of the *reason* half
of the sentence) rather than always asserting the returned clock time as a scheduled
future event. This only applies to the close/cutoff side — `evening_open_time` is
scanned strictly `after` the cutoff, so it can never be "already true at curve start."

**Dated close (Issue #1231, absorbs #1218):** the briefing's close time and the engine's planned window period
both resolve the close through `nat_vent_plan.effective_window_close(cutoff, already_reached, static_close,
now)` and compare dated datetimes, never `.time()` values: already reached -> `now`; a cutoff dated another
day -> *today's* static close; otherwise the cutoff; no cutoff -> today's static close (None if there is
none). The warm-day ceiling-breach sentence is dropped when the breach is dated another day.

**Reactivation eligibility vs. exit eligibility must reference different "indoor"
values (Issue #878-followup D/E) — a named, permanent hazard, not a one-off fix:**
any future feature that changes what the ODE-predicted indoor curve targets overnight
(pre-cool banking is the first example; there will be others) can silently re-break
this unless the following distinction is preserved everywhere nat-vent reactivation is
evaluated:

- **Reactivation/entry questions** ("should we override the day's comfort target and
  use free air instead?") must compare outdoor against the **stable comfort target**
  (`comfort_cool`) — never the live predicted-indoor curve, which can be pulled away
  from that target by an unrelated feature (banking, TOU pre-conditioning, a future
  feature not yet written). `compute_nat_vent_plan()`'s `evening_open_time` scan and
  `chart_data.walk_forward_regime()`'s `decide_nat_vent_gate()` call (for `"cool"`-mode/Hot days
  only — `"off"`-mode days have no committed target to substitute) both apply this
  rule.
- **Exit questions** ("should an already-running session stop?") correctly keep
  comparing against the real/predicted indoor state — `decide_nat_vent_exit()`'s own
  comfort-floor check already assumes this, and `compute_nat_vent_plan()`'s close-side
  `outdoor_crossing` scan is the same category.

`chart_data.walk_forward_regime()` and `compute_nat_vent_plan()`
(`nat_vent_plan.py`) apply this same substitution independently (not through one
shared function — see the "residual divergence" note below) specifically so the
chart's forward simulation and the briefing's predictive text can't silently disagree
on the reopen hour again. `tests/test_walk_forward_regime.py`'s
`test_cross_check_walk_forward_agrees_with_compute_nat_vent_plan` is the regression
guard for this cross-surface agreement — reuses the exact live-instance curve from the
#878-followup incident and asserts both surfaces resolve the same reopen hour.

**Residual, intentional divergence between the two surfaces:** `compute_nat_vent_plan()`'s
`_nat_vent_reopen_reached()` uses a fixed `_NAT_VENT_CUTOFF_MARGIN_F = 1.0` margin,
while `chart_data.walk_forward_regime()`'s `decide_nat_vent_gate()` uses the configurable
`hysteresis`. This is pre-existing and deliberate (documented on
`_NAT_VENT_CUTOFF_MARGIN_F` itself: "a PREDICTIVE identification... distinct from the
live-control gates' own boundary choices") — the two surfaces may disagree by a few
minutes when `hysteresis != 1.0`, which is a different, much smaller class of
disagreement than the ~3-hour incident this section documents. Fully unifying them
(having `compute_nat_vent_plan()` call `decide_nat_vent_gate()` directly) would require
adding `hysteresis`/`nat_vent_delta`/`fan_mode`/`aggressive_savings` as new parameters
and updating every caller — considered and deliberately deferred; revisit if the
residual few-minutes divergence ever proves user-visible.

**`chart_data.walk_forward_regime()`'s "off"-only ceiling-guard escalation (Issue #878-followup
E):** `decide_ode_ceiling_guard()`/`ESCALATE`'s persistent `escalated_to_cool`
(the rest of the calendar day becomes HVAC-cool regime) is scoped to `day_mode ==
"off"` only, deliberately. A `"cool"`-mode (Hot) day never runs this step — it's
semantically inapplicable (there's no "off → cool" transition to escalate for a day
already at `"cool"`) and provably redundant: `decide_nat_vent_exit()`'s own
`CEILING_THRESHOLD` exit already stops nat-vent the moment outdoor gets too warm. Do
**not** extend the persistent-escalation concept to Hot days if this section is
revisited — a Hot day's morning window and evening reopen are two independent
opportunities in the same day, and applying `"off"` days' single escalate-once pattern
would silently suppress a later same-day reopen.

**Superseded by Issue #1436:** `predicted_activity[].windows_recommended`/`fan_active` are now the operation timeline's window periods and nat-vent sessions at each hour (the walk only without a timeline), and no chart strip reads the field ([Operation Timeline Spec](operation-timeline-spec.md#chart-activity-strips-issue-1436)). The note below is kept as history.

**Open question, not yet investigated (Issue #878-followup):** `chart_data`'s
`predicted_activity` array is produced by `chart_data.walk_forward_regime()`/
`chart_data.compute_predicted_activity()`. A separate, still-unconfirmed observation during this
investigation: `predicted_activity[].windows_recommended` appeared to stay `False`
across an entire forecast window even where `compute_nat_vent_plan()` reported a
reopen, in at least one live pull taken *before* Fix E shipped — expected, since Fix E
is exactly what corrects that. Whether any *other*, unrelated mismatch exists between
`windows_recommended` (a `chart_data.walk_forward_regime()`-derived per-hour flag) and the
classifier's own day-level `windows_recommended` field (`DayClassification`) has not
been checked and is not established either way — flagged here for a future session
rather than asserted as a bug.

---

## 8. Economizer (Window Cooling on Hot Days)

The economizer uses open windows on hot days to make the band's cooling cheaper. Under the #249 band
model it is **fan-assist only**: the comfort band (§6e) holds `comfort_cool`, so the economizer no
longer sets the HVAC mode or setpoint (Issue #264) — it runs the fan to pull cool outdoor air through
the open window. It never overrides the band; there is no separate economizer on/off toggle (it is
gated purely by the eligibility conditions below).

### Eligibility

All of the following must be true simultaneously:

| Condition | Formula / Value |
|---|---|
| Day type | `day_type == hot` |
| Windows open | `windows_physically_open == True` |
| **Free-cooling direction** | **`outdoor_temp < indoor_temp`** (Issue #327) — outdoor air must be cooler than indoor; if outdoor ≥ indoor the fan would heat the house rather than cool it |
| Outdoor temp ceiling | `outdoor_temp <= comfort_cool + ECONOMIZER_TEMP_DELTA` = `outdoor_temp <= 78°F` (defaults) |
| Time window | 6:00–9:00 AM **or** 5:00 PM–midnight |

The free-cooling-direction guard (Issue #327) mirrors the identical guard already required by nat-vent activation (§17). It prevents evening activation on hot days when outdoor temperatures remain above indoor well into the evening — a scenario where the economizer would work against comfort rather than assist it.

### Phase Behavior

| Mode | aggressive_savings | Phase | Condition | Action |
|---|---|---|---|---|
| Normal | `False` | Phase 1: cool-down | `indoor_temp > comfort_cool` | **Activate the fan only** — the #249 band already holds `comfort_cool`; the economizer pulls cool outdoor air through the open window to assist the band's cooling. It does **not** set the HVAC mode/setpoint (Issue #264). Since Issue #301 CA never programs a `heat_cool` dual band, so the old rationale ("would flip the `heat_cool` band to single `cool`") is historical; the fan-only rule stands. |
| Normal | `False` | Phase 2: maintain | `indoor_temp <= comfort_cool` | Activate the fan; the band stays armed (no `hvac_mode=off` — Issue #249) |
| Savings | `True` | Maintain only (skip Phase 1) | Any eligible condition | Activate the fan; band stays armed; no AC assist (savings relies on ventilation) |

When the economizer deactivates (conditions no longer met), the fan is turned off; the comfort band continues to hold the thermostat — no HVAC mode change is issued (Issues #249/#264).

---

## 9. Fan Control

Fans activate during natural ventilation and during the economizer (both phases — cool-down assists the band's cooling, maintain holds it; Issue #264). Fan behavior is controlled by the `fan_mode` config setting.

| fan_mode value | Activate action | Deactivate action |
|---|---|---|
| `disabled` | No action | No action |
| `whole_house_fan` | `turn_on` the configured `fan_entity` (using the entity's own domain — `fan`, `switch` or `input_boolean`, Issue #1941) | `turn_off` the configured `fan_entity` |
| `hvac_fan` | `climate.set_fan_mode` → the thermostat's fan-on value (a literal `"on"`, else the highest named speed; subject to the `hvac_fan_restrict_mode` guard below) | `climate.set_fan_mode` → the thermostat's fan-off value (`"auto"`, else an `auto*`/`off` mode, e.g. `"Auto low"` on a T6 Pro; never a mode known to keep the blower running while an auto/off mode exists; a speeds-only list uses its lowest speed, #968). Both come from the thermostat profile ([thermostat-profile-spec.md](thermostat-profile-spec.md), Issues #1556/#1566); with no safe off value CA does not start the HVAC fan |
| `both` (**not supported** — hidden from setup, #1175; out of scope for fixes) | Both `whole_house_fan` and `hvac_fan` actions (HVAC-fan leg subject to `hvac_fan_restrict_mode`; WHF leg unaffected) | Both deactivate actions |

### Fan Archetype Behavioral Contract (Issue #277)

`FAN_MODE_HVAC` and `FAN_MODE_WHOLE_HOUSE` have different behavioral roles. These contracts were implicit before Issue #277; they are now explicit.

#### `FAN_MODE_HVAC` — HVAC Blower / Air Circulation

The HVAC fan circulates indoor air through the duct system. It is an integral part of the thermostat and does not exchange air with the outdoors.

| Behavior | Detail |
|---|---|
| On activation | `climate.set_fan_mode(on)` issued; comfort band **stays armed**; HVAC mode unchanged; thermostat self-arbitrates (compressor runs if needed) |
| On deactivation | `climate.set_fan_mode(auto)` issued; comfort band unchanged |
| Stops when windows close? | **No** — unless `natural_vent.active = True` at the time all sensors close. Fan-only circulation is independent of window state; only the nat-vent path stops the fan on sensor-close. |
| HVAC mode captured? | No — `fan_owner.pre_fan_hvac_mode` is not set |

**Issue #984 — `fan_owner.reconcile()` now structurally honors the "stops when windows close? No" row above, rather than that being a claim the docs made that reconcile's code didn't actually follow.** Before this fix, reconcile's not-eligible branch applied one archetype-blind rule ("no nat-vent eligibility ⇒ unwarranted ⇒ turn off") that contradicted this table for `FAN_MODE_HVAC`: an ordinary blower cycle with no open sensor got turned off and exited through the nat-vent-exit/grace path anyway, even though this contract has always said HVAC-fan circulation doesn't depend on window state. The fix reuses the archetype grouping already established at `automation.py:5094-5118` (Issue #561/#134, the same "`FAN_MODE_HVAC` has no separate physical-exterior-airflow requirement" reasoning that guards the reactivation-gate sensor check there) via a shared `_fan_archetype_requires_open_sensor()` helper, so both call sites now derive the same archetype split from one place instead of two independently-maintained inline tuples. See [§9e-B reconcile decision table, Issue #893/#984](08-COMPUTATION-REFERENCE.md#9e-thermostatic-fan-loop-and-startup-reconciliation-issue-327) for the reconcile-side outcome. `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH` behavior is unchanged by this fix.

##### `hvac_fan_restrict_mode` — heat/cool/both restriction (Issue #835)

Orthogonal to `fan_mode` (which mechanism runs) and independently configured: `hvac_fan_restrict_mode` gates *when* the HVAC-fan leg (`fan_mode = hvac_fan` or `both`) is allowed to activate, based on which HVAC mode last ran. It does **not** affect the whole-house fan leg — a `FAN_MODE_BOTH`-configured install still activates WHF normally even while the HVAC leg is restricted. Purpose: running the blower shortly after a cooling cycle re-evaporates condensate off the still-wet evaporator coils, raising indoor humidity — a real problem in humid climates.

| Value | Behavior |
|---|---|
| `both` (default) | No restriction — current/legacy behavior, unchanged. |
| `heat` | Blocks HVAC-fan activation while the thermostat is currently in `cool` mode, or `off` with a cooling cycle (`hvac_action == "cooling"`) recorded within the last 2 hours **while the house is humid** (Issue #1693, below). Recommended for humid climates. |
| `cool` | Symmetric restriction: blocks activation while currently in `heat` mode, or `off` with a heating cycle within the last 2 hours. No known real-world use case; included for selector symmetry. Humidity never changes it (heating leaves no condensate on the coil; deliberately unchanged by Issue #1693). |

**Humid-aware "cooled within 2 h" clause (Issue #1693, plan #1507 H2).** Occupant view: on a blower install that
chose Heat only, the blower waits out the 2 hours after a cooling run only while the house is humid, because only then
does a wet coil blow its water back into the room; a dry house gets its blower circulation (free cooling) straight
away. The clause applies when the decision's indoor dew point (`EngineFacts.indoor_dew_point_f`,
[Dew-point facts](#dew-point-facts-issue-1690)) is at or above `HVAC_FAN_RESTRICT_DP_F` (55 °F) and stays applied
until it falls to `HVAC_FAN_RESTRICT_DP_RELEASE_F` (54 °F): one latch `hvac_fan_restrict_humid`
(`humidity_facts.HVAC_FAN_RESTRICT_LATCH_SPEC` in `LATCH_SPECS`, `latch_above`), stepped on the coordinator's
5-minute dew-point tick with the other humid latches and re-stepped by each decision from `EngineFacts.humid_latches`
(`humidity_facts.hvac_fan_restrict_humid`, pure; the one facts reader `_facts_dew_points`, shared with the humid-air
guard, takes only a finite number, anything else is unknown). The constants live with the humid-air guard's in
`humidity_facts.py`. **Unknown indoor dew point = the 2 h rule exactly as before.** Internal constants, no option; not tied to
the humid-air guard's On/Off option (a different rule: the guard judges outdoor air brought in, this judges the
house's own air). The same 55 °F as the guard's relative floor with a different meaning (distinct constants). The
humid clause never extends the 2 h window, and the "currently in `cool` mode" clause, `both` (default, restricts
nothing) and the whole-house fan leg are unchanged. One verdict per activation:
`fan_owner._hvac_fan_restriction_verdict()` is read once by `fan_owner.activate()`. For `hvac_fan` it is taken at
the early check (before the toggle floor, #1196) and reused by the blower write, with no await in between; for `both`
it is taken at the blower write, after the whole-house-fan leg's `fan_owner.suppress_hvac()` switched the thermostat
off, so the blower is judged on the thermostat it will actually run with (as before #1693).
`fan_owner.hvac_fan_restriction_block_reason()` (its `.reason`) serves `fan_owner.fan_start_runtime_refusal()`. Logs: the existing INFO `Feature suppressed: HVAC fan not activated — restricted to
heat — HVAC cooled within the last 2h, humid indoors (indoor_dew_point_f=<x>) (<trigger>)` when humid (the unchanged
reason when unknown), and INFO `HVAC fan restriction lifted: cooled within the last 2h but dry indoors
indoor_dew_point_f=<x> release_f=54.0 -- the blower may run (<trigger>)` when dry (dew points through
`humidity_facts.fmt_dp_log`). No Activity row (the restriction never had one) and no Status line.
Tests: `tests/test_humid_fan_restrict_1693.py`; Tier-A scenarios
`tools/simulations/golden/humid_fan_restrict_1693_*.json` (promoted after owner review, #1507).

Implementation: `fan_owner._hvac_fan_restriction_verdict()` is the single choke point, read by `fan_owner.activate()` before the `climate.set_fan_mode(on)` write (at the early check for `hvac_fan`, at the blower write for `both`; see above) — both HVAC-fan trigger paths (the periodic duty-cycle circulation and the natural-vent/economizer free-cooling path) converge there before any hardware write happens, so no duplicated gate logic exists. When blocked, `fan_owner.activate()` returns `FanCommandResult.SUPPRESSED` and logs `"Feature suppressed: HVAC fan not activated — <reason>"` at INFO — no `fan_activated` event fires and `fan_owner.active` is not set, since nothing was actually commanded. This is a **start-gate only**: it does not force an already-running HVAC-fan cycle off mid-run if HVAC begins actively heating/cooling in the restricted direction partway through.

`HeatOrCool._last_hvac_heating_active` / `_last_hvac_cooling_active` (ISO timestamps) track the most recent live `hvac_action` read of `"heating"`/`"cooling"`, updated once per coordinator cycle (piggybacking on the existing unconditional `hvac_action` read in `_async_update_data()` rather than polling separately). Unlike override/grace state, these two fields are **restored** (not clean-slate) across an HA restart via `get_serializable_state()`/`restore_state()` — forgetting a recent cooling cycle on restart would let the guard immediately approve activation into a still-wet coil, recreating exactly the issue the feature exists to prevent. No recorded history for the restricted mode is treated as "not recently active" (allowed) — absence of evidence isn't itself a block.

#### `FAN_MODE_WHOLE_HOUSE` — Separate Exhaust / Air Exchange Fan

The whole-house fan is a dedicated appliance (e.g., `fan.*` or `switch.*` entity, or an `input_boolean.*` helper the home's own automation follows, Issue #1941) that pulls outdoor air through the house. Running it with active heating or cooling wastes energy or fights the thermostat.

| Behavior | Detail |
|---|---|
| On activation | Fan entity turned on; **HVAC set to `off`**; current thermostat mode captured in `fan_owner.pre_fan_hvac_mode`. Applies whether CA initiated the activation (`fan_owner.activate()`) **or** a manual/remote fan-on was detected (`fan_owner.handle_fan_manual_override()`, Issue #495) — both funnel through the shared `fan_owner.suppress_hvac()` helper, so the mutual-exclusion rule has exactly one suppression path. |
| On deactivation | Fan entity turned off; HVAC mode restored from `fan_owner.pre_fan_hvac_mode` (then `fan_owner.pre_fan_hvac_mode` cleared) for a CA-initiated session (`fan_owner.deactivate()`). A manual/remote session instead **reclassifies** (`fan_owner.release_hvac_and_reclassify()`, Issue #495) rather than blindly restoring the captured mode — an RF-remote-timer session can span hours (up to 12h), so the mode captured at activation is often stale by exit (e.g. it can straddle a sleep-setback transition). |
| Stops when windows close? | **Yes** — when ALL monitored sensors close, the fan deactivates and HVAC is restored, regardless of `natural_vent.active` value |
| HVAC mode captured? | Yes — `fan_owner.pre_fan_hvac_mode: str \| None` holds the thermostat mode at activation time (e.g., `"heat_cool"`, `"cool"`) |

#### `FAN_MODE_BOTH`

**As of v0.4.72 (Issue #424), `FAN_MODE_BOTH` is no longer selectable via config** — it was removed from the setup/options fan-mode selector, and existing configs with `fan_mode: "both"` are migrated to `FAN_MODE_WHOLE_HOUSE` on config-entry load. The behavior contract below remains accurate only because the branch logic is intentionally left in place in `automation.py`/`coordinator.py` (unreachable for new configs, not deleted) — not because users can still pick it.

Each component (HVAC fan + whole-house fan) follows its own archetype contract above. `fan_owner.pre_fan_hvac_mode` is still set, because the whole-house fan component requires HVAC suppression.

### Structural WHF/AC Mutual Exclusion — `fan_owner.owns_hvac()` Choke-Point Guard (Issue #392 Fix 1b)

**Can the whole-house fan and the compressor ever both be commanded on at the same time? No — this is now a structural guarantee, not a per-caller convention.**

Before Issue #392, mutual exclusion was enforced only by convention inside `fan_owner.activate()`/`fan_owner.deactivate()` themselves (see the behavioral contract table above). Nothing stopped any of the ~13 other `_set_hvac_mode()` call sites, or the several `_apply_comfort_band()` call sites, from writing an active HVAC mode while a WHF session owned the thermostat. This was a real, confirmed gap: `apply_classification()`'s normal (non-`aggressive_savings`) fall-through called `_apply_comfort_band()` → `_set_temperature(..., mode="cool")` on every 30-minute cycle even while `natural_vent.active` was `True` under `FAN_MODE_WHOLE_HOUSE` — re-arming the thermostat to `cool` every cycle while the WHF was physically running, fighting the fan CA itself had just turned on.

**The fix: one guard at the single choke point every HVAC write already passes through**, rather than patching each caller individually (per this project's "trust internal invariants, single choke point" philosophy).

```python
def owns_hvac(self) -> bool:
    fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
    return fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH) and self.pre_fan_hvac_mode is not None
```

`fan_owner.owns_hvac()` is `True` only when both hold: the configured archetype includes a whole-house fan, **and** a suppression session is currently active (`fan_owner.pre_fan_hvac_mode is not None` — the same flag `fan_owner.activate()`/`fan_owner.deactivate()` already use to track an active suppression). It deliberately does not use `natural_vent.active`, because that flag is also `True` for `FAN_MODE_HVAC` nat-vent sessions, where HVAC is *not* suppressed and writes must be allowed through.

Both HVAC-writing functions check this at their very top, before any service call:

```python
# inside _set_hvac_mode(mode, *, reason) and _set_temperature(temperature, *, reason, mode)
if mode != "off" and self.owns_hvac():
    self._log_whf_write_blocked(reason)
    if self._emit_event_callback:
        self._emit_event_callback("hvac_write_blocked_whf_active", {"attempted_mode": mode, "reason": reason})
    return
```

`_log_whf_write_blocked()` (Issue #874) logs this at **INFO**, not `WARNING`:

```python
def _log_whf_write_blocked(self, reason: str) -> None:
    _LOGGER.info(
        "HVAC write blocked — whole-house fan owns thermostat (zone=%s, %s)",
        self.climate_entity,
        reason,
    )
```

Key properties:
- **`mode == "off"` is never blocked** — the guard only intercepts attempts to arm an *active* mode (`heat`, `cool`, `heat_cool`) while WHF owns the thermostat. Turning HVAC off is always allowed (it's what a WHF session wants anyway).
- **Silent drops are made visible, at INFO.** This guard fires on every expected mode handoff to the whole-house fan — routine, not an anomaly — so it logs `INFO` (see `docs/06-LOGGING-GUIDELINES.md`'s narrowed guard-block rule), not `WARNING`. It still emits `hvac_write_blocked_whf_active` (payload: `attempted_mode`, `reason`) so the Activity Log shows the interception rather than the write simply vanishing — per this project's Observability Requirements.
- **`apply_classification()` also short-circuits before reaching the guard.** For `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`, the nat-vent branch — as of Issue #495, `if natural_vent.active or fan_owner.owns_hvac():` — returns immediately after `natural_vent.apply_nat_vent_hvac_state()` — the same early-return pattern already used for `aggressive_savings=True` — so the classification cycle does not even attempt (and log) a band-arm the choke-point guard would silently drop, and does not waste a cycle computing `select_comfort_band()` or running the ODE ceiling guard while WHF owns the thermostat. The `fan_owner.owns_hvac()` disjunct is additive, not a replacement: it covers a manual/remote WHF session (which sets `fan_owner.pre_fan_hvac_mode` via `fan_owner.suppress_hvac()` but is not a nat-vent decision, so `natural_vent.active` stays `False`) without weakening coverage for the pre-existing `fan_owner.reconcile()` adopted-session case, which sets `natural_vent.active` directly without touching `fan_owner.pre_fan_hvac_mode`. `FAN_MODE_HVAC` keeps falling through to the comfort-band write exactly as before, because fan and compressor coexist for that archetype (see §6c).

**This closes Root Cause #2 of Issue #392 directly.** Because both writer functions share this one choke point, no future caller — however it decides to call `_set_hvac_mode()` or `_set_temperature()` — can bypass WHF/AC mutual exclusion. The answer to "can WHF and AC ever both be on" is now enforced at exactly one place, not re-derived correctly (or incorrectly) at every call site.

**Dispatcher-synced audit trail for `fan_owner.pre_fan_hvac_mode` (Issue #722).** `door_window_fsm.py` reads `fan_owner.owns_hvac()` directly as a cross-subsystem input (door/window needs to know whether HVAC is currently WHF-suppressed) — a real coupling Issue #717 identified but deliberately did not wire, since deriving it from the `NAT_VENT_SESSION_*` diff would have been wrong (HVAC-fan-mode nat-vent leaves HVAC unsuppressed even while active). Issue #722 gives it its own correctly-keyed wiring instead: a new `_resolve_whf_hvac_suppression()` chokepoint wraps every real write of `fan_owner.pre_fan_hvac_mode` — there are **4**, not the 2 originally suspected: `fan_owner.suppress_hvac()` (sets it), `fan_owner.release_hvac_and_reclassify()` (clears it), and **both** of `fan_owner.deactivate()`'s stranded-suppression-release branches above (the already-inactive branch and the active-fan-being-turned-off branch — each independently clears the field and was missed in the original write-up). The chokepoint emits `WHF_HVAC_SUPPRESSED`/`WHF_HVAC_RELEASED` into a `_dispatched_whf_owns_hvac` mirror attribute, same audit-trail-only role as every other `_dispatched_*` mirror (see `nat-vent-lifecycle-spec.md` § Dispatcher wiring status) — `door_window_fsm.py`'s actual input still reads `fan_owner.owns_hvac()` directly, not the mirror, because several tests set `fan_owner.pre_fan_hvac_mode` directly without going through the dispatcher (same test-fixture conflict that reverted the FSM-builder wiring for the other 3 cross-reads).

**Shadow-diagnostic parity for `fan_owner.pre_fan_hvac_mode` (Issue #724).** Separate from the dispatcher wiring above: `coordinator.py`'s `_sync_shadow_inputs()` — the raw-copy mechanism keeping the diagnostic `shadow_automation_engine` in sync with production (see §9 shadow-engine notes and Issue #613/#631/#673/#716) — never copied `fan_owner.pre_fan_hvac_mode`, so `shadow_automation_engine._whf_owns_hvac()` was permanently `False` regardless of production's real state. The issue as filed called this "dormant" (nothing reads the shadow's `fan_owner.owns_hvac()` directly or exposes it on a sensor), but that check stopped one hop short: `_sync_paused_by_door_with_live_sensors()` — called from 4 already-mirrored entry points (`apply_classification`, `handle_bedtime`, `handle_morning_wakeup`, `handle_pre_cool`) — reads `fan_owner.owns_hvac()` as part of an early-return guard before calling `_pause_for_door_window()`, which sets `_paused_by_door`, a field the shadow-diagnostic's `mirror_agrees`/`door_window_mirror_agrees` axes directly compare. Without the raw copy, a genuine WHF session with a monitored window open (WHF's designed use case) made the *shadow* engine incorrectly self-pause while production correctly did not — a real, live-reachable false-disagreement source on the shadow diagnostic, not merely a future risk. Fixed by adding `fan_owner.pre_fan_hvac_mode` to `_sync_shadow_inputs()`'s raw-copy block, the same one-line-per-field pattern as `fan_owner.active` (Issue #716). Zero production/HVAC impact — the shadow engine is permanently `dry_run=True`.

**Restart persistence, engine-identity simplification, and reload-based promotion (Issues #727 → #729).** Three related changes to the runtime control model above the mechanisms described in this section, the last two shipped together in #729 as a redesign of #727's original approach:

1. **Restart persistence (Issue #727).** The 3 per-subsystem FSM-authoritative switches were originally designed to reset to legacy/off on every Home Assistant restart, as a Phase R rollout safety guarantee. Issue #727 reversed this at the owner's request. Issue #729 then retired the 3 switches entirely (see #2) — only the single remaining `shadow_engine_primary` boolean is persisted now, restored in `async_restore_state()` **before** the same-day gate (unlike most of that function's restore logic, which discards state from a prior calendar day), since it's a mode-like setting, not daily ephemeral state.

2. **Single engine-identity switch, replacing 3 independent per-subsystem switches (Issue #729).** `switch.climate_advisor_nat_vent_fsm_authoritative`/`..._door_window_fsm_authoritative`/`..._override_grace_fsm_authoritative` let each engine's 3 FSM-authoritative flags vary independently — 2 engines × 8 combinations each, far more control surface than was ever actually used. As of #729, each engine's flags are fixed at construction: `_engine_a` is always fully legacy, `_engine_b` is always fully FSM. `switch.climate_advisor_shadow_engine_primary` is the sole remaining axis, choosing which whole engine identity is primary.

3. **Reload-based promotion, replacing a live in-process swap (Issue #729).** `coordinator.automation_engine`/`shadow_automation_engine` were plain instance attributes fixed at construction under #727 — the shadow engine (§9 below) could never issue real commands, only compare forever. #727 first made them routing properties over two fixed engine handles (`_engine_a`/`_engine_b`), selected by `self._shadow_is_primary`, and had `async_set_shadow_engine_primary()` swap them live, carrying over command-tracking fields and FSM flags by hand. **#729 found this couldn't work**: `AutomationEngine` schedules 13 internal `async_call_later` timers whose closures capture `self` at schedule time — a live swap cannot migrate an in-flight timer to the newly-primary engine, so anything still pending (grace expiry, a pending setpoint retry, etc.) kept firing against the demoted engine. #729 replaced the live swap with persist-then-reload: `async_set_shadow_engine_primary()` now saves the choice to disk and calls `hass.config_entries.async_reload()` (fire-and-forget, matching the same safe pattern `repairs.py`'s own reload call uses for code that belongs to the entry being reloaded). The reload's teardown (`coordinator.async_shutdown()` → both engines' `cleanup()`) cancels every internal timer as a side effect of code that's already tested and already runs on every real restart; the rebuild path re-reads the persisted flag via the same `_apply_engine_roles()` helper used for restart-persistence. Along the way, #729 also found and fixed 5 of those 13 timers (the setpoint-retry chain and the two post-fan setpoint-verify timers) had never been tracked/cancelled by `cleanup()` at all — a real gap independent of the live-swap problem, since one of them can issue a real `_set_temperature()` call up to 15 minutes after its engine stops being primary. **Known, accepted limitation** (logged at WARNING every time the switch is used, not blocked on): the FSM engine's decision coverage is a strict subset of production's (see the un-mirrored entry-point list earlier in `coordinator.py`), so a decision only the demoted engine's un-mirrored code path made may not fire identically on the newly-primary engine until that coverage gap is separately closed. #729 also added `role=` to the 5 real-command log chokepoints (`_set_hvac_mode`/`_set_temperature`/`fan_owner.activate`/`fan_owner.deactivate`/`_notify`) — previously a single shared module logger made production's and shadow's log lines indistinguishable in raw HA log output. **#1102 annotation:** #729's teardown covered **engine** timers only. Coordinator-level handles were still discarded (the 300 s startup-coalesce timer, the weather retry, the STARTED listener, api.py's cancel-override follow-up) or never released (occupancy listeners, fan-remote burst, pre-cool trigger), so a reload inside the startup window left the old coordinator alive to drive its engine again. Also, teardown does **not** run on a real restart (HA unloads entries only on reload/removal), contrary to "already runs on every real restart" above. See [Teardown Contract](02-ARCHITECTURE-REFERENCE.md#teardown-contract-issue-1102).

**Follow-up direction (not yet implemented):** `fan_owner.owns_hvac()` is deliberately named and doc-commented in the code as the seed of a future `FanSession.may_run_hvac()` method. The Issue #392 shaping analysis found that `natural_vent.active`, `fan_owner.active`, `fan_owner.pre_fan_hvac_mode`, and `fan_owner.override_active` are one concept ("a fan/HVAC-suppression session with an owner and rules") fractured across four loose attributes with no single owner. A `FanSession` class that owns this state and exposes `activate()`/`deactivate()` (idempotent by construction) and `may_run_hvac(mode) -> bool` is tracked as a **separate, deferred follow-up issue** — it is not implemented as part of Issue #392. `fan_owner.owns_hvac()` and the idempotency guards in §9f below are the small, safe cuts taken now that are consistent with that future direction, without taking on the risk of a full extraction in a bugfix PR.

**Test coverage:** `tests/test_whole_house_fan_hvac_suppression.py`, `tests/test_fan_control.py` — exact function names pending as of this doc pass; both files carry the current coverage for this guard.

### 9a. Fan State Tracking

The coordinator maintains six internal fields to manage fan state across activate/deactivate calls and detect user overrides:

| Field | Type | Purpose |
|---|---|---|
| `fan_owner.active` | `bool` | Whether Climate Advisor **commanded** the fan on and still considers it on (Issues #1103/#1104: ownership means CA issued the command; a blower the thermostat started on its own is never recorded here). Always `False` when `fan_mode = disabled` |
| `fan_owner.on_since` | `datetime \| None` | Timestamp of when `fan_owner.activate()` last turned the fan on |
| `fan_owner.override_active` | `bool` | Whether a user manual fan override is in effect |
| `fan_owner.override_time` | `datetime \| None` | Timestamp of when the fan override was detected |
| `fan_owner.command_pending` | `bool` | Set to `True` immediately before the integration issues a fan command; cleared immediately after |
| `fan_owner.command_time` | `datetime \| None` | Timestamp recorded at the start of every `fan_owner.activate()` and `fan_owner.deactivate()` call; used by `fan.is_recent_command()` as a timestamp-based secondary guard |
| `fan_owner.pre_fan_hvac_mode` | `str \| None` | **`FAN_MODE_WHOLE_HOUSE` only.** Captures the thermostat's HVAC mode immediately before fan activation (e.g., `"heat_cool"`, `"cool"`). Restored to the thermostat on deactivation, then cleared to `None`. `None` when no whole-house fan session is active or when using `FAN_MODE_HVAC`. Persisted in state across HA restarts so HVAC restoration survives a restart during a fan session. Cleared whenever `fan_owner.deactivate()` is called with `release_suppression=True` (Issue #618 — see below), independent of whether that call also writes a restored mode right now. |

**Ownership (Issues #1103/#1104) -- CA owns only fans it commanded.** `fan_owner.active` is set by `fan_owner.activate()` (and by the adopt branches of reconcile for a fan someone set on with no CA record); it is **never** set because the thermostat reported `hvac_action = fan`. A thermostat-initiated HVAC blower -- an Ecobee fan-minimum-runtime cycle or the post-heat/cool blower tail, recognised by `hvac_action == "fan"` while the `fan_mode` attribute is `auto`/`off`/empty (`fan_mode_resolver.is_thermostat_schedule_signal`) with no CA command, session or override behind it (`fan_owner.is_thermostat_schedule_blower`, the single classifier) -- is **observed, never adopted, never stopped, never a grace**, in every fan mode: the Activity Report gets `fan_observed_started` / `fan_observed_stopped` and the fan status reads `running (thermostat)`. Before the fix CA adopted that blower, later tried to stop it (the nat-vent floor/outdoor rules), the thermostat restarted it, and each stop looked like a manual override that started a grace period -- the occupant saw repeated "manual override" graces and a fan that fought CA all afternoon. When fan control is disabled (`fan_control_enabled(fan_mode)` is `False`), CA owns no fan at all: thermostat fan activity and manual `fan_mode` flips are logged and recorded only (no grace), and `fan_owner.active`/`fan_owner.on_since` are forced `False`.

**Self-heal of a stale ownership flag (Issues #1103/#1104).** Four independent paths clear an `fan_owner.active` that no longer describes anything CA commanded: (1) `restore_state()` ignores a persisted `fan_active` when the configured fan mode is disabled and, if CA had owned a blower under the previous configuration, arms a one-shot release that the next reconcile performs (`fan_orphan_released`: `climate.set_fan_mode` to the off value; with automation off it is skipped and cleared, Issue #1108); (2) `fan_owner.deactivate()` clears the flags when disabled instead of returning with them set; (3) the 30-minute `fan.self_heal_ownership()` invariant clears `fan_owner.active` when the blower is physically off and no CA command, nat-vent session, minimum-runtime cycle or override explains it (`fan_ownership_self_healed`; whole-house-fan-only is left to the drift check); (4) reconcile's `not-applicable` branch (§9e-B) clears it on every trigger when fan control is disabled.

**`fan_owner.activate()`** sets `fan_owner.command_time = dt_util.now()` and `fan_owner.command_pending = True`, issues the fan-on service call, then sets `fan_owner.active = True` and records `fan_owner.on_since`. If `fan_owner.override_active` is `True` at activation time, the call is skipped so the integration does not fight the user's manual setting. For `FAN_MODE_WHOLE_HOUSE` (or `both`), the current thermostat HVAC mode is captured in `fan_owner.pre_fan_hvac_mode` and HVAC is set to `off` before the fan is turned on.

**`fan_owner.deactivate()`** follows the same pattern in reverse: sets `fan_owner.command_time = dt_util.now()` and `fan_owner.command_pending = True`, issues the fan-off service call, then clears `fan_owner.active` and `fan_owner.on_since`. Override state is not checked on deactivation — the intent is always to stop the fan when the economizer or transition logic calls for it. For `FAN_MODE_WHOLE_HOUSE` (or `both`), HVAC mode is restored from `fan_owner.pre_fan_hvac_mode` and that field is cleared to `None`, gated by two independent parameters (Issue #618):

- **`restore_hvac`** (existing, pre-#618): whether to *write* the restored mode right now. `False` during nat-vent cycling-off so the session can continue without re-engaging HVAC between cycles, and while `_paused_by_door=True` (Issue #523) so a restore never fires into an open window.
- **`release_suppression`** (new in #618, default tracks `restore_hvac` when not given, matching historical behavior for existing callers): whether this call ends WHF ownership of the thermostat (clears `fan_owner.pre_fan_hvac_mode`) **independent of whether it also writes a mode right now**. Genuine session-end callers (`natural_vent.exit_nat_vent()`'s sensor-open branch, `fan_owner.reconcile()`'s `no-fan` branch) pass `release_suppression=True` explicitly even when `restore_hvac=False` — don't write into an open window, but don't strand the snapshot either. Mid-session cycling-off (`natural_vent.nat_vent_temperature_check()`) leaves this at its `restore_hvac`-tracking default, since that stranding is intentional (session ongoing, expected to resume).

**Why the split was needed (Issue #618 incident, 2026-08-10):** before this fix, `restore_hvac=False` always skipped clearing `fan_owner.pre_fan_hvac_mode` too — correct for mid-session cycling, but wrong for a genuine session end that merely couldn't write a mode right now (an open window). `natural_vent.exit_nat_vent()`'s sensor-open branch and the reconcile `no-fan` branch (when `_paused_by_door=True`) both hit exactly this shape, leaving `fan_owner.pre_fan_hvac_mode` stranded non-`None` for as long as the pause condition lasted. Because `fan_owner.owns_hvac()` (§9c below) reads only `fan_owner.pre_fan_hvac_mode is not None`, `apply_classification()`'s `DEFER_NAT_VENT` gate kept reporting the WHF as still owning the thermostat for **~4.5 hours** after a window closed and the session had genuinely ended, silently blocking the HVAC-mode restore that should have happened the moment `handle_all_doors_windows_closed()` ran. See the Issue #618 tracking issue for the full incident writeup.

**Observe-only stranded restore (Issue #1305).** When the fan is already inactive and a release with `restore_hvac=True` runs (e.g. a window close after a nat-vent cycling-off) while automation is switched off, `_set_hvac_mode(_restore_mode)` comes back `DRY_RUN`: the thermostat stays where the fan session left it (usually Off). Then no `Restored HVAC mode from stranded fan suppression` action and no `stranded_hvac_suppression_restored` event are recorded; INFO `[DRY RUN] Would restore HVAC mode <mode> after the whole-house fan stopped` instead. Ownership (`fan_owner.pre_fan_hvac_mode`) is still released: the session is over, and keeping it would make `fan_owner.owns_hvac()` block the plan after re-enable with nothing left to release it (the #618 stranding). Switching automation back on runs the re-enable refresh (#1296), which re-applies the plan and restores heating/cooling for real. Tests: `tests_ha/test_observe_only_stranded_restore_1305.py`.

**`fan_owner.reconcile()`'s `no-fan` branch** (§9e-B, Issue #405) is the second release point for a session that ended via cycling-off and never reactivated — it now also always passes `release_suppression=True` (fixing the same #618 stranding for the case where a stale snapshot survived past a `_paused_by_door` window), and additionally accepts a `recent_hvac_session_ended: bool` parameter (Issue #618): `True` when the reconcile was triggered by a thermostat `hvac_action` transition directly out of `cooling`/`heating` into `fan` — the normal internal post-compressor blower phase, not an out-of-band fan appearance. When `True`, the branch releases any stranded suppression but never writes a restored mode, since a legitimate active/just-finished cooling or heating session must never be interrupted by this reconcile. (2026-08-10 incident: this exact branch force-set HVAC to `off` five minutes after AC had legitimately started cooling, because it misread the blower phase as "the WHF stopped.")

### 9b. Fan Override Detection

Fan override detection runs in two places:

1. **`fan.async_entity_changed()`** — a state-change listener registered on the `fan_entity` (for `fan_mode == whole_house_fan` or `both`). When the entity state changes, the listener checks whether `fan_owner.command_pending` is set. If the flag is clear, the state change was user-initiated, not integration-initiated, and a fan override is recorded: `fan_owner.override_active = True`, `fan_owner.override_time = utcnow()`.

2. **`_async_thermostat_changed()`** — the existing thermostat state listener is extended to also inspect the thermostat's `fan_mode` attribute (for `fan_mode == hvac_fan` or `both` -- the one predicate `fan_mode_resolver.thermostat_blower_is_ca_fan()`; **Issue #1197, owner decision 2026-11-01: under `whole_house_fan` the thermostat's blower is the occupant's own equipment, not Climate Advisor's fan, so a blower change creates no override, starts no grace and never reaches `fan_owner.on_fan_turned_off()` -- it is logged at INFO (`Thermostat blower change ignored: not Climate Advisor's fan (fan_mode=whole_house_fan) ...`), exactly as in `disabled` mode**;  **Issue #1103: the code now matches this gate** -- the #37 detector previously ran in every mode including `disabled`, so a fan-less install treated a thermostat fan flip as a manual override and started a grace period. With fan control disabled the change is only logged at INFO). If the fan_mode attribute changes while `fan_owner.command_pending` is clear **and** `fan.is_recent_command(30.0)` returns `False`, a fan override is recorded using the same fields. The 30-second window is required because cloud-connected thermostats can echo the integration's own `climate.set_fan_mode` call seconds after `fan_owner.command_pending` has already been cleared (Issue #239).

The same guard applies in **`fan.async_entity_changed()`** (belt-and-suspenders): `fan_owner.command_pending` is checked first; `fan.is_recent_command(30.0)` is checked as the fallback.

#### Compound command-pending guard in `_async_thermostat_changed()` (Issue #205/206)

`_async_thermostat_changed()` contains two override-detection paths: the **normal path** (checks `hvac_mode` / `hvac_action` for HVAC changes) and the **pause-path** (checks for thermostat state changes while `_paused_by_door` is `True`). Both paths share the same suppression guard — before acting on any state change as a user override, the listener checks whether the change was automation-issued by testing:

```python
if self._hvac_command_pending or self.command_pending or self._temp_command_pending:
    return  # change was automation-issued; ignore
```

All three flags must be tested together. Testing only `_hvac_command_pending` is incorrect because **automation sequences frequently call `fan_owner.deactivate()` before `_set_hvac_mode()`** (for example, natural ventilation exit). In that sequence:

1. `fan_owner.deactivate()` sets `fan_owner.command_pending = True` and issues the fan-off service call.
2. The thermostat state listener fires while `fan_owner.command_pending` is `True` but `_hvac_command_pending` is still `False`.
3. If only `_hvac_command_pending` is checked, the guard is bypassed — the listener misidentifies the automation's own fan-off as a user manual override and starts an unwanted grace period.

The fix (Issue #206) expands the guard at both the pause-path and normal-path detection sites to `_hvac_command_pending OR fan_owner.command_pending OR _temp_command_pending`. If **any** of the three flags is `True`, the state change is treated as automation-issued and suppressed.

**`manual_changes.is_recent_hvac_command()`** is a secondary guard that inspects `_hvac_command_time` (stamped by every CA mode and setpoint write) to catch race conditions where the HVAC flag was already cleared before the listener fired. The window depends on the path: **3 s** (the default) for the mode-change override paths (pause path, mode-to-mode supersession, main path), and **30 s** for the setpoint path (with `manual_changes.is_recent_temp_command(30)`) and the thermostat `fan_mode` path. An occupant change inside the window is indistinguishable from CA's echo and is not detected (see [§11 Just after the window](#startup-coalescing-window--occupant-changes-are-not-supported-owner-decision-issue-1235)).

<a id="_is_expected_confirmation-issue-269-bug-a"></a>
**`_is_expected_confirmation` (Issue #269 Bug A):** A third suppression layer for the `fan_mode` attribute-change path specifically. Cloud thermostats (e.g., Nest, Ecobee via cloud polling) sometimes echo a `fan_mode` attribute change as a delayed side-effect of an HVAC mode transition, arriving 30–120 seconds after the original command — outside the 30-second `manual_changes.is_recent_hvac_command(30)` window that the `fan_mode` path uses. When `_is_expected_confirmation` is `True`, the `fan_mode` change guard suppresses false override detection for up to 120 seconds after the last HVAC command.

**`fan.is_recent_command(threshold_seconds=30.0)` (Issue #239):** A fourth suppression layer for direct fan service calls. `climate.set_fan_mode` calls do not update `_hvac_command_time`, so `manual_changes.is_recent_hvac_command()` never fires for fan-mode echoes. This guard reads `fan_owner.command_time` (set at the start of `fan_owner.activate()` and `fan_owner.deactivate()`) and suppresses false overrides within 30 seconds of any fan command.

| Guard | Type | Applies to | Window | Purpose |
|---|---|---|---|---|
| `_hvac_command_pending OR fan_owner.command_pending OR _temp_command_pending` | Flag check (synchronous) | All command types | Until cleared | Primary: suppresses both paths during any automation-issued command |
| `manual_changes.is_recent_hvac_command()` | Timestamp check | HVAC mode changes: 3 s (default). Setpoint and thermostat `fan_mode` changes: 30 s | 3 s / 30 s | Secondary: catches races where the HVAC flag cleared before the HA event arrived |
| `_is_expected_confirmation` | Boolean flag | Fan_mode attribute changes from HVAC mode transitions | 120 s | Tertiary: suppresses delayed fan_mode echoes from HVAC mode changes on cloud thermostats |
| `fan.is_recent_command(threshold_seconds=30.0)` | Timestamp check | Fan mode changes (`climate.set_fan_mode`) | 30 s | Quaternary: suppresses fan echo races where `fan_owner.command_pending` cleared before the HA event arrived |
| `recognise_own_setpoint_echo()` (Issue #1232) | Context / value match against a bounded memory of CA's own setpoint writes | Thermostat setpoint changes (`temperature`, `target_temp_low`, `target_temp_high`) | 180 s | Late cloud echo of CA's own setpoint write; added to the setpoint path alongside, not replacing, the 30 s guards |
| `recognise_own_setpoint_echo()` late rule (Issue #1862) | Value match against CA's latest write to the thermostat, while it is the first change reported since | Same | none (ended by the first change, a newer write, a failed write) | Echo of a throttled cloud thermostat (ecobee: ~4 min); ends an open `setpoint_rejected` episode |

#### Setpoint echo recognition by value (Issue #1232)

The person at home must not get a false "manual override" and a 1 h automation pause from Climate Advisor's own late setpoint echo (cloud thermostats report 30-120 s after the write, past the 30 s guards), and a real occupant change must still be caught. Full rule table, memory lifecycle, rounding and aliasing: [grace-periods-spec.md](grace-periods-spec.md#setpoint-echo-recognition-by-value-issue-1232).

- Mode writes (Issue #1246): `_record_commanded_mode` also appends `OwnModeWrite(mode, written_at)` to `AutomationEngine._own_mode_writes` (pruned by the shared, now generic, `prune_own_writes`; same window and cap; not persisted). `coordinator._async_thermostat_changed` asks `recognise_own_mode_echo()` (pure `decide_mode_echo`: membership in the recent writes, not equality with the last one; consumes the match and the older writes it superseded) and folds the answer into `_is_expected_confirmation`, so a door-close or post-fan restore followed by a comfort-family flip does not turn the late first mode report into a false manual override. `_last_commanded_hvac_mode` keeps its last-mode meaning for every other reader. Rule table: [grace-periods-spec.md](grace-periods-spec.md#setpoint-echo-recognition-by-value-issue-1232).
- Setpoint hold (Issue #1397): a change within `SETPOINT_HOLD_TOLERANCE_F` (0.5 F, 0.28 C) of the setpoint CA holds for the thermostat (`_held_own_setpoints`, armed when the thermostat has shown CA's write, dropped on the next send and when a change is counted as the occupant's) is not an override; `values_match(hold_tolerance=)` lets the echo memory match such a report. Rule table: [grace-periods-spec.md](grace-periods-spec.md#setpoint-hold-tolerance-issue-1397).
- Constants (`const.py`): `OWN_WRITE_ECHO_WINDOW_S = 180.0`, `SETPOINT_ECHO_MEMORY_MAX = 16`, `SETPOINT_ECHO_DEFAULT_STEP_C = 0.5`, `SETPOINT_ECHO_DEFAULT_STEP_F = 1.0`, `SETPOINT_HOLD_TOLERANCE_F = 0.5`.
- Pure module `own_write_echo.py`: `OwnSetpointWrite`, `OwnModeWrite`, `decide_setpoint_echo()`, `decide_mode_echo()`, `values_match()`, `holds_own_setpoint()`, `hold_tolerance()`, `resolve_step()`, `prune_own_writes()` and `context_id_matches()`; the last is also the predicate `AutomationEngine.command_context_matches()` (the #482/#561 fan check, and the climate kind) uses, so there is one Context comparison.
- Engine: `_own_setpoint_writes` (transient), `_remember_own_setpoint_write()` (called from `_call_service_with_context` for `climate.set_temperature`), `_settle_own_setpoint_write()` (restart the window when the call returns; forget a failed/rejected write), `recognise_own_setpoint_echo()` (decide, consume, INFO-log `Setpoint change recognised as Climate Advisor's own write echoing back`).
- Coordinator: one site, computed ahead of `setpoint_candidate` and added to its conjunction; `is True` keeps MagicMock-stubbed engines inert.
- Occupant who sets the SAME value CA just wrote (no distinguishing Context) is read as the echo; a Context with a `user_id` is never an echo by value. HA keeps a service call's Context on the entity's state writes for only 5 s (`CONTEXT_RECENT_TIME_SECONDS`), so a cloud echo 30-120 s late carries a fresh Context (no parent, no user): late echoes are recognised by value alone, and a signed-in person's change reported that late is not protected by the `user_id` rule.
- Superseded writes (owner decision 2026-11-02, D3): when an echo is recognised, `decide_setpoint_echo` also returns `superseded` -- the remembered writes of the same entity and recorded attribute sent before the newest write the echo answers (memory/send order) -- and the engine forgets them. An occupant dialling back to a superseded CA value is caught; an older echo arriving after a newer one is then judged as the occupant (accepted). Other attributes are not pruned.
- Mode echoes need no equivalent: already recognised by value against `_last_commanded_hvac_mode` (known gap: two mode writes in flight).
- Late echo after the window (Issue #1862): `_unanswered_own_setpoints[entity]` holds the writes of CA's latest `set_temperature` call to that thermostat (set in `_remember_own_setpoint_write`, dropped for a failed write in `_settle_own_setpoint_write`); `recognise_own_setpoint_echo` asks `decide_late_setpoint_echo` when the windowed rule does not recognise a change, then keeps only what `unanswered_after_change` leaves (nothing after an unrecognised change). A recognised echo of the write whose read-back logged `setpoint_rejected` (`_setpoint_rejected_seq`) calls `_end_setpoint_rejection_on_echo` (cancel `_setpoint_retry_cancel`, streak 0). `coordinator.sources._async_other_changed` asks the same method with `entity_id=` for a zone's second thermostat, and `SourceRouter.is_late_own_echo` for its modes. Rule table: [grace-periods-spec.md](grace-periods-spec.md#late-echo-after-the-window-issue-1862).

#### `_set_hvac_mode("off")` fan_command_time Guard (Issue #277 Bug A1)

`_set_hvac_mode("off")` includes an internal `set_fan_mode(auto)` assertion that resets the thermostat's fan mode as part of switching HVAC off. This fan-mode call produces a delayed echo on cloud thermostats — the same class of echo suppressed by `fan.is_recent_command()` elsewhere.

Before Issue #277, this path did not set `fan_owner.command_time`, so the echo arrived outside the 30-second `fan.is_recent_command()` window and was misdetected as a user manual fan override, triggering an unwanted grace period.

**Fix:** `_set_hvac_mode("off")` now sets `fan_owner.command_time = dt_util.now()` immediately before the `set_fan_mode(auto)` service call. This stamps the command time into the same timestamp the Quaternary guard reads, extending echo suppression to 30 seconds from the HVAC-off command.

**Why here (not in `fan_owner.activate`/`fan_owner.deactivate`):** The `set_fan_mode(auto)` inside `_set_hvac_mode("off")` is not a fan activation/deactivation — it is a cleanup step bundled with the HVAC-mode command. It is therefore not routed through `fan_owner.activate()` or `fan_owner.deactivate()`, and those helpers' existing `fan_owner.command_time` stamps do not cover it.

**Occupant's blower is left running (Issue #1180).** The assertion is skipped while `fan_owner.occupant_blower_override_active()` (`fan_owner.override_active and fan_owner.override_is_hvac_fan`) is true: when the occupant has set the thermostat blower to On for circulation, Climate Advisor turning heating/cooling off for its own reasons (door/window pause, mild-day switch-off) leaves the blower running. A whole-house-fan press replaces the blower record (Issue #1133), so HVAC suppression for it still resets the thermostat blower. The blower returns to Auto through the existing end paths (the occupant sets Auto; the override clears and `fan_owner.deactivate()` or the next CA switch-off resets it). The skip logs at INFO (`Fan auto-assert skipped with hvac_mode=off: occupant thermostat-blower override active ...`). Known gap: after an HA restart the re-armed override is recorded as a whole-house-fan override (Issue #1170), so this skip does not apply until #1170 is fixed.

#### Setpoint/Fan Override Mutual Exclusion (Issue #277 Bug B)

A single thermostat event can carry both a setpoint attribute change and a `fan_mode` attribute change simultaneously. Before Issue #277, both Block 2 (setpoint-override detection) and Block 3 (fan-mode override detection) in `_async_thermostat_changed()` evaluated independently — a single physical user action could trigger two simultaneous overrides (setpoint + fan), each starting its own grace timer.

**Fix:** A local boolean `setpoint_override` is initialized to `False` at the start of the function, before Block 2. If Block 2 fires (a setpoint override is detected and recorded), it sets `setpoint_override = True`. Block 3's fan-override condition is guarded by `and not setpoint_override`:

```python
setpoint_override = False  # initialized before Block 2

# Block 2 — setpoint detection
if <setpoint changed by user>:
    handle_manual_override(...)
    setpoint_override = True

# Block 3 — fan_mode detection
if <fan_mode changed> and not setpoint_override:
    fan_owner.handle_fan_manual_override(...)
```

**Invariant:** one thermostat event → at most one override type recorded. If a setpoint change and a fan_mode change arrive in the same event, only the setpoint override fires; the fan_mode change is treated as a correlated side-effect, not a separate user action.

#### Fan Override Detection Diagnostic Logging (Issue #277 Bug H)

When `fan_owner.handle_fan_manual_override()` fires from `_async_thermostat_changed()`, the INFO-level log line now includes the following fields to make false-positive investigations self-contained without requiring a debug log level:

| Field | Meaning |
|---|---|
| `old_fan_mode` | The thermostat's `fan_mode` attribute before the change |
| `new_fan_mode` | The thermostat's `fan_mode` attribute after the change |
| `fan_cmd` age (seconds) | `(now − fan_owner.command_time).total_seconds()` — time since the last fan command; `None` if `fan_owner.command_time` is unset |
| `hvac_cmd` age (seconds) | `(now − _hvac_command_time).total_seconds()` — time since the last HVAC command; `None` if unset |
| `expected_confirmation` | Current value of `_is_expected_confirmation` at the moment the override is recorded |

These values make it possible to determine, from the log alone, whether the override was a real user action or a delayed echo that arrived just outside a suppression window.

#### Mode Override Detection — `_last_commanded_hvac_mode` (Issue #269 Bug C)

The normal-path override detection in `_async_thermostat_changed()` compares the thermostat's reported `hvac_mode` against the expected mode. Prior to Issue #269, that comparison was always against `classification.hvac_mode`. For dual-setpoint thermostats, CA commands `heat_cool` mode (§6e), but `classification.hvac_mode` may be `"cool"` or `"heat"`. A user switching from `heat_cool` back to `cool` would evaluate as `"cool" != "cool"` = `False` and go undetected.

The fix replaces the comparison target with `ae._last_commanded_hvac_mode or classification.hvac_mode`:
- When CA has issued a mode command, `_last_commanded_hvac_mode` holds the actual mode sent to the thermostat (e.g., `"heat_cool"`).
- If no command has been issued in this session, it falls back to `classification.hvac_mode`.

This ensures mode overrides are correctly detected regardless of whether the thermostat is single- or dual-setpoint capable.

**Confirming an "off" (Issue #1159).** Detection can fire on an Off whose value equals the classification label `off` (mild/warm days; CA does not write Off on those days since #249, it arms the band). At confirmation expiry `decide_override_confirm_path()` therefore always treats an occupant `off` as a real, divergent change (PATH A, manual grace, notice), and `decide_override_matches_decision()` never adopts an `off` override as matching: an occupant Off is always a manual change. See `grace-periods-spec.md` § State Machine.

**Confirmation expiry honours the commanded mode (Issue #1209).** `decide_override_confirm_path(setpoint_override, current_mode, classification_mode, commanded_mode)`: setpoint/pause origin -> CONFIRM; unavailable/unknown -> DISCARD; `current_mode == commanded_mode` and `current_mode != "off"` (CA's `_last_commanded_hvac_mode`, read live at expiry; None = never commanded) -> DISCARD; `current_mode != classification_mode` -> CONFIRM; `current_mode == "off"` (label `off`) -> CONFIRM (#1159); else DISCARD. Detection and expiry share the commanded-mode-first definition (`ca_expected_mode()`); only expiry's commanded input excludes the label fallback, so a label `off` never makes an occupant's Off look commanded, and the commanded match never applies to `off` at all: CA's own last command is often Off (nat-vent exit Off-hold, door/window pause) and the occupant reaches Off again from their own heat/cool inside that pause (#1159). Same argument is on `OverrideGraceFsmInputs.commanded_mode`, so the engine closure and both FSM expiry branches cannot disagree. See `grace-periods-spec.md` § State Machine.

#### Dual Setpoint Override Detection — `heat_cool` Mode (Issue #269 Bug D)

Setpoint override detection reads the thermostat's temperature attributes to determine whether the user has manually changed a setpoint. When the thermostat is in `heat_cool` mode, `temperature` (the single-setpoint attribute) is `None` — only `target_temp_low` and `target_temp_high` are populated.

The fix gates attribute selection on the current thermostat mode:

| Thermostat mode | Attribute read for setpoint check |
|---|---|
| `heat_cool` | `target_temp_low` and `target_temp_high` |
| `heat`, `cool`, `off`, other | `temperature` (single-setpoint attribute) |

The grace-period trigger in the same block also now compares against `ae._last_commanded_hvac_mode` rather than `classification.hvac_mode`, consistent with the Bug C fix above.

#### `hvac_mode` in Coordinator Data (Issue #269 Bug B)

`hvac_mode` — the thermostat's current operating mode string (`"heat_cool"`, `"cool"`, `"heat"`, `"off"`) — is now included in the coordinator's data dict returned by `_async_update_data()`. `watch.detect_incidents()` reads it from `coordinator.data` to populate incident records with the actual thermostat mode at detection time, rather than deriving it indirectly from other attributes.

**Test coverage:** `tests/test_override_automation_boundary.py` — compound guard invariant.

Fan override is **separate** from HVAC override. The two override states are tracked independently and do not interfere with each other. Fan override uses the same grace period duration as manual HVAC override (`DEFAULT_MANUAL_GRACE_SECONDS`), but the timers run independently.

Fan override **bookkeeping** is cleared at transition points where the integration takes deliberate control of the fan (bedtime, morning wakeup — see Section 9c) — but the *fan itself* is only deactivated when the user wasn't actively overriding it and nat-vent/WHF doesn't currently own HVAC (Issue #498).

### 9c. Fan Behavior at Transitions (updated Issue #498)

| Transition | Fan action | Override bookkeeping cleared? |
|---|---|---|
| Bedtime | `fan_owner.deactivate()` called **only if** the fan wasn't being actively overridden and nat-vent/WHF doesn't currently own HVAC (`decide_scheduled_band_gate()` != `DEFER_NAT_VENT`); economizer also deactivated in that case | Yes — `fan_owner.override_active` reset to `False` regardless (via `clear_manual_override()` → `fan_owner.clear_fan_override()`) |
| Morning wakeup | `fan_owner.deactivate()` called under the same condition as bedtime — this guard was **missing entirely** before Issue #498 (the reported 06:30 production bug: wake-up unconditionally killed a manually-overridden whole-house fan and armed AC) | Yes — same as bedtime |

At bedtime, the fan and economizer are shut down before the bedtime setpoints are applied — but only when there is no active nat-vent/WHF session and no active fan override to respect (Issue #498 deleted bedtime's own bespoke outdoor-vs-sleep_cool comparison; it now just defers to the shared gate). At morning wakeup, the same logic applies before comfort temperatures are restored.

**Capture-before-clear hazard (Issue #498):** both handlers must snapshot `fan_owner.override_active` into a local variable *before* calling `clear_manual_override()` — that call unconditionally clears the flag as a side effect via `fan_owner.clear_fan_override()`, so reading the live attribute afterward would always see it already cleared, silently defeating the override guard regardless of whether the code checks it correctly. See `docs/grace-periods-spec.md#shared-scheduled-band-gate-issue-498` for the full mechanism.

Clearing the override bookkeeping flag at these transitions means the integration will not skip fan activation during the next economizer cycle just because the user had manually adjusted the fan during the previous day — this bookkeeping reset is independent of whether the fan itself was touched during this same transition.

### 9c-i. Fan-ON and Fan-OFF Decision Table (Issue #359)

This table enumerates the six key fan lifecycle scenarios, including the new `fan_owner.on_fan_turned_off()` handler and `fan_cancel` event type introduced in Issue #359.

| Scenario | Trigger | CA decision | Flags / state change | Event emitted | Test ref |
|---|---|---|---|---|---|
| Fan-ON + nat-vent eligible | User turns fan on; `outdoor < indoor`, sensors open, gate passes | Adopt as nat-vent — do NOT set override | `fan_owner.active = True`, `natural_vent.active = True`, `fan_owner.override_active` stays `False` | `fan_activated` (nat-vent adoption) | `test_fan_control.py` |
| Fan-ON + nat-vent ineligible | User turns fan on; conditions gate does not pass | Manual override — start grace timer. **Issue #495:** for `FAN_MODE_WHOLE_HOUSE`/`BOTH`, also suppresses HVAC (`fan_owner.suppress_hvac()`) — previously only the CA-initiated (`fan_owner.activate()`) path did this, leaving the AC armed for the life of a manual/remote override | `fan_owner.override_active = True`, `fan_owner.override_time = now()`; `fan_owner.pre_fan_hvac_mode` captured + `set_hvac_mode("off")` for WHF/BOTH | `fan_manual_override` | `test_fan_control.py`, `test_whole_house_fan_hvac_suppression.py::TestManualWhfOnSuppressesHvac` |
| Fan-OFF (user) | User physically turns the fan off (fan_mode → auto) | `fan_owner.on_fan_turned_off()`: clear fan flags, start fan-off grace — **no** `fan_owner.override_active` set. **Issue #495:** if a WHF suppression session was active (`fan_owner.pre_fan_hvac_mode is not None`, from either the nat-vent-adopted OR the manual-override case above), release it and reclassify (`fan_owner.release_hvac_and_reclassify()`) rather than leaving HVAC suppressed indefinitely | `fan_owner.active = False`, `natural_vent.active = False`, `fan_owner.override_active = False`; fan-off grace timer starts (always, Issue #1205: the only no-hold fan-off is the RF-timer settle window) and the hold deadline `fan_owner.off_hold_until` is set to its end -- the hold then runs to that deadline whatever the occupant does to the thermostat (a later override replaces the grace, not the hold); it ends early only on the occupant's fan-on, a dashboard cancel that targets the fan-off pause, or a WHF safety stop (ending a thermostat override, adopted or cancelled, never ends it; the fan card's cancel ends it whichever grace is running and leaves a thermostat change alone); the occupant's fan run likewise keeps its own deadline `fan_owner.override_until` past a thermostat override's grace (Issue #1205 F3), including across a thermostat mode-to-mode change (coordinator Fix D passes `clear_fan=False`; the WHF safety mutex handles Rule 2); `fan_owner.pre_fan_hvac_mode` released if set | `fan_cancel` | `test_fan_cancel.py`, `test_whole_house_fan_hvac_suppression.py::TestManualWhfOffReleasesAndReclassifies` |
| Fan-OFF closing a marked run (Issue #829/#1205) | Occupant turns off a run whose `fan_owner.on_since` equals `fan_owner.fan_manual_origin_run` (the run a grace-expiry reactivation, an expired default-duration override or a post-grace adopt handed to CA) | Consume matched: **label only; hold always starts.** Exactly the ordinary occupant-off path: `fan_owner._clear_fan_flags_and_start_grace()` (flags cleared, nat-vent session ended, fan-off grace started), `fan_owner.release_hvac_and_reclassify()`. Only the wording differs (owner decision 2026-11-01: CA always knows how a run should end, so an off it did not command is a person) | Marker, run, kind cleared (one-shot); fan-off grace timer starts | `fan_cancel` (`trigger=manual_origin_carryforward`, `manual_origin_kind` takeover/restart, `manual_origin_started`) | `test_stale_fan_marker_1205.py::test_829_*`, `test_a1_a2_*`, `tests_ha/test_stale_fan_marker_1205.py` |
| Fan-OFF with a stale marker (Issue #1205) | Occupant turns off a run whose `fan_owner.on_since` differs from `fan_owner.fan_manual_origin_run` (CA stopped the marked run itself, or it never ran), or the marker has no run identity | Discard stale (INFO: `reason`, `armed_run`, `current_run`): **label only; hold always starts** (same path as above, plain wording) | Marker, run, kind cleared | `fan_cancel` (`trigger=fan_off`) | `test_stale_fan_marker_1205.py::test_r1_*`, `test_r2_*`, `test_run_mismatch_at_the_off_logs_a_stale_discard` |
| Grace-expiry reactivation deferred by the 300 s floor (Issue #1205 A3) | `_re_pause_for_open_sensor()` gets RATE_LIMITED with an "activate" deferral recorded | Raise the pending fact `fan_owner._fan_manual_origin_pending`; **no marker** (no run exists). Promoted to the run-bound marker inside `fan_owner.activate()` on a successful start that applies that recorded deferral (same `applies_at`, no other start counted since), whichever caller retried it (paused-reactivation helper, or the idle-open re-evaluation when HVAC was already off); discarded (INFO) when the door/window pause genuinely ends (also drops the abandoned `_fan_rate_limited_*` record; `_holding_door_pause()` save/restore is not an end), another start or the occupant's fan action intervenes. **Label only; hold always starts:** the pending fact and marker only choose the wording ("restarted after your grace ended") of the occupant's later off | `fan_owner._fan_manual_origin_pending` set/cleared; marker armed only on promotion | _(none)_ | `test_stale_fan_marker_1205.py::test_829_deferred_*`, `test_abandoned_deferral_*`, `test_another_start_while_deferred_*` |
| Fan-OFF + ecobee setpoint echo | Ecobee or cloud thermostat echoes setpoint change within 5 s of fan-off | Setpoint suppressed; re-assertion fires after 5 s delay | `_setpoint_reassert_pending = True`; scheduled callback re-applies commanded setpoint | _(none — suppression is silent)_ | `test_fan_cancel.py` |
| Post-grace reconciliation | Fan-off grace period expires | `fan_owner.reconcile()` called; re-evaluate physical state | Adopt fan as nat-vent (eligible) or confirm fan is off (ineligible) | `fan_activated` or _(no event if off)_ | `test_fan_cancel.py`, `test_fan_cancel.py::TestFanCancelCoordinator::test_post_grace_reconcile_whf_archetype_uses_physical_state_not_thermostat_gate` |
| Periodic backstop (`_async_update_data()`) | 30-min coordinator poll fires while fan is `"running (untracked)"` and no override or grace active | Same reconciliation path — adopt-on or turn-off | `fan_owner.active` and `natural_vent.active` updated accordingly | `fan_activated` or `fan_deactivated` | `test_fan_cancel.py` |
| Fan-ON ignored by the command entity (read-back, Issue #1050) | WHF/BOTH fan CA turned on; `fan_state_feedback` off (default); the command entity still reads `off` with `last_changed` older than CA's toggle command, on 2 consecutive 5-min backstop ticks | First time: release the AC and retry once, **no grace period** (a grace would block the nat-vent re-fire that is the retry). Second time: normal correction with grace + one warning episode. `assumed_state`, unavailable and manual/RF-remote sessions are left alone | `fan_owner.active = False`; `fan_owner._fan_readback_attempts` 0 -> 1 -> 2; episode via `next_fallback_episode("fan_command_ignored")` | `fan_cancel` with `trigger=physical_drift_correction`, `readback=True`, `retry=True/False` | `test_fan_command_readback.py` |

**Issue #510 fixes to the two rows above:** the post-grace row's `fan_owner.reconcile()` call was previously gated by an outer condition computed from the thermostat's own `fan_mode`/`hvac_action` attributes, unconditionally — a permanent no-op for WHF-only installs (fan physically separate from the thermostat), now fixed to use the same archetype-aware helper the inner call already used. The periodic-backstop row's `"running (untracked)"` trigger condition now also fires for a stale `natural_vent.active` flag disagreeing with confirmed-running physical state, not just the fully-untracked case — see §9e-F.

**Issue #571:** the periodic-backstop row's trigger condition no longer fires in the few seconds right after CA's own fan-off command (nat-vent exit or otherwise) — see §9e-G.

**Key semantic distinction for fan-off grace vs fan-manual-override grace:**
The `fan_off` grace (started by `fan_owner.on_fan_turned_off()`) gates nat-vent **re-activation** — CA backs off from immediately restarting the fan the user just stopped. The `fan_manual_override` grace (started when the user turns a fan on) gates CA **interference** with a fan the user is actively running. The two grace types have inverted blocking semantics. See `docs/grace-periods-spec.md` for the full grace period state machine.

### 9c-ii. WHF Feedback Mode (Issue #361)

`fan_state_feedback` (bool, default `False`) applies **only to the whole house fan** (`fan_entity`).
It has no effect when `fan_mode=hvac_fan` — the HVAC fan is controlled via the thermostat's own
`fan_mode` attribute; there is no separate entity to observe. The Activity Record warning banner and
AI context note only appear when `fan_mode` is `whole_house_fan` or `both` AND `fan_entity` is set.

`fan_state_feedback` controls whether CA reads physical WHF motor state or operates in command-only mode.

| fan_state_feedback | fan_owner.active (CA wants ON) | grace active | Action |
|---|---|---|---|
| True | True | No | Read physical state via `fan.physical_state()`; command ON if off |
| True | False | No | Read physical state; command OFF if unexpectedly on |
| False | True | No | Command ON idempotently (skip state read); update `fan._last_commanded` |
| False | False | No | Command OFF idempotently (skip state read); update `fan._last_commanded` |
| False | True | Yes | No command — grace gates re-activation even without feedback |
| False | False | Yes | No command — grace prevents turn-on |

**Idempotency**: Commands are only re-issued when `fan_owner.active` (desired) diverges from
`fan._last_commanded` (last issued command). This prevents command churn on every 30-min cycle.

**Override detection**: `fan.async_entity_changed()` is suppressed when `fan_state_feedback=False`
(it only fires on CA's own command echo, not on physical user overrides). Wall-switch overrides are
undetectable without a state sensor.

**`fan.status()`** reads thermostat climate entity attributes (HVAC fan) — NOT the WHF entity.
WHF operational status is tracked separately via coordinator data fields:
- `whf_mode`: `"command-only"` | `"state-feedback"` | `"disabled"`
- `whf_last_commanded`: `"on"` | `"off"` | `None`
- `whf_desired`: `True` | `False` | `None`

**Auto-flip**: When `fan_state_entity` is configured in the options flow, `fan_state_feedback`
is auto-suggested as `True` (user can override).

### 9d. Fan Status Sensor Values

The `sensor.climate_advisor_fan_status` entity exposes one of eight state strings:

_(Entity ids depend on the zone title and install language; the unique id is `<entry_id>_fan_status`. See [09-DEBUGGING-GUIDE.md](09-DEBUGGING-GUIDE.md#1-ha-sensor-entities-recommended-first).)_

| Sensor state | Meaning |
|---|---|
| `disabled` | Fan control is not configured (`fan_mode = disabled`) |
| `inactive` | Fan is off; integration is in control |
| `active` | Fan is on; integration activated it (nat-vent or economizer); physical state confirmed for WHF |
| `active (unconfirmed)` | CA flag `fan_owner.active=True` but WHF physical state reads off — a stale flag left over after a manual stop. Logged at `WARNING` (Issue #374). `fan_owner._reconcile_physical_drift()` (the 5-min backstop) self-corrects the underlying `fan_owner.active` flag within 2 ticks (~10 min, Issue #423); since Issue #510 the *displayed* value resolves faster than that — it is only shown within the transient ~30s post-command window (`fan.is_recent_command()`), and returns `"inactive"` directly past that window regardless of whether the backstop has ticked yet (ground truth wins). |
| `running (manual override)` | Fan is physically on under manual override. Two sub-cases: (a) `fan_owner.active=True` (CA-owned flag set) — CA has a record of activating it; (b) `fan_owner.active=False` but physical state is on — user-owned run, CA recorded the override but did not adopt it as nat-vent. Both sub-cases report the same sensor value. *(Issue #365)* |
| `running (thermostat)` | The thermostat's own schedule blower is running (`hvac_action=fan`, `fan_mode` attribute `auto`/`off`/empty) and CA did not command it (Issues #1103/#1104). Shown instead of `running (untracked)`; the story is told by the `fan_observed_started`/`fan_observed_stopped` events, not an anomaly warning. A fan whose `fan_mode` attribute reads `on` with no CA command is still `running (untracked)`. |
| `running (fireplace)` | Climate Advisor's fireplace circulation runs the thermostat's blower (`fan_mode` on) to spread a burning fireplace's heat (Issue #1545). Never shown while the zone's `fireplace_blower_circulation` is off (Issue #1882). Its own ownership (`FireplaceSession.blower_on`, mirrored as `AutomationEngine._fireplace_circulating`), separate from ventilation: the untracked-fan reconcile and the 30-minute backstop leave it alone. |
| `off (manual override)` | `fan_owner.override_active=True` and `fan_owner.active=False` and physical state is off (or fan_mode is not WHF/BOTH). Override still in effect but the fan has been turned off before grace expired. *(Issue #365)* |
| `running (untracked)` | Fan is physically running but `fan_owner.active=False`. Detection path depends on fan mode: **HVAC/Both** — thermostat reports `fan_mode=on` or `hvac_action=fan`; **WHF/Both** — `fan.physical_state()` reads `fan_state_entity` (Type 2) or `fan_entity` (Type 1). Typical after HA restart or user-initiated run from thermostat/wall switch. Returns `"inactive"` instead when `fan_state_feedback=False` (command-only mode, no physical feedback sensor), or when the physical signal simply hasn't caught up yet to CA's own very-recent off-command (`fan.is_recent_command(threshold_seconds=30.0)` — Issue #571, §9e-G). *(WHF fallback added Issue #363.)* |

The sensor also exposes these attributes:
- `fan_runtime_minutes` — minutes since the integration last activated the fan (0.0 when inactive or in override)
- `fan_override_since` — ISO timestamp of when the manual override was detected (`null` when no override is active)
- `fan_running` — boolean; `true` when the fan is physically running regardless of who controls it

**HVAC-off + fan-on (fan-only circulation):** When the economizer enters the maintain phase, HVAC mode is set to `off` but `climate.set_fan_mode: on` is called separately. This is the intended "fan-only circulation" mode — most thermostats support running the fan for air circulation independently of heating or cooling. A `DEBUG`-level log entry is emitted whenever the integration activates the HVAC fan while the thermostat reports `hvac_mode = off`.

**`running (untracked)` after Issues #327 and #347:** `"running (untracked)"` is expected only as a brief transient in two cases: (1) between HA startup and the completion of `_do_startup_coalesce`; (2) between when the thermostat reports `hvac_action="fan"` mid-session and when `_async_thermostat_changed` calls `fan_owner.reconcile` to resolve it. In both cases any fan still running is either adopted as CA nat-vent or turned off — there is no persistent untracked limbo. A `"running (untracked)"` state that persists beyond these moments signals a coordinator setup failure (case 1) or a code-path regression (case 2). See `Fan reconcile:` log lines.

### 9e. Thermostatic Fan Loop and Startup Reconciliation (Issue #327)

#### The Principle: a Running Fan Always Has an Owner

Prior to Issue #327, four code paths could leave a fan running indefinitely with no CA owner and no shutdown mechanism:

1. `fan.status()` returned `"running (untracked)"` but no code path acted on it — the string was used only to suppress unrelated warnings.
2. Every shutdown path was gated on ownership (`fan_owner.deactivate()` requires `fan_owner.active=True`; nat-vent exit requires `natural_vent.active=True`), so an unowned fan could never be turned off.
3. `restore_state()` on restart preserved `fan_owner.override_active=True` without rescheduling the grace-period expiry timer, leaving the override permanent and both `fan_owner.activate()` and `fan_owner.deactivate()` permanently skipped.
4. The only fast-loop temperature check ran on nat-vent only; the outdoor sensor had no state listener, so an outdoor temperature rise was invisible until the next 30-minute coordinator poll.

The occupant experienced this as: a fan running through the night while outdoor air was warmer than indoor — actively heating the house — with no automatic correction.

**Issue #327 enforces the invariant:** while the fan feature is enabled, a running fan is always one of:
- **CA nat-vent** — activated by `fan_owner.activate()`, held by the fast thermostatic loop (§9e below), exits the loop on `outdoor ≥ indoor`, comfort floor, or target reached.
- **Timed manual override** — detected by `fan.async_entity_changed()` or `_async_thermostat_changed()`, reclaimed when the grace timer expires **or** on the next HA restart.
- **Off** — the default state when neither condition holds.

There is no fourth state. Any post-coalesce `fan_mode="on"` or fan-entity change that CA did not command is detected as a manual override (§9b) → timed, not indefinite. A post-coalesce `hvac_action="fan"` (thermostat-autonomous fan-on between AC cycles) is reconciled by `fan_owner.reconcile` via the post-startup detection path (Issue #347) → adopt-on or turn-off, never indefinite limbo.

"Post-coalesce" is enforced by `_suppress_during_startup_coalescing()` (Issue #491), a
single shared guard called from `_async_thermostat_changed()`, `fan.async_entity_changed()`,
and `fan_remote.async_remote_changed()` — every listener capable of detecting a manual override
bails out while `_startup_coalesce_active` is True. Before #491, the two fan listeners had
no such guard, so a device re-announcing its last retained state during HA's restart/
reconnect sequence (confirmed for the QuietCool RF remote's `event.*` entity) could be
misread as a fresh manual override within the coalescing window, contradicting this
section's claim. Verify this claim against `_suppress_during_startup_coalescing()`'s call
sites directly if it is ever suspected of drifting again.

#### A. Restart = Clean Fan Slate

`restore_state()` now clears `fan_owner.override_active` and `fan_owner.override_time` on restart, matching the clean-slate treatment of HVAC override/grace state (§11). Fan ownership is fully reconsidered by the coalesce reconciliation step rather than reconstructed from stale persisted flags.

`fan_owner.active` and `fan_owner.pre_fan_hvac_mode` are still preserved as hints for reconciliation, but their values do not gate any action — the reconcile step re-derives the correct decision from the live thermostat state.

#### B. Startup Coalesce: `fan_owner.reconcile`

After the existing nat-vent / `apply_classification` logic in `_do_startup_coalesce`, a dedicated fan reconciliation step reads a "physical fan running?" ground-truth signal and decides:

**Issue #423 — the ground-truth signal is now archetype-aware, not always the thermostat's attributes.** Prior to Issue #423, all 4 callers of `fan_owner.reconcile()` (this startup-coalesce path, the 30-min periodic backstop, the Issue #347 one-shot runtime trigger, and the post-grace-expiry reconcile) derived "is a fan running" purely from the thermostat's own `fan_mode`/`hvac_action` attributes — correct for `FAN_MODE_HVAC` (the thermostat's own blower IS the fan) but wrong for `FAN_MODE_WHOLE_HOUSE` (a physically separate switch/relay). A thermostat-internal fan-schedule blip (unrelated to the configured WHF entity) could cause reconcile to "adopt" a whole-house-fan session that was never physically turned on, permanently wedging `fan_owner.active=True` with no physical entity state ever changing to trigger the normal `fan.async_entity_changed()` self-correction — a real production incident (a WHF stayed adopted-but-off for 3.5+ hours overnight while the dashboard showed `"active (unconfirmed)"`).

All 4 callers now derive this signal via `coordinator.fan.running_for_reconcile(fan_mode_attr, hvac_action_attr)`: `FAN_MODE_HVAC` still trusts the thermostat's attributes; `FAN_MODE_WHOLE_HOUSE` uses `fan.physical_state()` (the real configured WHF entity) when `fan_state_feedback` is enabled, falling back to the thermostat signal only in command-only mode (no independent ground truth exists there). `FAN_MODE_BOTH` ORs both signals — a strict superset of the prior (wrong) behavior, not a true per-device model; representing "WHF off, HVAC blower on" independently is a known, tracked gap (see the follow-up issue referenced at the end of this section).

| Physical fan running? | Nat-vent eligible? | Decision | Action |
|---|---|---|---|
| No (and no fan command in the last 30s) | — | **no-fan** | `fan_owner.active`/`fan_owner.on_since`/`natural_vent.active` cleared, then `fan_owner.deactivate(restore_hvac=not self._paused_by_door and not recent_hvac_session_ended, release_suppression=True)` is called to release any stranded WHF HVAC suppression (Issue #405, extended by Issue #618) |
| No, but a fan command was issued in the last 30s | — | **defer** (Issue #733) | No flags touched, no `fan_owner.deactivate()` call — the ground-truth read is stale/structurally-blind relative to a command CA itself just issued in this same pass; see below |
| Yes, but a fan command was issued in the last 30s | — (not evaluated) | **defer** (Issue #952) | No flags touched, no `fan_owner.deactivate()` call, no event emitted — the mirror of the #733 row above, for the opposite read direction; see below |
| Any | — (fan control disabled, `fan_mode = disabled`) | **not-applicable** (Issue #1103) | `fan_owner.active`/`fan_owner.on_since` cleared (nat-vent session flags untouched); a running blower is only recorded (`fan_observed_started`); a pending post-restore orphan release (`fan_orphan_released`) is performed once (observe-only: not sent, the pending release is dropped and the event carries `dry_run: True`, Issue #1108). Never adopted, never turned off, no grace |
| Yes, the thermostat's own schedule blower (`hvac_action=fan`, `fan_mode` attribute `auto`/`off`/empty, no CA record), `FAN_MODE_HVAC`/`BOTH`, not nat-vent eligible, no sensor open | — | **observe-only** (Issues #1103/#1104) | `fan_observed_started` once per start edge; no flag written, no `fan_owner.deactivate()`, no `natural_vent.exit_nat_vent()`, no grace; logged once at INFO (`decision=observe-only`) |
| Yes (and no fan command in the last 30s) | Yes (`outdoor < indoor`, gate passes, sensors open) | **adopt-on** | `fan_owner.active = True`, `natural_vent.active = True`; fast thermostatic loop started |
| Yes (and no fan command in the last 30s) | No, and archetype requires an open sensor (`FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`) | **turn-off** | `fan_owner.deactivate()` / fan `turn_off` + HVAC restore, then `natural_vent.exit_nat_vent()` + grace period (Issue #893/#984) |
| Yes (and no fan command in the last 30s) | No, archetype does not require an open sensor (`FAN_MODE_HVAC`), AND no monitored sensor is open (`any_sensor_open=False`) | **adopt-circulation** (Issue #984; since Issue #1103 only for an unowned fan that is *not* the thermostat's schedule blower, e.g. `fan_mode` attribute `on` with no CA record) | `fan_owner.active = True` (and `fan_owner.on_since` if unset); `natural_vent.active` left untouched, no `natural_vent.exit_nat_vent()`, no grace period; logged once at INFO (`decision="adopt-circulation"`) |

**Issue #893/#984 — the `turn-off` outcome above was archetype-blind, misreading every ordinary `FAN_MODE_HVAC` blower cycle as an aborted nat-vent session.** Before this fix, the not-eligible branch treated *any* physically-running, non-eligible fan as unwarranted regardless of archetype: it turned the fan off, called `natural_vent.exit_nat_vent()`, and started a grace period — narrating a phantom "natural ventilation ended" in the Activity Report on a system that never ran nat-vent at all. That premise only holds for `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`, whose only legitimate reason to run is a nat-vent session (it exchanges outdoor air, so it needs an open sensor to make sense). For `FAN_MODE_HVAC`, it's false: the HVAC blower can legitimately be running for reasons wholly unrelated to nat-vent eligibility — most commonly `fan_min_runtime_per_hour`'s own `min_runtime_cycle` scheduler, or the thermostat's own blower running alongside an active heat/cool cycle. The fix splits the not-eligible branch by archetype (`_fan_archetype_requires_open_sensor()` — the same grouping helper this section's `fan_owner.owns_hvac()` and the Fan Archetype Behavioral Contract's `hvac_fan_restrict_mode` guard already use, factored out of the pre-existing `automation.py:5094-5118` precedent, Issue #561/#134): `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH` keep the unchanged turn-off/exit/grace path; `FAN_MODE_HVAC` silently adopts the fan as CA-owned circulation instead — no exit event, no grace period, one INFO log line. This is the reconcile choke point structurally honoring the "stops when windows close? No" contract the Fan Archetype Behavioral Contract section already documented for `FAN_MODE_HVAC` (§9 above) — see that section for the full contract. **`FAN_MODE_BOTH` stays grouped with `FAN_MODE_WHOLE_HOUSE` here**, not with `FAN_MODE_HVAC`: its exhaust-fan half still requires an open sensor to justify running, so treating it like plain HVAC circulation would silently reintroduce an unwarranted-exhaust-fan false-negative on a BOTH config. **The silent-adopt exemption for `FAN_MODE_HVAC` applies only when `any_sensor_open=False`** — corrected after `test_production_harness.py`'s `issue_790_reconcile_startup_bypasses_lockout` scenario (a genuinely open window, `any_sensor_open=True`) caught the original archetype-only condition bypassing lockout enforcement for that case. When a monitored door/window sensor IS open, `FAN_MODE_HVAC` falls through to the exact same turn-off/`natural_vent.exit_nat_vent()`/grace-period path as `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`, because an open sensor means CA's door/window-pause handling needs to engage regardless of fan archetype — only genuinely ordinary circulation, with no window-related reason to intervene at all, gets the silent-adopt treatment. See `tools/simulations/pending/` for the new HVAC-archetype regression scenario (`fan_mode=hvac_fan`, `any_sensor_open=false`, asserting no `nat_vent_reconcile_exit` and no grace period).

**Issue #405 — the `no-fan` path is a second `fan_owner.pre_fan_hvac_mode` release point, not just a flag-clear.** A WHF nat-vent session can end via cycling-off (`natural_vent.nat_vent_temperature_check()` calling `fan_owner.deactivate(restore_hvac=False)` by design — see the `fan_owner.pre_fan_hvac_mode` row above), which intentionally leaves `fan_owner.pre_fan_hvac_mode` set so the session can resume. If the fan never reactivates and a later coalesce boundary observes it confirmed off, the `no-fan` branch must still release that suppression — otherwise `fan_owner.pre_fan_hvac_mode` stays stranded non-`None` forever and `fan_owner.owns_hvac()` permanently blocks every future HVAC write with no recovery path.

**Issue #618 — `release_suppression=True` closes a second stranding path #405 missed.** Before #618, this branch called `fan_owner.deactivate(restore_hvac=not self._paused_by_door)` with no `release_suppression` argument, which defaulted to tracking `restore_hvac`. When `_paused_by_door` was `True` at the moment this fired (a window still open), `restore_hvac=False` meant the old code *also* skipped clearing `fan_owner.pre_fan_hvac_mode` — silently reproducing the exact #405 stranding this branch exists to fix, just gated behind a door-pause instead of a restart. Passing `release_suppression=True` unconditionally here (independent of `restore_hvac`) means the snapshot is always released at this genuine session-end point — `thermostat_fan_running` is `False`, so ownership should never survive this call — while `restore_hvac` still correctly gates whether a mode gets *written* right now. The same call also gained `recent_hvac_session_ended`: `True` when this reconcile was triggered by a thermostat `hvac_action` transition directly out of `cooling`/`heating` into `fan` (the normal post-compressor blower phase), blocking the mode write so an active/just-finished cooling or heating session is never interrupted (the 2026-08-10 incident this issue traces to).

**Issue #790 — `adopt-on`'s eligibility gate now honors the reactivation lockout, and `turn-off` now arms it, for all 4 call sites.** Before this fix, `fan_owner._reconcile_locked()` hardcoded `paused_by_door=False` into the FSM inputs feeding the `adopt-on`/`turn-off` decision above (this section's own table), on the claim (`nat_vent_reactivation_lockout.py`'s docstring) that the function "runs at most once per restart/30-min backstop, structurally incapable of sub-minute repeats." That claim was false for 2 of the 4 real callers — the `thermostat_state_change` (Issue #347, this section) and post-grace-expiry sites are event-driven, not cadence-bound, and can fire sub-minute. The hardcoded `False` meant the reactivation lockout (§ armed by every `natural_vent.exit_nat_vent()` exit reason above `is_reactivation_locked_out()`) was structurally unreachable from this decision point, for any trigger. A symmetric gap existed on the `turn-off` branch's own `natural_vent.exit_nat_vent()` call, which never passed `set_outdoor_exit_time=True` — so a turn-off issued from this call site left no lockout timer for a subsequent trigger to check, even after the check-side fix. Both are fixed: the eligibility check now reads `self._paused_by_door`'s real value, and the `turn-off` branch now arms the lockout like every other exit reason. Safe uniformly across all 4 triggers — including the 2 cadence-bound ones (`ha_restart`, `backstop_30min`) — because `natural_vent.outdoor_exit_time` is never persisted across HA restarts (`state.py`), so the lockout can only fire when a real exit was armed earlier in the same running process. See `tools/simulations/pending/issue_790_reconcile_startup_bypasses_lockout.json` for the regression scenario.

The 5-minute startup coalesce window (`_startup_coalesce_active`) already suppresses override detection (coordinator's `_async_thermostat_changed` override guard), so the turn-off command is not misread as a user manual action.

**Issue #627 — the `backstop_30min` call site (below) was NOT covered by that suppression window, and that gap caused a real AC/whole-house-fan mutex violation.** `restore_state()`'s Issue #263/#327 clean-slate wipes `fan_owner.override_active` on every restart but correctly *preserves* `fan_owner.pre_fan_hvac_mode` — the flag `fan_owner.owns_hvac()` actually depends on to keep HVAC suppressed. The coordinator's periodic `backstop_30min` "untracked fan" reconcile (a separate call site from `_do_startup_coalesce`'s own `fan_owner.reconcile(trigger="ha_restart")`, described below) used *only* `fan_owner.override_active` as its gate — not `_startup_coalesce_active`, unlike every sibling override-detection check in `coordinator.py` (the same "Startup coalescing active — suppressing X detection" idiom quoted throughout this section). It fired on the very first `_async_update_data()` cycle after restart, before the 300s coalescing window had any chance to settle, using the exact flag clean-slate had just zeroed. On a live install (2026-08-11), this misread a whole-house fan still legitimately running under a pre-restart RF-remote timer as "unwarranted," turned it off, and released `fan_owner.pre_fan_hvac_mode` via `fan_owner.deactivate()` — which then let the next `apply_classification()` cycle commit the thermostat to Cool mode ~34 seconds later with nothing left to stop it. The fix: `coordinator.fan.should_run_backstop()` now also requires `not self._startup_coalesce_active`, so this call site is delayed until the same coalescing boundary `_do_startup_coalesce()`'s own `fan_owner.reconcile(trigger="ha_restart")` call already respects — no change to the clean-slate policy itself, the nat-vent-eligibility test, or the WHF/HVAC mutex's single-choke-point design (`fan_owner.owns_hvac()`). See `tools/simulations/unsupported/restart_whf_ac_mutex_backstop_race.json` for the regression scenario (uses the harness's new `simulate_restart`/`fan_backstop_tick` event types, added in the same PR, to drive the real production continuity boundary rather than a mirror of it). Issue #1200 moved that scenario to `unsupported/`: it needs a sensorless whole-house fan, now an unsupported configuration. The gate itself is pinned by `tests/test_fan_control.py::TestShouldRunUntrackedFanBackstop`, and a restart keeping a running WHF override by `tests/test_fan_manual_override_restart.py::TestManualOverrideSurvivesRestart`.

**Issue #733 — the `no-fan` branch had no guard against clobbering a nat-vent session `_do_startup_coalesce` itself had just activated in the same pass, and the resulting flag-clear also orphaned the thermostatic backstop timer for the rest of the session.** `_do_startup_coalesce()` calls `handle_door_window_open()` (which can activate nat-vent via `fan_owner.activate()`, arming the 5-minute self-rescheduling thermostatic backstop timer) and then, unconditionally, `fan_owner.reconcile()` — using a "physical fan running?" read taken a few lines later in the same synchronous pass. For a real hardware WHF relay/RF device, that read can lag the command that was just issued; for a command-only archetype (no `fan_state_feedback`), the fallback signal (the thermostat's own `fan_mode`/`hvac_action` attributes) is *never* touched by a WHF command at all, so it reads `False` deterministically right after every WHF activation, not just under timing pressure. Before this fix, either case took the `no-fan` branch and force-cleared `fan_owner.active`/`natural_vent.active`/`natural_vent.soft_start` one line after they were correctly set — the physical fan kept running with no software oversight, and because `fan_owner.active` was already `False` by the time `fan_owner.deactivate()` ran, its "already inactive" early-return path (see `fan_owner.pre_fan_hvac_mode` release logic above) never reached the backstop-timer cancellation the full deactivation path performs — the timer nat-vent's activation had just armed was left running but orphaned, ticked once, no-opped (`natural_vent.nat_vent_temperature_check()` exits immediately once `natural_vent.active` is `False`), and never rescheduled again. A live incident (2026-08-22) lost nat-vent thermostatic control for ~7 hours overnight this way, drifting 5°F below the comfort floor before the next morning's classification cycle caught it.

The fix has two parts: (1) `fan_owner._reconcile_locked()`'s `no-fan` branch now checks `fan_owner.recent_command(threshold_seconds=30.0)` — the same recent-command guard `fan_owner._reconcile_physical_drift()` (§9e, below) already applies to the identical class of stale-read-vs-fresh-command race — before clobbering the flags, and defers to the fresh command instead when a recent one exists; and (2) `fan_owner.deactivate()`'s "already inactive" early-return path now unconditionally calls `fan_owner.cancel_fan_thermo_backstop()` (a safe no-op when nothing is scheduled), so a backstop timer can never outlive `fan_owner.active` reading `False` regardless of which code path cleared it. See `tools/simulations/pending/733_restart_reconcile_clobbers_fresh_nat_vent.json` for the regression scenario (command-only WHF archetype, chosen because it reproduces this defect deterministically within the harness's fidelity model rather than depending on hardware-timing simulation the harness doesn't have).

**Issue #952 — the same stale-read race, mirrored onto the `thermostat_fan_running=True` side, made the WHF dashboard flap for 8+ hours on a live instance.** Occupant-facing symptom first: during ordinary nat-vent duty-cycling the Fan (WHF) card and the Activity Report flapped between `active` and `active (unconfirmed)` continuously, so the person in the home could not tell from the dashboard whether the fan was actually running — the physical fan itself was cycling correctly the whole time; only CA's bookkeeping was wrong. Mechanism: `natural_vent.nat_vent_temperature_check()` issues its normal hysteresis `fan_owner.deactivate(reason="nat_vent_cycling_off")`; the fan entity's state change fires `fan.async_entity_changed()`, which schedules an immediate coordinator refresh; that refresh runs the `backstop_30min` reconcile (no cadence gate), and for a **dual-entity WHF** (separate command/feedback entities, Issue #359) the feedback entity has not caught up yet, so `thermostat_fan_running` reads a stale `True`. The `adopt-on` branch then unconditionally re-armed `fan_owner.active = True` seconds after CA's own deactivation, and the cycle repeated on every tick.

The fix adds one guard at a single choke point placed *after* the `no-fan` early return and *before* the nat-vent eligibility computation, so it gates **both** `thermostat_fan_running=True` branches (`adopt-on` and `turn-off`) — the same `fan_owner.recent_command(threshold_seconds=30.0)` check, the same 30s threshold, and the same "defer to the fresher command, the next trigger re-evaluates with a settled read" rationale as #733's guard one branch above. Deferral is logged at INFO (a normal mid-cycle race outcome, not a fault), matching #733's line. **Deliberately out of scope:** the RF-remote-timer sub-branches above (`remote_timer_provenance is not None and thermostat_fan_running`) read the same parameter but are one-shot with no retry path — deferring them would silently *lose* the restart-time re-arm decision rather than postpone it, so they keep their unguarded behavior. Also deferred, **not dropped**: the ~9 other independent `fan.is_recent_command` / `fan_owner.recent_command` call sites across `coordinator.py` and `automation.py` have not been audited for the same missing-sibling-guard shape; that audit needs its own tracking issue and session. See `tools/simulations/pending/issue_952_adopt_on_stale_read_deferred.json` for the regression scenario (dual-entity WHF archetype, `use_coordinator: true` — the recency callback is only wired on the real coordinator, so a bare-engine scenario would pass identically with the fix reverted).

**Observability (startup validation):** the reconcile step emits one INFO line at the end of `_do_startup_coalesce`:

```
Fan reconcile: thermostat fan_mode=<x> hvac_action=<y> nat_vent_eligible=<bool> decision=<adopt-on|turn-off|no-fan> archetype=<mode>
```

This is the primary grep target for post-deploy validation: `python tools/ha_logs.py --filter "Fan reconcile"`. It confirms that the new behavior ran and what decision was made for the current physical state.

**Reentrancy guard (Issue #561):** `fan_owner.reconcile()` is called from 4 independent
sites (startup coalesce, the 30-min untracked-fan backstop, a live thermostat state-change, and
every grace-period expiry) with no coordination between them. Two overlapping calls previously
could each independently reach the `adopt-on` branch and each call
`fan_owner.start_fan_thermo_backstop()` — which only tracks a single live timer handle via
`fan_owner._fan_thermo_cancel`, so whichever chain started first became permanently uncancellable
the moment the second started, leaving two self-rescheduling 5-minute backstop chains ticking
in parallel indefinitely (the root cause of Issue #561's reported incident: one of those
duplicate chains kept re-evaluating nat-vent cycling long after the legitimate session should
have ended). `fan_owner._reconcile_fan_in_progress` (a plain bool, not the shared
`self._decision_lock` — some of the 4 call sites may already hold that lock) now guards the
method's body (moved into `fan_owner._reconcile_locked()`): a concurrent call simply skips
its tick and logs at DEBUG, rather than double-processing. As defense-in-depth,
`fan_owner.start_fan_thermo_backstop()`/its tick callback also carry a `fan_owner._fan_thermo_generation`
counter — a tick whose stamped generation no longer matches the current counter belongs to a
superseded chain and self-terminates instead of rescheduling, so even if a duplicate chain were
ever started by some other future gap, only the most-recently-started one survives past its
next tick.

**Command-provenance recency set (Issue #561, hardens Issue #482):** the duplicate-chain defect
above produced two overlapping `fan_owner.activate()` calls, and `fan_owner._call_fan_service_with_context()`'s
provenance mechanism (Issue #482) previously recorded only the single most-recently-issued
command context in `self._fan_command_context_id` — a second overlapping command could
overwrite the first's id before `coordinator.fan.async_entity_changed()` evaluated the first
command's resulting state-changed event against it, causing CA's own action to be misattributed
as a manual override (the "whole-house fan manually turned on" message reported in Issue #561).
`self._recent_fan_command_context_ids` is now a 30-second recency list instead of a scalar,
written by `fan_owner._record_fan_command_context()` and checked via
`fan_owner.fan_command_context_matches(event_context_id, event_context_parent_id)` — either of two
overlapping commands' contexts can still be matched, regardless of which one the coordinator's
listener happens to see first.

**Thermostat command context (Issue #1109, diagnostic only).** Every CA command now goes through
one command-kind-agnostic sender, `_call_service_with_context(domain, service, data, kind=...,
blocking=...)`, which holds the shut-down latch and the observe-only gate, creates a fresh
`Context`, records its id via `_record_command_context(kind, id)` and logs it at DEBUG
(`Sending <domain>.<svc> entity=... context_id=... kind=... role=...`). Kinds keep separate
30-second recency sets: `"fan"` (`_recent_fan_command_context_ids`, the WHF fan/switch commands
via `fan_owner._call_fan_service_with_context`) and `"climate"` (`_recent_climate_command_context_ids`:
`_call_climate` plus the four direct thermostat `set_fan_mode` calls -- off-assert, orphan
release, HVAC-fan activate/deactivate). `fan_owner.fan_command_context_matches()` reads the fan set only,
so a thermostat command can never suppress a fan override. `command_context_matches("climate",
...)` is read by exactly one place, the DEBUG line `thermostat state change provenance: ...
event_context_id/parent_id/user_id ... context_matches_ca=` in
`coordinator._async_thermostat_changed()` (written only when the mode, a setpoint or the fan mode
changed). **No decision reads the climate set** (owner decision D6): override detection is
unchanged, guarded by `tests/test_thermostat_command_context.py`. A match is conclusive that CA
sent the change; a non-match proves nothing (cloud thermostats report by polling with a new
context). `coordinator.fan._async_command_entity` (command-only fan mode) still sends without a
context; nothing reads one there.

**Listener registration observability:** at coordinator setup, one INFO line is emitted:

```
Fan control: watching indoor=<entity> outdoor=<entity> thermostat=<entity> for thermostatic re-eval
```

#### C. Thermostatic Fast Loop: `natural_vent.fan_thermostat_check`

`natural_vent.fan_thermostat_check(indoor, outdoor, trigger)` on `AutomationEngine` is the fast decision point for any CA-owned running fan. It generalizes the existing `natural_vent.nat_vent_temperature_check` — which ran only for nat-vent sessions — to cover any fan that `fan_owner.active=True`.

**Exit conditions evaluated on every call (priority order):**

| Priority | Condition | Action |
|---|---|---|
| 1 | `outdoor >= indoor` (using existing 1°F hysteresis for re-activation, equality kills) | Fan off; emit `nat_vent_outdoor_rise_exit` if nat-vent session; otherwise deactivate cleanly |
| 2 | `indoor <= comfort_heat` (comfort floor) | Exit nat-vent session; restore heat mode at `comfort_heat` |
| 0b | No nat-vent session **and** the archetype needs no open sensor (`FAN_MODE_HVAC`, Issue #1103) | `KEEP` -- the floor and outdoor-rise rules (priorities 1-2) govern nat-vent and whole-house-fan sessions only; an HVAC circulation fan just moves indoor air, so a warmer outdoor temperature or the comfort floor is irrelevant to it. Logged once per session at INFO ("circulation fan kept running: floor/outdoor rules apply only to nat-vent sessions") when a rule would otherwise have fired. Evaluated after the manual-override-conflict check and before priorities 1-2 |
| ~~3~~ | ~~`outdoor > comfort_cool + nat_vent_delta` (ceiling exceeded)~~ | **Not evaluated by `natural_vent.fan_thermostat_check`** (corrected Issue #1037). `fan_thermostat_decision.FanThermostatOutcome` has only `KEEP`, `STOP_MANUAL_OVERRIDE_CONFLICT`, `STOP_VIA_NAT_VENT_EXIT`, `STOP_DEACTIVATE` and `STOP_COOLED_TO_FLOOR`. The outdoor ceiling (`CEILING_THRESHOLD`) lives only in `nat_vent_exit.decide_nat_vent_exit()` (slow 30-min loop and `natural_vent.nat_vent_temperature_check`). |

If no exit condition fires, the fan continues running. The check is cheap and idempotent — frequent calls are safe.

**Blind-fan safety (Issue #1037).** Every indoor-dependent exit above (and the comfort-floor / away-ceiling / outdoor-rise exits in `nat_vent_exit.decide_nat_vent_exit`) is skipped when indoor is `None`; the coordinator's `_async_run_temp_reactive_checks` also returns early. Only the all-sensors-closed, manual-override-conflict and (slow-loop, 90 s sustain) outdoor-ceiling exits still work blind. `fan_limits.indoor_blind_check(indoor)`, called from `fan_owner._thermo_backstop_task` every 5 minutes while a CA-activated fan runs, times the outage (single engine-owned clock using `confirmed_transition.resolve_candidate_since`, not persisted): it alerts the owner once per episode (`indoor_blind_fan` push, `fan_blind_started`), and at `INDOOR_BLIND_FAN_STOP_S` (1800 s; effective 30-35 min because of the 5-minute tick) ends a CA-owned nat-vent session through `natural_vent.exit_nat_vent` (`fan_blind_stopped`, no outdoor lockout; keyed on `natural_vent.active`, so it also stops a cycling-off session). Manual / RF-remote override fans and economizer fans get the alert only. A min-runtime-only cycle is ignored (indoor-independent by design). **No blind start (Issue #1370, promise P5):** `fan_owner.activate()` refuses every CA fan *start* while `_get_indoor_temp_f()` is `None` (returns `SUPPRESSED`, a not-applied result for every caller), after the already-running no-op and alongside the #1205 hold / #1144 sealed-house refusals, so nat-vent, cycling-on, the economizer and the min-runtime cycle (WHF and HVAC blower alike) cannot switch a fan on blind; the min-runtime cycle retries next hour. The coordinator's command-only assert (`fan_state_feedback` off), the one fan command path that bypasses `fan_owner.activate()`, skips its on re-send while indoor is unreadable. A fan already running and every stop are untouched. Recovery (`fan_limits.note_indoor_available`, called from the backstop, from the coordinator's 5-minute thermal tick — source-independent, and the only path that notices recovery after a stop since the stop cancels the backstop — and from its healthy-reading path) clears the episode and emits `fan_blind_recovered`; its duration is a *lower bound* ("at least N minutes") after a stop or for an unevaluated episode, and the message says whether the fan was stopped, is no longer running, or is still being monitored. **Push policy:** the alert push is debounced for `INDOOR_BLIND_PUSH_DEBOUNCE_S` (30 min) so a flapping sensor cannot send an alert + recovery pair every few minutes (the recovery push is suppressed when its alert push was; log lines and Activity Log events are never debounced, and the stop push never is). A fan that starts running blind again after a stop, or a session Climate Advisor takes over from an override it had said it would not stop, gets a fresh episode / restarted deadline and a forced (non-debounced) alert. An episode not evaluated for `INDOOR_BLIND_EPISODE_GAP_S` (900 s) is treated as stale. The Fan (WHF)/(HVAC) card appends `(indoor sensor offline — stops HH:MM)` / `(… — stop pending)` (deadline passed, fan-off deferred by the Issue #641 rate limiter) / `(… — no auto-stop)`, read from the engine's single `fan_limits.indoor_blind_info`; in `FAN_MODE_BOTH` only the WHF card carries it (one fact, one card). **Known limits:** (1) the economizer fails open on `indoor=None` in its own gate; since #1370 the `fan_owner.activate()` refusal stops it starting or restarting a fan blind (#1042); (2) a *frozen but non-None* indoor value defeats every exit and is not detected (#1043); (3) a manual/RF-timer fan with no CA session has no backstop, so it is not covered.

**Trigger sources (all three active whenever the fan is CA-owned and running):**

| Source | Mechanism | Registered in |
|---|---|---|
| Indoor temperature change via thermostat | Existing `_async_thermostat_changed` dispatch → `natural_vent.fan_thermostat_check(trigger="indoor")` | coordinator.py (existing seam, extended) |
| Indoor temperature change via dedicated sensor | New state listener on `indoor_temp_entity` → `natural_vent.fan_thermostat_check(trigger="indoor")` | coordinator.py (new listener added by Issue #327) |
| Outdoor temperature change | State listener on `outdoor_temp_entity` → **always** `readings.refresh_outdoor_temp(min_delta_f=0.1)` (Issue #1032: updates Status, the engine copy, the windows gate and entity listeners within seconds — previously only while the fan / nat-vent was active, and it bypassed `_apply_outdoor_temp`), then `natural_vent.fan_thermostat_check(trigger="outdoor")` only while the fan / nat-vent is active. The 5-min tick also re-reads a dedicated sensor (it is the only check that can notice a frozen one). | coordinator.py (listener added by Issue #327; refresh made unconditional by Issue #1032) |
| Backstop timer | Self-rescheduling timer started in `fan_owner.activate()`, cancelled in `fan_owner.deactivate()` and `cleanup()`; reuses the `fan_owner._fan_min_cycle_cancel` pattern | fan_owner.py |

The backstop timer catches sensors that update slowly or infrequently. The trigger name is passed through to observability logging.

**Observability (per-check):** `DEBUG` on every call:

```
Fan thermostat check: trigger=<indoor|outdoor|tick|timer> indoor=<t> outdoor=<t> active=<bool> decision=<keep|stop:reason>
```

#### D. Economizer Free-Cooling-Direction Guard

`window_cooling.check()` (§8) now includes `outdoor < indoor` as an explicit eligibility condition, mirroring the guard already present in nat-vent activation (§17). This prevents the economizer from starting the fan on a hot evening when outdoor air is warmer than indoor — a condition that actively heats the house instead of cooling it.

The guard is a strict precondition: if `outdoor >= indoor`, the fan is not activated regardless of whether the time-window and temperature-ceiling conditions are met.

#### E. Physical-Drift Self-Healing (Issue #423)

Fixing the ground-truth signal (§B above) prevents the *reconcile* mechanism from wedging `fan_owner.active` on a WHF config, but it doesn't address a stale flag from any other future cause — and before Issue #423, nothing ever corrected `fan_owner.active` once it disagreed with physical reality. `fan.status()`/`fan.whf_status()` (fan_live.py) already compared `fan_owner.active` against `fan.physical_state()`, but only to render `"active (unconfirmed)"` in the dashboard — never to correct the flag. Three other mechanisms that might seem like they'd catch this were traced and confirmed NOT to: `_fan_running` (`fan_owner.active or natural_vent.active`) is pure internal state; `natural_vent.fan_thermostat_check()`'s backstop only evaluates STOP conditions once it believes a fan is running, never independently re-verifies; and `natural_vent.nat_vent_temperature_check()`'s cycling-on branch requires `not fan_owner.active` to fire, so a stuck-`True` flag blocks it from ever re-issuing a turn-on command.

`fan_owner._reconcile_physical_drift()` closes this gap. It runs at the start of every `fan_owner._thermo_backstop_task()` tick (the 5-minute self-rescheduling timer, §C above) — the only mechanism guaranteed to fire independent of external state-change events, which is exactly what was missing when the incident's physical WHF state never changed and so never triggered `fan.async_entity_changed()`.

- No-ops immediately for `FAN_MODE_HVAC` (no separate physical entity to drift from) and for command-only mode (`fan.physical_state()` returns `None` — no ground truth to compare against).
- For `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH` with feedback enabled: compares `fan_owner.active` against the real physical state. Skips if a CA fan command was issued in the last 30 seconds (`fan.is_recent_command()`, the same echo/lag guard `fan.async_entity_changed()` already uses). Requires the disagreement to persist across **2 consecutive ticks** (~10 minutes) before correcting, so a single transient sensor flap doesn't trigger a correct-then-immediately-re-adopt cycle.
- On confirmed drift, clears `fan_owner.active`/`fan_owner.on_since` via `fan_owner._clear_fan_flags_and_start_grace(preserve_nat_vent_session=...)` — a helper shared with (and extracted from) `fan_owner.on_fan_turned_off()`. The nat-vent session (`natural_vent.active`) is **preserved only if `_any_monitored_sensor_open()` confirms a sensor is still open** (Issue #561) — before this check existed, the session was preserved unconditionally, which could leave `natural_vent.active=True` for hours after windows genuinely closed (no log line exists for "session preserved, no action taken" while indoor sits between the cycling thresholds), until temperature happened to cross `on_threshold` again and reactivated the fan against a sealed house — the root cause of Issue #561's reported incident. When the session is force-closed here, `fan_owner.release_hvac_and_reclassify()` is also called (mirroring `fan_owner.on_fan_turned_off()`'s genuine fan-off sequence) so any WHF HVAC suppression doesn't strand. When a sensor genuinely is still open, preserving the session lets the immediately-following `natural_vent.nat_vent_temperature_check()` call in the same `fan_owner._thermo_backstop_task()` tick re-fire `fan_owner.activate()` — the real HA service call — if conditions still warrant it, closing the loop end-to-end within the same tick the drift is confirmed.
- Uses a distinct event `trigger` (`"physical_drift_correction"`, not `"fan_off"`) so Activity Report consumers can tell a self-correction apart from a genuine user action.
- **Command read-back for feedback-less WHF installs (Issue #1050, #1048 change 21).** With `fan_state_feedback` off (the default) `fan.physical_state()` used to read the *command* entity's state as if it were ground truth, so a fan switch that silently ignored `turn_on` left `fan_owner.active` set and the AC suppressed indefinitely. `fan_status.fan_entity_on(state)` is now the single reading of that entity: True/False for `on`/`off`, and **None (unknowable, never "off")** for a missing entity, `unavailable`/`unknown`, or `assumed_state` (RF/IR/momentary transmitters). `fan.physical_state()` returns None in all those cases (and when no fan entity is configured) -- consumers must treat None as "cannot tell". `fan_owner._whf_command_readback_on()` (WHF/BOTH only; CA-owned sessions only, i.e. not a manual/RF-remote override; needs a recorded `fan_owner.fan_toggle_command_time`) returns False only when the command entity reads off **and** its `last_changed` is older than CA's last toggle command (it never reacted; an off *after* the command is a manual change owned by the state listener). `fan_owner._reconcile_physical_drift()` and `fan_owner.build_fan_fsm_inputs()` both call it in lockstep. Through the existing 2-tick `decide_fan_drift_reconciliation` (no new call site): the **first** confirmed read-back drift releases the AC via `fan_owner._clear_fan_flags_and_start_grace(start_grace=False)` and lets `natural_vent.nat_vent_temperature_check()` re-fire once; the **second** gives up through the normal correction (grace started) and `fan_owner._announce_fan_readback_failure()` raises ONE WARNING episode ("Fan command ignored twice"). A fan that reads on again resets the attempts and closes the episode. `fan_cancel` carries `readback=True`, `retry` and `session_kept` (whether the nat-vent session survived because a window is still open); the Activity Log renders "Fan switch ignored the on-command -- retrying once" (or "ventilation ended, AC released" when the session ended) and "...again -- giving up on the fan (AC stays off while windows are open)" (or "...giving up on the fan, AC released"). After the give-up `fan_owner._fan_readback_gave_up` blocks `fan_owner.activate()` (returns `SUPPRESSED`) so the ignored -> give-up cycle cannot repeat at every grace expiry; it lifts when the fan reads on again or the occupant turns it on (`fan_owner.handle_fan_manual_override()`). Tests: `tests/test_fan_command_readback.py`, `tests/test_phase2_coordinator_followups.py::TestFanPhysicalStateUnknown`. See [fan-lifecycle-spec.md](fan-lifecycle-spec.md).
- **Issue #1007:** the grace-period restart this correction triggers (`source="automation"`) now defers to an already-active manual grace with real time remaining, rather than silently replacing it. Before this fix, a user turning the fan off (starting a ~3h manual grace) could have that grace cut to 5 minutes by this backstop firing minutes later, reactivating the fan far earlier than promised. The flag-clearing/physical-correction side effects above are unaffected — only the trailing grace-restart is guarded (see `_start_grace_period_action()`, `docs/grace-periods-spec.md` Invariant 9).

**Observability:** `INFO` on the first (unconfirmed) drift tick, `WARNING` with `"self-correcting stale flag (Issue #423)"` on the confirmed (second) tick — the grep target for post-deploy validation. Since Issue #510 (§F below), `"active (unconfirmed)"` itself now also settles to `"inactive"` on the *display* side once the transient post-command window passes, independent of whether this 5-minute backstop has ticked yet — the two mechanisms are complementary, not redundant: this backstop corrects `fan_owner.active` (the automation-decision flag); §F corrects only what's *displayed* while `fan_owner.active` is still catching up.

**Known gap, tracked separately:** `FAN_MODE_BOTH`'s OR-based signal (§B above) cannot represent two independent devices in different states. A proper per-device redesign (e.g. separate `whf_running`/`hvac_fan_running` signals with independent adopt/turn-off decisions) is out of scope for Issue #423 and tracked in a follow-up issue.

#### F. Display Ground-Truth Priority + Settled-State Resolution (Issue #510)

A live incident showed the dashboard displaying `"nat-vent (session active, fan idle)"` for hours while the whole-house fan was genuinely, physically running (confirmed via `input_boolean` power-detect entity history), and separately the `"active (unconfirmed)"` WARNING recurring 138 times over 24+ hours instead of resolving per §E's ~10-minute guarantee. Root-caused to three independent defects, all fixed together:

1. **Event-driven refresh was scoped too narrowly.** `fan.async_entity_changed()` only called `async_request_refresh()` from inside its `fan_owner.override_active` branch — a genuine physical transition with NO override active (this incident's exact state) never prompted a recompute at all, leaving the display stale until the next 30-minute poll. Fixed by hoisting the refresh to fire unconditionally on every genuine transition, mirroring the existing Issue #489 door/window pattern exactly. The override-active branch no longer issues its own (now-redundant) refresh — it only skips re-running override *detection*, since the display refresh already happened.
2. **`fan.status()`/`fan.whf_status()` checked `natural_vent.active` before consulting physical ground truth.** The nat-vent-session branch returned `"nat-vent (session active, fan idle)"` unconditionally, two branches before the existing `fan.physical_state()` fallback ever ran — a stale session flag masked a confirmed-running fan even though the ground-truth check existed in the same function. Fixed by reading physical state once, up front (via a lazily-memoized closure that preserves the pre-existing property that the `fan_owner.override_active`+`fan_owner.active` fast path never triggers a physical-state read at all — an existing, tested invariant), and consulting it inside the nat-vent branch too. When it reads `True`, the function now returns `"running (untracked)"` (the existing value, not a new one) instead of trusting the stale flag. **Direct consequence, no additional code needed:** the pre-existing "Issue #359 Fix D" periodic untracked-fan backstop (§ periodic-backstop table entry above; `_async_update_data_impl`, 30-min cadence) derives its trigger condition from this same `fan.status()` return value — so it now automatically also self-corrects the stale-nat-vent-flag direction, on top of the plain-untracked-fan case it already covered.
3. **`"active (unconfirmed)"` had no time-based resolution of its own.** It correctly meant "transient, right after a CA command" in the common case, but nothing distinguished that from "settled, genuinely stale" — so it could read as `"active (unconfirmed)"` indefinitely even once §E's backstop should have long since corrected the underlying flag (a display symptom, since the flag itself does get corrected by §E within ~10 min — but the settled disagreement window between "fan turned off" and "§E's next confirming tick" could still show the misleading transient-sounding label). Fixed by reusing `fan.is_recent_command(threshold_seconds=30.0)` (already used a few lines away, for the same "was this CA's own command" purpose): within 30s of a CA command, still `"active (unconfirmed)"` (correctly transient); past that window, `"inactive"` — ground truth wins for display, with the underlying WARNING log preserved for diagnosis.

Also fixed in the same investigation: `fan._async_reconcile_after_grace()`'s outer gate (§ post-grace table entry) was computed from the thermostat's own `fan_mode`/`hvac_action` attributes unconditionally — correct for `FAN_MODE_HVAC` but silently a permanent no-op for WHF-only installs (the fan is a physically separate device; the thermostat's own attributes normally show no activity at all). Fixed by using the same archetype-aware `fan.running_for_reconcile()` helper already computed (but previously only passed as a call argument, never consulted for the gate itself) two lines below it.

**Observability:** a new `INFO` line fires whenever the nat-vent-stale-flag correction (item 2) actually applies, giving direct visibility into how often the underlying `natural_vent.active` staleness occurs in practice.

#### G. Ground-Truth Fallback OFF-Direction Guard (Issue #571)

Occupant impact: a legitimate nat-vent exit — CA turning its own fan off — was being misread every single cycle as an external/untracked fan and force-corrected by the `backstop_30min` reconcile, producing a "Fan running (untracked) -- thermostat fan schedule/circulation" + "fan found running without a CA-owned session" pair in the Activity Report moments after CA's own clean exit, repeating every 5-9 minutes for hours.

§F item 3 above fixed the **ON**-direction settling (`"active (unconfirmed)"` → `"inactive"`) for a *just-commanded-on* fan whose physical confirmation is still pending. The three ground-truth fallbacks that return `"running (untracked)"` (`fan.status()`'s WHF and HVAC/BOTH branches, `fan.whf_status()`, and — new as of this issue — `fan.hvac_status()`) had no symmetric **OFF**-direction guard: once CA cleared its own ownership flags and commanded the fan off, but the physical entity/thermostat attribute hadn't caught up yet, the fallback unconditionally read as an externally-owned fan. Since `_is_untracked` (periodic-backstop table entry above) is derived directly from `fan.status()`'s return value, this also spuriously triggered `fan_owner.reconcile()` moments after every legitimate exit.

Fixed by extracting the shared decision into `fan_status.py::resolve_untracked_fan_status(recent_fan_command: bool)` — `"inactive"` within `fan.is_recent_command(threshold_seconds=30.0)`'s window, `"running (untracked)"` otherwise — and routing all four ground-truth fallback sites through it, rather than patching each site's `if physical_on/thermostat_signal: ... else: return "running (untracked)"` block independently (these functions have needed synchronized parallel fixes before — §F item 2 touched two of the same three).

**`fan.hvac_status()` also gained the ON-direction guard for the first time** (it never had §F's item-3 equivalent): previously `if fan_owner.active: return "active"` unconditionally, with no physical/thermostat cross-check at all, unlike its two siblings. Now mirrors `fan.whf_status()`'s ON-direction shape exactly, including the stale-flag WARNING. This only affects `FAN_MODE_HVAC`/`FAN_MODE_BOTH` installs and only the `hvac_fan_status` dashboard/API display field — no automation-decision code reads it.

#### H. Sealed-House Guard — Override Sessions Are Not Exempt (Issue #882)

Occupant impact: on 2026-09-09, all monitored doors/windows closed while a whole-house fan (WHF) RF-remote-timer override was active. The fan kept running for ~5m53s afterward — pulling outdoor air through a sealed house — until an unrelated timer expiry happened to turn it off. It self-resolved by luck, not by design.

**Root cause:** Fix D (Issue #277, `handle_all_doors_windows_closed()`) only checked `fan_owner.active`, which a manual/RF-remote override never sets (it sets `fan_owner.override_active` instead — a deliberate split so CA doesn't fight a fan the user turned on by hand). Even if Fix D's condition had fired, `fan_owner.deactivate()`'s Issue #486 absolute-override guard would have suppressed the shutoff unless the caller passed `bypass_absolute_override=True`. Neither gap was a regression — `fan_owner.handle_fan_manual_override()` predates Fix D, and Fix D's own commit scoped itself to `fan_owner.active` only.

**Fix:** a single choke-point method, `_enforce_sealed_house_whf_guard()`, next to `_any_monitored_sensor_open()` — stops the WHF (CA-owned **or** override) the instant no monitored sensor is open, using `bypass_absolute_override=True` (the same escape hatch Issue #748 already established for the hard AC/WHF mutex — a sealed house is the same class of hard physical invariant, not the "routine automation second-guessing" Issue #486 protects against). Because `fan_owner.deactivate()`'s own idempotency guard reads only `fan_owner.active`, the guard transiently sets `fan_owner.active = True` before calling it for an override-only session — the same "let `fan_owner.deactivate` see an owned fan" idiom `fan_owner._reconcile_locked()`'s turn-off branch already uses (§B above).

Called from three sites so no WHF-activation path can bypass it:
1. **`handle_all_doors_windows_closed()`** — the event-driven sensor-closed handler (~1-3s latency, the primary path).
2. **`fan_owner._thermo_backstop_task()`** — the existing 5-minute thermostatic timer, as a backstop for any missed event (worst case).
3. **`fan_owner._reconcile_locked()`**'s RF-remote-timer restart re-arm branch — checks the `any_sensor_open` parameter it already receives (previously ignored) before re-arming an override across a restart.

**Update (Issue #1144):** `_enforce_sealed_house_whf_guard()` no longer exists. Three call sites were not "no activation path can bypass it": the guard only ran on a sensor close, the 5-minute backstop (armed only for CA-started fans) and restart, so a fan turned on *while the house was already sealed* (2026-10-30 21:32, HomeKit, ~55 min) fired none of them. It is replaced by the WHF safety enforcer: a pure `decide_whf_safety` over ground truth (physical fan state, door/window sensors with unavailable durations, thermostat mode, the occupant's newest fan/HVAC action) and one engine shell `whf_safety.enforce_locked(trigger)`. Rules: (1) sealed house -> `STOP_SEALED` after a 10 s settle (zero configured sensors: rule does not apply; a sensor unavailable for > 60 s counts as closed, with an alert); (2) WHF and HVAC (heat/cool/heat_cool/auto) are mutually exclusive, the occupant's newest action wins (`STOP_MUTEX_FAN` / `SUPPRESS_HVAC`). A safety stop is `fan_owner.deactivate(safety=True)`: it skips the RF-timer-absolute guard, keys idempotency on the fan's PHYSICAL state (an override-only fan has `fan_owner.active=False` yet runs), bypasses the 300 s toggle floor (fan FSM `rate_limit_bypass`), stamps the toggle time only when a command went out, ends the fan override and its fan-owned grace, releases HVAC suppression and reclassifies. Restarting is refused by the entry gate in `fan_owner.activate()` (below), not by a post-stop lockout flag. Command-only installs (`fan_state_feedback=False`) cannot see the fan and are unenforceable beyond the pre-existing flag fallback. Independent check: household promise 9 `whf_sealed` ([household-promises-spec.md](household-promises-spec.md)).

**Issue #1215 - a stop is one plain `turn_off`, remembered, and confirmed before anything else acts (v0.8.29).** On a dual-entity install the power reading (`input_boolean.quietcool_detectpower`) lags Climate Advisor's commands: about 5.5 s to show on, 15.3-16.0 s to show off. On 2026-11-01 the enforcer re-ran on every fan-entity change including its own, read "control entity off, physical on" as drift, and `fan_owner._command_whf_control_entity()` forced `turn_on`, 5 s, `turn_off` - the `turn_on` restarted the fan (29 restarts, 67 offs in about 2 minutes). Now: (1) **Stop memory** - `fan_owner._record_whf_command()` stores CA's last command to the control entity (direction, time, whether the entity read on); `fan_owner.whf_command_in_flight(direction)` is the ONE predicate: a command is in flight while it is younger than its window (`WHF_STOP_CONVERGE_WINDOW_S` = 20 s = the 16.0 s worst lag plus 4 s, inside Rule 1's 30 s; `WHF_START_CONVERGE_WINDOW_S` = 10 s = the 5.5 s on-lag doubled) and the physical reading has not yet shown the commanded state; the first matching reading confirms it for good. It feeds `decide_whf_safety` (`stop_in_flight_for_s` -> `NONE`, "stop in flight"), `whf_safety.physically_running()` (so `fan_owner.deactivate(safety=True)` idempotency reads ALREADY_IN_STATE inside the window), the `whf_safety.request_check` pre-gate, `fan_owner._command_whf_control_entity()` and `fan_owner._reconcile_physical_drift()` (a start still spinning up counts as a recent command). (2) **One stop in flight** - the fan_entity, tick and settle triggers are no-ops while a stop converges; the verify timer (`WHF_STOP_VERIFY_S` = window + 0.5 s; it was 12 s, before a 15.5 s lag could confirm anything) judges it. A stop that did not take is retried as a plain `turn_off` at most `WHF_STOP_MAX_RETRIES` = 2 times (3 commands, about 60 s), then the enforcer gives up, alerts, and holds `WHF_STOP_GIVEUP_HOLD_S` = 300 s before a fresh episode. (3) **Loud failure** - at the first window expiry with the fan still on and the control entity reading off, CA logs a WARNING "whole-house fan could not be stopped: control entity already reads off (firmware may not reflect remote power state)", records an action row and sends one occupant alert (`whf_safety._notify_whf_safety`, deduplicated for an hour). There is NO on-then-off fallback and CA never sends `turn_on` into a sealed house. (4) **Restore waits** - after a sealed-house stop `whf_safety._whf_safety_release_blocked()` also holds the HVAC restore until the fan has read physically off for `WHF_RESTORE_QUIET_S` = 6 s (just over the 5.5 s on-lag, so a restart commanded while the stop was confirming never meets a restored thermostat); a `restore_quiet` timer re-asks. An occupant thermostat change is not delayed (it never goes through this path). Requires the QuietCool firmware whose fan entity follows the remote's real power state (a remote-started fan reads "on", so a plain off is a real, transmitted transition); deploy the firmware first.

**Dual-entity occupant detection (Issue #1215, v0.8.29).** On a dual-entity install (`fan_state_entity` distinct from `fan_entity`, `fan_state_feedback` on) `fan.async_entity_changed` listens to both entities, but the TRANSMITTER (control) entity is no longer a witness of the occupant: the new firmware flips it by itself (a remote press sets it at once; it corrects itself from the power reading after a lag, e.g. off at 90 s for a start that produced no power, or a brief "on" when an off lags past 25 s), and reading those flips as occupant actions started a 3 h fan-off hold (failed start) or a fan override grace (off flicker). `fan_status.is_dual_entity_transmitter_event()` now returns early, before any override/off dispatch. Occupant on/off detection comes only from the POWER entity's transitions and the RF remote events (`fan_remote.async_remote_changed`, #486/#1198; the burst waits for the power entity to read on, then records the press once). Everything else the transmitter fed is kept: the promise reading (P9), the reconnect stamp (`whf_safety._reconnected_at`), the WHF safety re-check (keys on the physical reading, so no sealed-house stop is delayed; the 15 s tick and the power transition remain), and CA-command echo bookkeeping via `fan_owner.last_whf_command_direction()` and the 30 s guards for the power entity. Dropped for the transmitter: override/off dispatch and the post-classification display refresh (it would run before the press is classified, the #1130 race). Single-entity, command-only and `hvac_fan` installs (no transmitter entity, #1103/#1197 untouched) are unchanged. Cost: with no RF remote entity configured, a press is now detected when the power reading shows it (about 5-15 s), not at the transmitter flip. A transmitter flip that is not CA's own command (no `fan_owner.command_pending`, no context match: HomeKit, the HA UI, the firmware's own correction) still calls `fan_owner.note_occupant_fan_action()`, so for `WHF_OCCUPANT_PRESS_PENDING_S` (20 s) `fan_owner.activate` returns `SUPPRESSED` instead of reading the power lag as #449 drift. `SUPPRESSED`, not `OVERRIDDEN`: no override keeps heat/cool off then, so a window opening in that window still pauses HVAC (rule 3). The note is not taken for a restart re-arm, the thermostat blower, the wrong-fan off or the #530 RF-timer settle off.

**One gated HVAC release after a WHF stop (Issue #1215, Rule 2).** Every restore of the pre-fan mode, and every release of the suppression, after a whole-house-fan stop goes through `whf_safety._complete_whf_safety_release()` (gated by `whf_safety._whf_safety_release_blocked()`: fan reads off AND has stayed off `WHF_RESTORE_QUIET_S`). `fan_owner.deactivate()` enforces it at its two restore sites via `whf_safety.restore_deferred()`: while `whf_safety.restore_pending` is set, or the house is sealed and the fan reads physically on, a caller asking for `restore_hvac`/`release_suppression` (the 5-minute untracked-fan reconcile through `natural_vent.exit_nat_vent`, a nat-vent exit, a deferred closed-window exit, the forced-start abandon) gets neither: the suppression stays, nothing is written (INFO `HVAC restore deferred to the sealed-house release`). Other writes are already stopped by the `_set_hvac_mode` write-guard (`fan_owner.pre_fan_hvac_mode` set). Paths found: `fan_owner.deactivate` (both branches), `fan_owner.release_hvac_and_reclassify` (already blocks on a physically-on fan and a pending restore), `natural_vent.exit_nat_vent`/`handle_all_doors_windows_closed` (via `fan_owner.deactivate`), the reconcile no-fan branch (via `fan_owner.deactivate`). A non-safety stop also sends no fan command while a sealed-house stop episode or its give-up hold owns a running fan (`fan_owner._command_whf_control_entity(..., safety=False)`), so the reconcile cannot bypass the hold. **A deferral arms the release (Issue #1271).** `fan_owner.deactivate()` decides the deferral before its own `turn_off` lands, so a call that defers (sealed house, fan still reads on, `whf_safety.restore_pending` not yet set, pre-fan mode held) now arms `whf_safety.restore_pending` itself via `whf_safety.arm_restore_pending()` (the helper the sealed-house stop uses) once its stop is out, or when the fan flag already reads off while the power reading still reads on; before, the window-close nat-vent exit left the thermostat Off for hours behind a stopped fan. If no stop happens (override, rate limit) nothing is armed; the caller retries or the sealed-house enforcer arms it. A fan that cannot be stopped therefore keeps HVAC suppressed for as long as it runs (the alert nags per its dedup); once it really stops, the gated release runs once. An occupant remote press also blocks CA's own start for `WHF_OCCUPANT_PRESS_PENDING_S` (20 s, the power-reading lag), and an occupant action since a forced start's off step aborts its `turn_on`.

**Known limit (Issue #1215, approved constants).** With ONE dropped RF packet the stop is retried at about 20.5 s (`WHF_STOP_VERIFY_S`, after the 20 s convergence window) and the fan physically stops at about 36-40 s (retry + the measured 15.5 s off-lag), which is over Rule 1's 30 s. That follows from the measured lag and the approved window; the constants are unchanged.

**Post-release reclassify (Issue #1215).** After a sealed-house stop's HVAC release, the 5 s settle before CA re-asserts its classification (`fan.on_release_reclassify` -> `_async_reassert_setpoint_now`) runs on Home Assistant's own timer (`async_call_later`, cancelled on unload), no longer as `asyncio.sleep` in a task, so the time-stepped harness sees what production does. Cool/heat therefore returns about 6 s (`WHF_RESTORE_QUIET_S`) + 5 s after the fan first reads off. The method is deliberately not `@callback`-decorated (under the test stubs the decorator replaced it with a mock, which hid the whole release-reclassify from the harness). On main a real lagging fan returned cool about 5 s after it read off (measured, off-lags 1-8 s).

**Issue #449 control-entity command (`fan_owner._command_whf_control_entity`), as of #1215.** STOP: always one plain `turn_off` (or nothing when the physical reading already agrees or the stop is in flight). START: a plain `turn_on`, except the #449 drift correction, which is KEPT for the start direction: the control entity reads on, the fan is physically off and no start is in its 10 s spin-up window (a wall switch or power loss still leaves the entity stale-on - the firmware change covers only the remote; real history: 14 repeated `turn_on` calls, zero transitions, fan off for hours). It sends `turn_off` now and `turn_on` 5 s later in its own task OUTSIDE the decision lock (`fan_owner._finish_forced_whf_start`), which re-checks that CA still wants the fan on, no override took over and the house is not sealed; a sealed house refuses the `turn_on` (and abandons the session through `fan_owner.deactivate(safety=True)`), and so does an active #1205 fan-off pause. All callers: `fan_owner.activate` (start), `fan_owner.deactivate` (stop), and the drift-reconcile off-command.

**Echo guards are type-aware (Issue #1215).** `fan_status.remote_event_is_echo_of()` / `fan_transition_is_echo_of()`: after CA's `turn_off` only an `off` event / an off transition is its echo; a `timer_*`, speed or `on` token, or the fan turning ON, is the occupant (2026-11-01 15:07: `timer_1h` 22 s after CA's stop was dropped and he got the 180 minute default). After CA's `turn_on` everything except `off` stays an echo (the 15:04:16.5 `low`). Unknown direction (a blower command) keeps the old drop-everything behaviour. A forced-start cycle (`"cycle"`, the off step of the #449 start) is treated like `turn_on` for remote events: every token except `off` is its echo, and an `off` is the occupant (the firmware already drops its own echoes within 2 s), which aborts the second step and starts the #1205 fan-off pause (`fan_owner.on_fan_turned_off`), since the fan is already off and no power transition will report it. The power-entity listener still drops every transition during a cycle. `fan_owner.last_whf_command_direction()` supplies the direction.

**Logic table (Issue #1144, WHF safety).** Applies to `FAN_MODE_WHOLE_HOUSE` and `FAN_MODE_BOTH` (the HVAC blower leg of `BOTH` and `FAN_MODE_HVAC` are unaffected). "Sealed" means at least one door/window sensor is configured and none reads open (an unreadable sensor counts as open for 60 s, closed afterwards). Zero configured sensors: rules 1 and the entry gate never apply (setup warns). **A whole-house fan with zero door/window sensors is unsupported (Issue #1200, owner decision 2026-11-01):** without window state rules 1 and 3 cannot be enforced, and a fan that ignores a Climate Advisor stop can have its earlier CA-started run counted as an occupant fan-on, so rule 2 turns CA's own HVAC off while the stuck fan keeps running. Documented, not changed; see [Fan Lifecycle Spec — Supported Configuration](fan-lifecycle-spec.md#supported-configuration-a-whole-house-fan-needs-a-doorwindow-sensor-issue-1200).

| Situation | Who acts | Outcome | Tests |
|---|---|---|---|
| WHF physically on, house sealed >= 10 s, fan on >= 10 s (any origin: HomeKit, wall switch, RF timer, CA) | Enforcer, `STOP_SEALED` | `fan_owner.deactivate(safety=True, restore_hvac=False, release_suppression=False)`; fan override and fan-owned grace end; nat-vent session ends; one alert per episode. **Issue #1176:** the HVAC suppression is released and the day reclassified only once the fan reads physically off and has stayed off for `WHF_RESTORE_QUIET_S` (6 s, Issue #1215) (`whf_safety._complete_whf_safety_release()`, same `fan_owner.fan_physically_on_for_release()` check `fan_owner.release_hvac_and_reclassify()` uses); a command-only fan (physical state unreadable) is released at the `WHF_STOP_VERIFY_S` (20.5 s, Issue #1215) re-check. Until then HVAC stays suppressed (rule 2). Worst case 30 s | `tests/test_whf_safety_enforcer.py::TestSealedHouseStop`, `tests/test_whf_safety_decision.py`, `tests/test_unreadable_sensors_1181.py::TestRestoreWaitsForTheFanToReadOff` |
| Same, but the fan came on < 10 s ago or the sensors closed < 10 s ago | Enforcer, `DEFER` | Re-check after the remaining settle; a person who opens a window and presses the fan in one motion is not fought | `tests/test_whf_safety_decision.py` |
| WHF on and HVAC mode heat/cool/heat_cool/auto, occupant turned HVAC on after the fan | Enforcer, `STOP_MUTEX_FAN` | Fan stopped (newest occupant action wins) | `tests/test_whf_safety_enforcer.py::TestRule2Mutex` |
| WHF on and HVAC armed, occupant turned the fan on after HVAC | Enforcer, `SUPPRESS_HVAC` | HVAC suppressed (set off) | `tests/test_whf_safety_enforcer.py::TestRule2Mutex` |
| WHF physically on, thermostat heat/cool/heat_cool/auto reporting heating/cooling for >= 10 s, no press stamp decided it (a press missed by the echo guard or start-up coalescing, Issue #1288) | Enforcer, rule-2 state backstop | Thermostat mode newer than the fan's on-time: fan stopped (`STOP_MUTEX_FAN`); else HVAC off re-sent (`SUPPRESS_HVAC`, even when already owned). WARNING + Activity row + `whf_rule2_backstop` + one notice per episode; observe-only notifies only. Within ~30 s | `tests/test_whf_safety_decision.py::TestRule2StateBackstop`, `tests/test_whf_safety_enforcer.py::TestRule2StateBackstop`, `tests/test_sim_generator.py` (fast-press and #1288 nightly seeds), `tests_ha/test_whf_safety.py` |
| Same, but overlapping < 10 s, or Climate Advisor sent HVAC off < 10 s ago | Enforcer, `DEFER` | Re-check when the remaining time is up | `TestRule2StateBackstop` |
| Same, command-only fan (`fan_on` unreadable) | none | Unchanged: blind by design | `test_a_command_only_fan_is_blind_by_design` |
| CA wants to START the WHF (nat-vent, economizer, min-runtime cycle, reconcile adopt, cycling-on) with the house sealed, `FAN_MODE_WHOLE_HOUSE` | Entry gate in `fan_owner.activate()` | `FanCommandResult.SUPPRESSED`, no `fan.turn_on`, no flags set | `tests/test_whf_safety_enforcer.py::TestEntryGate` |
| Same with `FAN_MODE_BOTH` | Entry gate | WHF leg skipped (no `turn_on`, no HVAC suppression); the HVAC blower leg still runs | `TestEntryGate::test_both_mode_sealed_skips_only_the_whf_leg_and_keeps_the_blower` |
| Same with `FAN_MODE_HVAC` or zero sensors | none | Unchanged | `TestEntryGate` |
| Min-runtime cycle due, `FAN_MODE_WHOLE_HOUSE`, house sealed (owner decision 10) | `fan_owner._cycle_on()` | Cycle deferred, retried every `WHF_SEALED_CYCLE_RETRY_S` (300 s); runs once a window is open. `BOTH` still cycles the blower | `TestEntryGate::test_min_runtime_cycle_*` |
| A second Climate Advisor zone configures a WHF entity another zone already owns (owner decision 9) | Config flow | Validation error `whf_entity_shared_zone` (blocks) | `tests/test_config_flow.py::TestWholeHouseFanSafetySetup` |
| WHF/BOTH with zero sensors (decision 1) or without fan state feedback (decision 8) | Config flow | Warning on the field, accepted on an identical resubmit; the rule cannot apply / CA cannot see or stop a fan it did not start. Zero sensors is an unsupported configuration (Issue #1200) | same |

| Automation switched off (observe-only) and the WHF runs on a sealed house (owner decision 1) | `whf_safety._observe_only_whf_notice` | No command. One notification per sealed episode via `_notify(observe_only_ok=True)`, event `whf_sealed_observe_notified`; re-armed when the fan stops or a window opens, including a window opened while the heat/AC also runs beside the fan (that decision is the rule-2 backstop, never 'sealed', since rule 1 is checked first; before Issue #1718 the backstop branch returned before the re-arm, so the next sealed episode went untold). Switching automation on re-arms both observe-only notices, the sealed one and the rule-2 overlap one (`whf_safety._whf_observe_rule2_notified`, Issue #1720) | `TestObserveOnly`, `test_switching_automation_on_re_arms_the_observe_only_overlap_notice`; P9 twin in `tests/test_promise_checks.py` |
| Occupant presses the WHF during startup coalescing (override detection suppressed) with HVAC armed (rule 2) | Coordinator snapshot, `whf_safety._occupant_fan_on_at` | The fan's physical on-time is the occupant fan-on stamp (never for a CA-owned fan, an on-transition within 45 s of CA's last real fan command, or a fan that was already on when HA started), so `SUPPRESS_HVAC` fires within the 30 s bound | `tests/test_whf_occupant_fan_stamp.py`, `TestRule2DuringStartupCoalescing`, generated seed 7000031 |
| The mirror: the occupant turns HVAC on during startup coalescing while the fan runs (rule 2) | Coordinator snapshot, `whf_safety._occupant_hvac_on_at` | The thermostat mode's age is the occupant HVAC-on stamp (never within 45 s of CA's last HVAC command, nor a mode restored at startup), so the NEWER HVAC-on stops the fan (`STOP_MUTEX_FAN`) instead of the older fan press switching the occupant's HVAC off | `test_through_the_real_coordinator_a_newer_hvac_press_stops_the_older_fan_during_coalescing` |

Stops go through `whf_safety.enforce_locked` / `fan_owner.deactivate(safety=True)` only; an override is never an exemption from rules 1 and 2.

**Rule-2 state backstop (Issue #1288, owner decision 2026-11-03, supersedes the #1279 "unsupported occupant action").** If you switch the whole-house fan on and press heat or AC again within about 3 s, Climate Advisor still misses the press. Its 3 s echo guard (`manual_changes.is_recent_hvac_command`) reads the mode change as the thermostat echoing Climate Advisor's own off. The same happens to a press inside the 300 s start-up coalescing window, within 45 s of Climate Advisor's own HVAC command. Before, the HVAC then ran beside the fan for 15 to 45 minutes. Now **one of the two devices is stopped within ~30 s** of the overlap beginning, from device state alone. `decide_whf_safety` runs `_rule2_state_backstop` after rule 1 and the press-based rule 2. It fires when all of these hold:
- the fan reads **physically** on (`fan_on is True`; a command-only fan is blind by design);
- the thermostat is in heat, cool, heat_cool or auto **and** reports `hvac_action` heating/cooling;
- both have been true together for `WHF_RULE2_OVERLAP_CONFIRM_S` (10 s). The coordinator's `whf_safety._overlap_for_s()` clock starts at the first observation and resets when either reads off;
- no Climate Advisor fan stop is converging (`stop_in_flight_for_s`);
- no Climate Advisor HVAC-off went out in the last `WHF_RULE2_OWN_OFF_QUIET_S` (10 s).

Below either threshold it returns `DEFER` with the remaining time, through the ordinary settle retry. The device is chosen by state:
- **Thermostat mode changed after the fan physically came on** (mode `last_changed` age < `fan_on_for_s`): the HVAC is the newer action, so the fan stops (`STOP_MUTEX_FAN`, the ordinary rule-2 stop and its notice).
- **Otherwise:** the heating/cooling is suppressed (`SUPPRESS_HVAC`, `fan_owner.suppress_hvac(resend=True)`). That sends `set_hvac_mode off` again even when a WHF session already owns the thermostat, and keeps the captured pre-fan mode.

Either way you get:
- a WARNING `WHF safety: rule-2 state backstop: ...`;
- an Activity Record row;
- the event `whf_rule2_backstop` (`stopped`: `fan`|`hvac`);
- one notification per 10-minute episode.

With automation switched off (observe-only) nothing is commanded. You are told once per overlap (`whf_safety._observe_only_rule2_notice`, event `whf_rule2_observe_notified`).

**Observe-only records no ownership it did not send (Issue #1293).** A fan press with automation switched off used to record a suppression anyway (`fan_owner.pre_fan_hvac_mode` set, `whf_hvac_suppressed` emitted) while the heat kept running; after the re-enable `fan_owner.owns_hvac()` read True, so the press-based rule 2 skipped and only this backstop stopped the heat. Now `fan_owner.suppress_hvac()` returns before taking ownership when `dry_run` is set (the exact condition under which `_set_hvac_mode` returns `DRY_RUN`): INFO `[DRY RUN] Would suppress HVAC for the whole-house fan ...`, no `whf_hvac_suppressed`. `fan_owner.owns_hvac()` therefore means "Climate Advisor really turned the HVAC off". On re-enable the safety check (`trigger=automation_enabled`) applies the press-based rule 2 from scratch: the fan is the newer action, the off is sent and ownership is taken then (`whf_hvac_suppressed`, prior mode = the real one). `hvac_fan` takes no ownership in any mode (the blower coexists with the compressor). The door/window pause follows the same rule: `_pause_for_door_window_action()` records no pause when the off came back `DRY_RUN` (no `_paused_by_door`, no `_pre_pause_mode`, no `sensor_opened` "heat→off"), and leaving observe-only runs `async_reconcile_after_automation_enabled()` (the debounce-aware `_sync_paused_by_door_with_live_sensors()`), so a window opened meanwhile is paused within seconds. The nat-vent exit Off-hold follows the same rule (Issue #1295, see "Exits with a window still open" under `natural_vent.apply_nat_vent_hvac_state()`), and so do fan commands (Issue #1304: `DRY_RUN`, no session started or ended on paper, see §17). Tests: `tests_ha/test_whf_safety.py` (`test_observe_only_*`), `tests/test_whole_house_fan_hvac_suppression.py::TestManualWhfOnSuppressesHvac`, `tests/test_dry_run.py::TestDryRunHighLevelLogic::test_door_window_state_tracking_in_dry_run`, `tests/test_whf_occupant_fan_stamp.py`.

**Leaving observe-only re-applies the plan at once (Issue #1296).** A fan that stops while automation is off releases its ownership and its restore comes back `DRY_RUN`, so the thermostat is left Off with no owner; before the fix the plan came back only at the next 30-minute cycle while the house drifted. `set_automation_enabled(True)` queues the WHF safety check (`trigger=automation_enabled`) and spawns `coordinator._async_resume_after_automation_enabled()`: the door/window reconcile above, then (if automation is still on) `async_request_refresh()`, the same full cycle the 5-minute post-action revisit runs. Its `apply_classification()` reads live state after both (all three take the decision lock in that order) and keeps every existing deferral: an occupant override or pending confirmation (a change made in observe-only is detected as a manual override like any other and is left alone), away/vacation, a door/window pause, nat-vent, and whole-house-fan ownership (fan still running: the heat stays off). Repeated toggles coalesce in the refresh debouncer (one command); switched off again before the reconcile finished, nothing is re-applied. Tests: `tests_ha/test_reenable_restores_plan_1296.py`, `tests/test_whf_occupant_fan_stamp.py`.

**Triggers.** The fan entity's state changes, the thermostat's mode changes and its `hvac_action`-only changes (trigger `thermostat_action`, new), and the 15 s tick. Worst case: 10 s confirm + 15 s tick + the command, inside 30 s.

**It never fights Climate Advisor's own restores.** These wait until the fan has read off for `WHF_RESTORE_QUIET_S` (#1215/#1271), so the fan is off before any heat/cool comes back, and there is no overlap.

**Evidence.** On 90 feedback days × 14 press lags (1–120 s), every unsealed case now ends within 30 s. Before, the maximum was 2699 s at 1–2 s and 357 s at 3–45 s.

**Generated days.** They draw the 1–3 s press again (`fan_on_then_occupant_hvac_on_fast`). In `tests/test_sim_generator.py`, seeds 21000027/52/80/87 press inside the echo guard, and they fail when the backstop is removed.

#### I. Nat-Vent Mid-Session Cycle-Off Missing the OFF-Direction Guard (Issue #955)

Occupant impact: a legitimate whole-house-fan cycle-off *within* an ongoing nat-vent session (holding indoor temp inside its on/off band — see §C) could briefly show as a fabricated "Fan running (external)" immediately followed by "Fan stopped (external)" in the Activity Report, moments after CA's own `nat_vent_cycling_off` action.

§F (Issue #510) gave `fan.status()`'s/`fan.whf_status()`'s `natural_vent.active` branch a ground-truth physical-state check, returning `"running (untracked)"` unconditionally whenever physical reads on — built to catch a genuinely *stale* session flag, but with no way to distinguish that from "flag correctly still True, mid-cycle-off, physical hasn't caught up to CA's own very recent command yet." §G (Issue #571) added the OFF-direction recency guard for the *sibling* ground-truth-fallback branch (the one that only runs once `natural_vent.active` is already `False`, i.e. a full session exit) but never extended it to this still-mid-session branch, since a mid-session cycle-off doesn't clear `natural_vent.active` at all.

**Fix:** `fan_status.py::resolve_untracked_fan_status()` gained an `idle_status` parameter (default `"inactive"`, unchanged for §G's original four call sites) so a caller whose settled state isn't literally `"inactive"` can supply its own. Both nat-vent branches now route through it with `idle_status="nat-vent (session active, fan idle)"`, so a physical reading that hasn't caught up within `fan.is_recent_command(threshold_seconds=30.0)`'s window settles back to the idle nat-vent state instead of the untracked-fan state. §F's diagnostic `INFO` log ("nat-vent session flag stale but physical state confirms running") is preserved, now firing only when the result is genuinely `"running (untracked)"` — i.e. only for the stale-flag case §F was written for, not during this new grace window.

#### J. HVAC-Fan-Mode Parity with WHF (Issue #988)

Occupant impact: on a `FAN_MODE_HVAC` install, a stuck `fan_owner.active=True` flag (e.g. after the thermostat's own fan-mode write didn't take effect the way CA expected) had no correction path except a genuine thermostat `state_changed` event — on a thermostat that rarely or never emits one for its own fan-only blower, the flag could persist indefinitely, and `fan_owner.activate()`'s idempotency guard would silently skip every future attempt to turn the fan back on, believing it already running. Separately, the stale-flag WARNING this condition logs (`fan_live.py`, `fan.hvac_status()`, Issue #571) had no rate limit, unlike its WHF sibling (§ below), so it could log every coordinator cycle for as long as the condition held. Two display branches also trusted a possibly-stale internal flag instead of consulting ground truth the way their WHF counterparts do (§F, Issue #510).

`fan.hvac_status()` never had Issue #874's 60-second dedup window (`fan._stale_flag_warned_at`) applied to it — it gained its own field, `fan._hvac_stale_flag_warned_at`, rather than sharing WHF's, since `FAN_MODE_BOTH` can have both conditions live at the same time and one must not suppress logging the other. Its override-active and nat-vent-idle branches now consult the function's own `_thermostat_fan_on()` closure before trusting `fan_owner.override_active`/`natural_vent.active`, mirroring `fan.whf_status()`'s equivalent branches exactly.

`fan_owner._reconcile_physical_drift()` (§E, Issue #423) was scoped to `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH` only, by original design — `FAN_MODE_HVAC` has no separate physical entity to drift from in the sense §E means (a control entity whose reported state can lag the real hardware). But the thermostat's own `fan_mode`/`hvac_action` attributes are still a valid live ground-truth signal `fan_owner.active` can drift from due to CA's own internal-bookkeeping errors, independent of hardware lag — and until this fix, nothing ever polled that signal to self-correct; only two event-driven listeners did (`coordinator.py`'s `_async_thermostat_changed()`), both requiring an actual state-change event. `decide_fan_drift_reconciliation()`'s pure archetype gate now includes `FAN_MODE_HVAC`; the caller sources `physical_on` from the thermostat's own attributes for that archetype (reusing `fan_mode_resolver.is_thermostat_fan_physically_active()`, the same predicate `fan.hvac_status()` and `fan.running_for_reconcile()` already share) instead of the WHF-only physical-state callback. On confirmed drift, the correction skips the hardware off-command WHF sends (`fan_owner._command_whf_control_entity`) — the ground truth that confirmed drift already read the same entity a command would target, so a redundant write adds a real hardware call with no correctness benefit. `FAN_MODE_BOTH` deliberately keeps sourcing this check's ground truth from the WHF callback only, unchanged — it has two independent physical fan mechanisms sharing one `fan_owner.active` flag (§B's `fan.running_for_reconcile()` docstring), a pre-existing, separately tracked limitation this fix does not attempt to resolve.

#### E. Manual Override = Timed, Not Indefinite

With (A) restart clearing `fan_owner.override_active` and (B) coalesce reconciling the physical state, every post-restart fan-on that CA did not command is fresh — detected as a new manual override by `fan.async_entity_changed()` or the `fan_mode` block of `_async_thermostat_changed()`, and reclaimed when the grace timer expires. There is no path from a user action to a permanent, unreclaimed override.

**Override lifecycle observability (INFO):**
- Override set: logged by `fan_owner.handle_fan_manual_override()` with `old_fan_mode`, `new_fan_mode`, `fan_cmd` age, `hvac_cmd` age, `expected_confirmation` (§9b Fan Override Detection Diagnostic Logging).
- Grace expiry reclaim: logged by `_on_grace_expired` / `fan_owner.clear_fan_override`.
- Restart clean-slate: logged by `restore_state()` — `"Fan override cleared on restart (clean slate)"` when `fan_owner.override_active` was `True` at restore time.

#### Interaction with §11 Clean-Slate Restart Policy

The fan clean-slate introduced in (A) is consistent with §11: `fan_owner.override_active` joins `_manual_override_active`, `_grace_active`, and `_override_confirm_pending` as fields that are always cleared on restart. The coalesce step (B) performs the same role for fan state that `apply_classification()` at coalesce end performs for HVAC state — it re-derives the correct decision from live conditions rather than trusting stale persisted flags (see §11 Startup Coalescing Window).

| Field | Preserved across restart? | Notes |
|---|---|---|
| `fan_owner.active` | **Hint only** | Cleared or overwritten by coalesce reconciliation; does not gate any action on its own |
| `fan_owner.override_active` | **No** (Issue #327) | Cleared on restart — clean slate; coalesce re-derives from live state |
| `fan_owner.override_time` | **No** (Issue #327) | Cleared on restart |
| `fan_owner.pre_fan_hvac_mode` | Yes | Still preserved — needed if coalesce decides to turn off a whole-house fan and restore the HVAC mode |
| `natural_vent.active` | No | Cleared on restart (was already the case); coalesce adopt-on re-sets it |

### 9f. Idempotency Guards and the `_fan_running` Property (Issue #392 Fix 1c / Fix 1e)

**Occupant-facing symptom this fixes:** during the 18:53–19:04 burst reported in Issue #392, the Activity Log showed what looked like several different automation decisions "fighting" every few minutes — the user could not tell whether the system was actually deliberating or just re-logging the same decision repeatedly.

**Root cause:** `fan_owner.activate()` and `fan_owner.deactivate()` had no check for "is the fan already in the state I'm about to put it in." Four independent (re)activation gate sites (§17) can each independently conclude "conditions are met" within the same few seconds — a grace-expiry timer callback, a sensor-open debounce callback, the 30-minute classification cycle, and the ODE ceiling guard all evaluate their own trigger conditions with no coordination. Before this fix, every one of them that reached the same conclusion re-ran the *entire* activation/deactivation sequence: re-capturing `fan_owner.pre_fan_hvac_mode` from whatever the thermostat showed at that instant (possibly already stale from a sibling handler's change moments earlier), reissuing the physical service call, and emitting a fresh `fan_activated`/`fan_deactivated` event — even when the fan was already in the target state from a decision made two seconds prior.

**Fix — idempotency guard at the top of both functions**, after the existing `FAN_MODE_DISABLED` and `fan_owner.override_active` checks, before any state mutation:

```python
# in fan_owner.activate()
if self.active:
    _LOGGER.debug("_activate_fan: already active — no-op (%s)", reason)
    return
```
```python
# in fan_owner.deactivate()
if not self.active:
    _LOGGER.debug("_deactivate_fan: already inactive — no-op (%s)", reason)
    return
```

Effect: the first caller to legitimately flip the fan state performs the work and logs the event (INFO/WARNING + Activity Log entry). Every other handler that reaches the same conclusion moments later finds nothing left to do and produces only a `DEBUG`-level line — traceable in the logs, but not a duplicate Activity Log row. Combined with the archetype-aware ceiling fix (§6c) and the choke-point guard (above), which make the *decision itself* stable, this makes the *execution* stable too: one real state transition per actual change, not one log line per handler that happened to fire in the same window.

**`_fan_running` property (Fix 1e — shaping cut):** a related but separate smell was the recurring pattern `fan_owner.active or natural_vent.active` appearing inline at multiple call sites (e.g. `natural_vent.nat_vent_temperature_check()`) to answer "is CA's fan on right now" — needing to OR two fields together to answer one question is evidence the two flags are one concept fractured into two names. Collapsed into a derived property:

```python
@property
def _fan_running(self) -> bool:
    return self.active or self.active
```

Purely a readability/correctness-by-construction cut (no behavior change) — every inline `fan_owner.active or natural_vent.active` OR was replaced with this property. Like `fan_owner.owns_hvac()`, it is a small stepping stone toward the deferred `FanSession` extraction (see the follow-up note in the Structural WHF/AC Mutual Exclusion subsection above), not the extraction itself.

**Test coverage:** `tests/test_fan_control.py` — exact function names pending as of this doc pass.

### 9g. `_decision_lock` — Serializing the Six Automation Entry Points (Issue #392 Fix 3)

The `__init__` code comment for `self._decision_lock` in `automation.py` points readers here (§9g) for the deadlock-avoidance analysis below.

**Occupant-facing symptom this fixes:** the same 18:53–19:04 burst also showed decisions from genuinely different trigger sources interleaving within the same few seconds. Fixes in §6c, above (choke-point guard), and §9f (idempotency) make each *individual* decision correct and stop *redundant* re-execution — but neither one, by itself, prevents two independently-triggered handlers from reading and writing shared engine state (`natural_vent.active`, `fan_owner.active`, `fan_owner.pre_fan_hvac_mode`, `_paused_by_door`) while the other is mid-flight. Python's `asyncio` is single-threaded but not atomic across `await` points, so handler B can start acting on state handler A is in the middle of changing.

**The six automation decision-pass entry points**, each independently triggerable by a different event source (HA state-change listener, `async_call_later` timer callback, or the coordinator's periodic `_async_update_data()`):

| # | Method | Trigger source |
|---|---|---|
| 1 | `apply_classification()` | Coordinator's 30-minute classification cycle |
| 2 | `handle_door_window_open()` | Coordinator callback after sensor-open debounce |
| 3 | `handle_all_doors_windows_closed()` | Coordinator callback after all sensors close |
| 4 | `natural_vent.check_natural_vent_conditions()` | Called by the coordinator on every `_async_update_data()` |
| 5 | `_re_pause_for_open_sensor()` | Triggered via `hass.async_create_task(...)` from the grace-expiry callback |
| 6 | `natural_vent.nat_vent_temperature_check()` | Periodic re-evaluation while nat-vent is active or paused |

**Fix:** `self._decision_lock = asyncio.Lock()` is created once in `__init__`. Each of the six methods above wraps its entire body in `async with self._decision_lock:` — a second trigger firing while a decision pass is already in progress waits for the lock instead of interleaving and racing on shared state:

```python
async def apply_classification(self, classification, predicted_indoor=None, indoor_temp=None) -> None:
    async with self._decision_lock:
        ...  # entire method body
```

**Deadlock-avoidance pre-check (required before wrapping):** `asyncio.Lock` is not reentrant — if any of the six methods called another of the six directly within the same call stack, wrapping both with the same lock would deadlock. Before implementing, the code was searched for direct cross-calls among the six; **none were found** — no method in this list calls another method in this list synchronously in its own body. Because of that, a plain `async with self._decision_lock:` wrap around each method's existing body was sufficient; no `_impl` extraction (splitting each method into a locked wrapper plus an unlocked `_impl` twin for internal cross-calls) was needed for this PR. If a future change introduces a direct call between any two of these six methods, that pre-check must be repeated and the `_impl` pattern applied before merging.

**Lock hold time (Issue #1049/#1050):** since Issue #1049 the awaited `climate.*` writes inside these entry points are blocking calls (`_call_climate`, up to `CLIMATE_CALL_TIMEOUT_S = 10` s each), so an explicit mode switch plus the setpoint write can hold the lock for up to ~20 s on a slow cloud thermostat; the holder tracking below is the diagnostic for a long hold. Issue #1050 adds no new awaits under the lock: the arriving-home hold, the late-bedtime guard and the fan read-back are synchronous checks, and the stall alert runs in the coordinator outside the lock.

**What this does NOT change:** this lock does not introduce new automation behavior. The semantic fixes (§6c archetype-aware ceiling, above choke-point guard, §9f idempotency) already make each individual decision correct and idempotent; the lock ensures those correct decisions are evaluated one at a time against a consistent snapshot of engine state, instead of several handlers reading/writing overlapping state concurrently. In a well-behaved system where the semantic fixes hold, the lock should rarely be contended — its purpose is to make the *absence* of interleaving-driven chaos structurally guaranteed rather than incidentally true.

**Test coverage:** `tests/test_nat_vent_activation.py::TestDecisionLockConcurrency::test_two_entry_points_do_not_interleave` — `asyncio.gather()` invokes two of the six entry points "concurrently" against a shared engine instance instrumented to record enter/exit order, asserting non-overlapping execution.

#### Holder tracking — diagnosing a stuck lock (Issue #396)

This lock shipped with WARNING-level logging for the *contended-and-blocked* case
(`hvac_write_blocked_whf_active`, §9 above) but nothing for "a method is waiting on this lock and
it isn't coming back" — the exact failure mode that caused startup coalescing to hang indefinitely
in production shortly after this lock was deployed (root cause not yet confirmed as of this doc
pass; see Issue #396). That gap is closed by `_decision_pass()`, an async context manager every one
of the six entry points now goes through instead of a bare `async with self._decision_lock:`:

```python
async def apply_classification(self, ...) -> None:
    async with self._decision_pass("apply_classification"):
        ...  # entire method body, unchanged
```

`_decision_pass()`:
- Logs (DEBUG) when a method starts waiting on an already-held lock, naming the current holder.
- Sets `self._decision_lock_holder` (method name) and `self._decision_lock_held_since` (timestamp)
  immediately after acquiring — cleared in a `finally` immediately before release, so this is
  accurate even on exception paths.
- Logs (DEBUG) the wait duration on acquire and the hold duration on release.

`_decision_lock_holder` / `_decision_lock_held_since` are also surfaced on the coordinator status
API (`coordinator.py`, alongside `startup_coalesce_active`) as `decision_lock_holder` /
`decision_lock_held_seconds`, so a stuck lock is visible from the dashboard — "waiting on
`natural_vent.check_natural_vent_conditions`, held 340s" — instead of a generic "waiting for coalescing" with no
further detail. This is purely additive observability; it does not change which method acquires the
lock or when.

**Root cause confirmed NOT the lock (Issue #396 resolution):** deploying this instrumentation and
querying `decision_lock_holder` live on a stuck instance showed it was `null` — nothing was holding
the lock. The actual cause: the coalesce check in `_async_update_data()` lives entirely inside `if
forecast:`, so it never runs at all while the weather entity is `unavailable` after a restart
(`WeatherLive.async_snapshot()` returns falsy, `_current_classification` stays `None`). `status.automation_status()`
now distinguishes this: if `_startup_timer_fired` is `True` (the 5-minute suppression window has
elapsed) but `_current_classification` is still `None`, the status returns `"starting — waiting for
weather data"` instead of the generic `"starting — initializing"` — so this specific failure mode is
diagnosable from the status card alone next time, without needing the lock instrumentation at all.
See `status.automation_status()` in `status_live.py`.

**Test coverage:** `tests/test_nat_vent_activation.py::TestDecisionLockHolderTracking` — holder set
during a pass and cleared after, cleared even when the pass body raises, and a second (waiting) pass
can see the first pass's holder name while blocked.

---

### 9h. Fan/WHF FSM Extraction and Shadow-Diagnostic Coverage (Issue #731)

Same "pull the decision logic out into a pure, independently-testable module, wire it in behind a
per-engine authoritative flag, validate against a live shadow engine" pattern already applied to
nat-vent (`nat_vent_fsm.py`, Issue #633), door/window pause/grace (`door_window_fsm.py`, Issue #637),
and override/grace (`override_grace_fsm.py`, Issue #639) — see `docs/nat-vent-lifecycle-spec.md` for
the fullest write-up of that shared shape. `fan_fsm.py` is the fan/WHF subsystem's version, built in
9 phases across Issue #731. Full spec: `docs/fan-lifecycle-spec.md`.

**Composed, not flat, state.** Unlike the other 3 lifecycles, the fan/WHF subsystem does not collapse
to one enum. `fan_lifecycle.py`'s `FanLifecycleState` is a 5-axis composed dataclass — physical
(off/on/on-drift-suspected), override (none/active/active-remote-timer), cycling
(idle/active/suspended), HVAC ownership (none/suppressing), and toggle rate-limit
(not-deferred/deferred-activate/deferred-deactivate) — because a WHF can genuinely occupy several of
these independently at once (physically on, under manual override, owning HVAC suppression, AND
rate-limited against its next toggle, simultaneously). `fan_fsm.py`'s `FanFsmEventKind` has 16
members, one per real production entry point (`fan_owner.activate`, `fan_owner.deactivate`,
`fan_owner.reconcile`, `fan_owner.handle_fan_manual_override`, `fan_owner.clear_fan_override`,
`fan_owner.on_fan_turned_off`, its RF-timer-boundary coalesce branch, `fan_owner._clear_fan_flags_and_start_grace`,
`fan_owner._cycle_on`/`fan_owner._cycle_off`/`fan_owner.stop_min_runtime_cycles`, `fan_owner._reconcile_physical_drift`,
the thermo-backstop trio, `natural_vent.fan_thermostat_check`, and the WHF-suppression/-release pair) — matching
`override_grace_fsm.py`'s handler-triggered, dispatch-on-event-kind shape rather than nat-vent's
periodic, dispatch-on-current-state shape (fan/WHF is not re-evaluated on a fixed tick the way
nat-vent's gate/exit chain is).

**Wiring differs structurally from the other 3.** Nat-vent/door-window/override-grace's pure FSM
modules were never wired into either `AutomationEngine` instance — each stands apart as a third,
independently-tracked coordinator-level computation (`self._nat_vent_fsm_state` etc.), compared
against both the production and shadow engines' own legacy-derived states. `fan_fsm.py` is wired
directly *inside* `AutomationEngine` instead, through a single dispatch chokepoint,
`fan_owner.resolve_fan_fsm_state()`, called from every one of the 16 real entry points. Which code path a
given engine instance actually runs is gated by that engine's own `_fan_fsm_authoritative` boolean,
fixed once at construction (never toggled at runtime, matching Issue #729's "engine identity, not a
per-subsystem switch" simplification for the other 3 lifecycles): `False` for `_engine_a`/production
(legacy body runs, FSM is evaluated in parallel for audit-trail purposes only, never applied) and
`True` for `_engine_b`/shadow (the FSM's `to_state` is applied for real via `fan_owner._apply_fan_fsm_state()`,
writing back `fan_owner.active`/`fan_owner.override_active`/`fan_owner.min_runtime_active`/`fan_owner.pre_fan_hvac_mode`).
Both engines expose the same read-only `fan_owner.lifecycle_state` property (`derive_fan_lifecycle_state()`
over each engine's own live flags), so it is always safe to read either engine's current composed
state regardless of which code path produced it.

**Two intentionally-unreachable event kinds.** `fan_fsm.py`'s own module docstring documents that
`THERMO_BACKSTOP_TICK` and `THERMOSTAT_CHECK_TICK` deliberately never move `to_state` away from
`from_state` — both outcomes only inform a downstream routing decision (`natural_vent.exit_nat_vent()` /
`fan_owner.deactivate()` selection between several possible event types, HVAC-suppression-release
decisions) that this FSM's 5 composed axes cannot represent without duplicating logic that belongs
to those other functions — modeling a partial version of that routing here would risk exactly the
"sibling threshold drift" failure mode this codebase has hit repeatedly (Issues #400/#402/#417/#456/
#458). `thermostat_outcome`/`thermo_backstop_should_be_armed` are still populated on the returned
`FanTransition` for a future wired caller to act on; the composed state simply doesn't change for
these two kinds by design, not by omission.

**Shadow-diagnostic coverage: `fan_mirror` axis (no `fan_fsm` sibling).** `coordinator.py`'s
`_update_shadow_engine_diagnostic()` — the same wall-clock-debounced production/shadow comparison
that already tracks `mirror`/`fsm` (nat-vent), `door_window_mirror`/`door_window_fsm`, and
`override_grace_mirror`/`override_grace_fsm` — gained a 7th axis, `fan_mirror`, comparing
`self.automation_engine.fan_lifecycle_state` against `self.shadow_automation_engine.fan_lifecycle_state`
(joined into a single `"physical/override/cycling/hvac_ownership/rate_limit"` string, the same
joint-string convention `override_grace`'s `"confirm/grace"` state already uses). There is
deliberately **no** paired `fan_fsm` axis: for the other 3 lifecycles, that second axis compares
production against a free-standing third FSM computation the coordinator tracks itself
(`self._nat_vent_fsm_state` etc.) — a genuinely independent third opinion. Fan/WHF has no such
free-standing computation to compare against, because `_engine_b`'s own `fan_owner.lifecycle_state` IS the
FSM-derived state already (via `_fan_fsm_authoritative=True`, above) — a hypothetical `fan_fsm` axis
would always read identically to `fan_mirror` (both would be comparing production against the exact
same shadow-engine-computed value), carrying zero independent signal. `sensor.climate_advisor_shadow_engine_status`'s
`extra_state_attributes` exposes `fan_production_state`/`fan_shadow_state`/`fan_mirror_agrees`
alongside the existing 3 lifecycles' fields, plus a `debounce.fan_mirror` sub-dict matching the
existing per-axis shape (`disagreement_seconds`/`sustained`/`cumulative_seconds_today`).

**`fan_owner.activate`/`fan_owner.deactivate` shadow-coverage classification.** Both remain classified
`"internal"` (not `"mirrored"`) in `tests/test_shadow_engine_coverage.py`'s registry, same as before
this issue — `_sync_shadow_inputs()`'s raw-copy mechanism (not a `_mirror_to_shadow()` replay call
site) is the only coverage path for the flags these two methods write, because both are called from
inside the shadow engine's own `fan_owner.resolve_fan_fsm_state()` dispatch already (via
`_fan_fsm_authoritative=True`), not replayed a second time from the coordinator the way nat-vent's
mirrored methods are.

**No behavior change to production in this phase.** `_fan_fsm_authoritative=False` for `_engine_a`
for its whole lifetime — the legacy body of all 16 entry points still runs unconditionally and
unchanged; `fan_owner.resolve_fan_fsm_state()`'s FSM branch only ever executes for the shadow engine. Standalone
comparator tests (`test_fan_fsm_authoritative_compare.py`) and the combined-lifecycle comparator
(`test_combined_fsm_authoritative_compare.py`) both confirm zero divergence between legacy and FSM
outputs across the shared golden/pending scenario corpus.

---

### 9d. Reconciling the Setpoint-Override and Fan-Override Status Lines (Issue #495)

`status.automation_status()` and `status.next_action()` read two **independent** flags:
the setpoint-override confirmation window (`_override_confirm_pending`, set immediately on a
detected setpoint change, cleared only once PATH A's 10-minute confirm timer elapses) and the
fan-override grace (`_grace_active`, started immediately on a detected manual/remote WHF-on).
These can legitimately overlap — e.g. a user opens windows (triggering an external setpoint
change CA flags as pending confirmation) and then turns on the whole-house fan (starting its
own grace immediately, no confirmation delay).

Before this fix, `status.automation_status()` checked `_override_confirm_pending` (returning
`"override pending (confirming...)"`) but `status.next_action()` had no equivalent branch —
during the overlap window it fell through to the `_grace_active` check and returned `"Grace
period active — automation will resume shortly."`, describing the *fan's* grace as if it were
the still-unconfirmed setpoint override's own. The two dashboard lines then narrated two
different overrides as one. Fix: `status.next_action()` gained an `_override_confirm_pending`
branch, checked before `_grace_active` (mirroring `status.automation_status()`'s ordering),
that names a concurrent fan override honestly rather than conflating the two.

Display-only — the two override mechanisms (setpoint-confirm and fan-grace) remain independent;
this only makes what's already true readable on the dashboard.

**Test coverage:** `tests/test_coordinator.py::TestComputeNextAction` (`_make_ae_stub()` now also
defaults `_override_confirm_pending`/`fan_owner.override_active` to `False`, per the MagicMock-truthy
pitfall this project has hit before — see CLAUDE.md's async-mock testing rules).

**Superseded by Issue #527** — the branch-syncing fix above kept two functions manually in
agreement about mechanism state, but it didn't hold: a third function
(`status.next_automation_action()`) independently grew the same class of duplication, and
`status.next_action()`'s own mechanism-flag branches went on to shadow its real comfort
guidance. §9e documents the resolution: mechanism state (paused/grace/override/confirming) was
removed from `status.next_action()` and `status.next_automation_action()` entirely, not kept
in sync — it now lives only in `status.automation_status()`. The four-card ontology table this
established is also in `CLAUDE.md` under "Status Card Ontology."

### 9e. Status Card Ontology — Removing Mechanism Narration from Next User Action / Next Automation (Issue #527)

Three functions of the `status` part (`status_live.py`) feed the Status tab: `status.automation_status()` (Status card),
`status.next_action()` (Next User Action card), and `status.next_automation_action()` (Next
Automation + Automation Time cards). Each answers a different question, but `status.next_action()`
and `status.next_automation_action()` had each accumulated early-return branches that read
automation-mechanism flags (`is_paused_by_door`, `_grace_active`, `_override_confirm_pending`,
`_manual_override_active`) and returned mechanism text — duplicating `status.automation_status()`
and, in `status.next_action()`'s case, pre-empting its own real comfort guidance lower in the
function (unreachable whenever any of those flags was set).

**Fix:** those branches were deleted outright, not synced. `status.next_action()` now always
falls through to comfort-based guidance (window/fan direction checks, heating/cooling-needed
logic) regardless of pause/grace/override state — the guidance is correct independent of whether
the automation itself is currently paused. `status.next_automation_action()` now always falls
through to the real schedule-candidate list (briefing/wake/bedtime/pre-cool) for the same reason:
the plan is simply deferred until the mechanism state clears, not different.

Wording was also tightened to drop redundant "the AC/heater/automation is handling it" tails and
a stray "Automation active —" lead-in in the in-band fallback — these restated the Status card's
job (confirming the automation is active) inside a card whose job is comfort guidance. Away/vacation
occupancy messages became a small date-seeded rotating pool (`_AWAY_ACTION_MESSAGES`/
`_VACATION_ACTION_MESSAGES`, `_pick_daily_line()`) instead of one fixed sentence.

Also fixed in the same issue: `pause_suppressed_classification` (and a new
`pause_suppressed_classification_text`) were wired into `ClimateAdvisorStatusView` in `api.py` for
the first time — the field existed in `get_serializable_state()` (the Debug tab) and was
documented as a known gap in `KNOWN_FIXES[367]`, but had never been added to the actual Status API
response, so the frontend's `pause_suppressed_classification` check (in the classic dashboard, since removed) was
unreachable dead code (identical shape to the `nat_vent_active` gap fixed in the same PR as #367).

**Issue #620 follow-up:** the countdown/reason gap this ontology predicts — mechanism-state
detail belonging on the Status card and nowhere else — had one more instance: `status._grace_remaining()`
(added by #498, orphaned by #527's cleanup above since it was never re-homed) and
`_last_action_reason` were both already correctly shown on the **Debug tab**, but not on the
Status card itself. `status.automation_status()`'s grace-active branch appended both, e.g.
`"grace period (manual) — Fan cancel (user turned off) — ends 7:14 AM (18 min left)"`.

**Issue #625 follow-up (superseding the #620 wiring above):** appending the raw
`_last_action_reason` sentence turned out to be the wrong home for two reasons. First, for
fan-triggered grace periods (WHF manually turned on/off, CA-initiated WHF suppression) the
reason string duplicated what the Fan (WHF) card already says via `fan.whf_status()`
(e.g. Status: `"whole-house fan manually turned on — suppressing HVAC to prevent AC/fan
fighting"` vs. the Fan card's own `"running (manual override)"` + `"remote timer: 12h (ends
10:09 PM)"`), producing a long duplicated sentence. Second, for a manual thermostat override
(`_confirm_override()`, the "user turns off cooling at the wall unit" case) `_last_action_reason`
was never populated at all — `_confirm_override()` doesn't call `_record_action()` — so the
Status card showed a blank or, worse, a stale reason left over from some unrelated earlier
action.

The fix: `_start_grace_period(source, trigger=...)`'s existing `trigger` string (previously used
only for logging/event-payload correlation) is now retained as `AutomationEngine._last_grace_trigger`,
cleared alongside `_last_resume_source` in `_cancel_grace_timers()` and the restart/reset path.
`status.automation_status()`'s grace branch looks it up in a module-level `_GRACE_TRIGGER_LABELS`
dict (`coordinator.py`) to get a short (2-3 word) cause label — unmapped/unknown triggers fall
back to no cause segment rather than leaking a raw internal string onto the UI. `status._grace_remaining()`
was also reworked: instead of a "N min left" countdown, it now shows the **applied** duration
(from `_grace_duration_seconds`) alongside the end time — the same structural shape as the Fan
(WHF) card's own `"remote timer: 12h (ends 10:09 PM)"` line. Result:
`"grace period (manual) — WHF override — 12h (ends 10:09 PM)"` for the WHF case, and
`"grace period (manual) — thermostat override — 30 min (ends 7:14 AM)"` for the manual-override
case that previously showed nothing. The full free-text reason remains available on the Debug tab
(`_last_action_reason`), unaffected.

**Issue #860 follow-up (restart re-arm divergence):** the #625 duration line above assumes
`_grace_duration_seconds` and `fan_owner.remote_timer_hours` always describe the same
number. They usually do — on a fresh remote press both derive from `burst.timer_hours` — but
Issue #677's `fan_owner._reconcile_locked()` (HA-restart timer re-arm) deliberately sets them
apart: `_grace_duration_seconds` is set to the *remaining* time (needed to schedule the real
timer correctly), while `fan_owner.remote_timer_hours` keeps the *original* token (needed by Issue
#530's `fan_owner.timer_boundary_settle_until` session-identity matching). Post-restart, Status's
`"Xh (ends HH:MM)"` (from `_grace_duration_seconds`) and the Fan (WHF) card's
`"remote timer: Xh (ends HH:MM)"` (from `fan_owner.remote_timer_hours`) therefore showed the same end
time but two different durations for what the occupant understands as one timer. Fix:
`status.automation_status()`'s grace branch now omits its duration/end-time clause entirely
when `fan_owner.remote_timer_hours is not None`, leaving the Fan (WHF)/(HVAC) card as sole owner of
that number in this case. `tools/simulations/golden/issue_677_rf_timer_restart_resume.json` is the
scenario that establishes the backend re-arm behavior this display fix builds on; it asserts
backend event shape only, never dashboard text, and is unaffected by this fix.

**Test coverage:** `tests/test_coordinator.py::TestComputeNextAction` (paused/grace/override tests
renamed `test_next_action_*_does_not_preempt_schedule`, asserting the real guidance now surfaces
and the mechanism word does NOT appear), `tests/test_status_sensors.py::TestComputeNextAutomationAction`
(`test_paused_by_door_still_shows_real_next_step`, `test_grace_period_active_still_shows_real_next_step`),
`tests/test_status_sensors.py::TestGraceStatusNoLongerLeaksLastActionReason` and
`::TestFormatGraceRemaining` (Issue #625 — cause-label lookup, duration+end-time formatting,
confirms `_last_action_reason` never leaks onto Status),
`tests/test_grace_period_desired_state_integration.py::test_start_grace_period_stores_trigger_for_status_card`,
`tests/test_status_sensors.py::TestGraceStatusOmitsDurationWhenFanTimerActive` (Issue #860 —
reproduces the reported 10.0h/12h divergence and confirms the duration clause is omitted, plus
control tests proving `fan_off`/`physical_drift_correction`/no-remote-timer cases are unaffected).

### 9f. Timestamp-Correct Forecast-Curve Crossing Scan, and Predictive Next Automation Candidates (Issue #528)

**Bug:** `briefing.py`'s `_derive_warm_day_events()` — the function that derives WARM/MILD-day
window-close and reopen times shown in the daily briefing (§7) — paired the predicted-indoor and
predicted-outdoor forecast curves by **list index** (`zip(predicted_indoor, predicted_outdoor)`)
rather than by matching ISO timestamp. The two curves are built with different "now" filter
operators and, in production, at different times (indoor is cached from the last 30-min coordinator
cycle; outdoor is rebuilt fresh on every briefing send) — any drift between the two silently shifted
the pairing without either timestamp ever being cross-checked. This shipped whole-cloth with Issue
#518 (which fixed the two briefing surfaces *agreeing* with each other, not the derived values
themselves being correct) and had zero test coverage, since every existing test built both curves
starting at the same hour with the same length — i.e., perfectly aligned by construction. Live
production logs confirmed a real occurrence: a Warm 79°F day's briefing said "Close up at 8:00 AM"
and "Reopen windows around 2:00 PM," neither plausible relative to the same computation's own
5:30 PM `ceiling_breach_time`.

**Fix:** `find_temperature_crossing(indoor_curve, outdoor_curve, comparator, after=None)` in
`temperature.py` — aligns the two curves by building a `{ts: temp}` lookup from one and walking the
other, so an hour present in only one curve is skipped rather than mismatched against a neighboring
hour from the other. `comparator(ts, outdoor_temp, indoor_temp)` receives the timestamp (not just
the two temperatures) so time-of-day-aware conditions (e.g. a sleep-window-gated threshold) can be
expressed without a second scanning loop. `_derive_warm_day_events()`'s `nat_vent_cutoff` and
`recovery_time` (and, transitively, `any_nat_vent_window`) now go through this function instead of
the manual zip; `ceiling_breach_time` was never pairing-dependent (indoor-only) and is unchanged.
`recovery_time` was also added to the function's `_LOGGER.debug("WarmDayEvents: ...")` line — it was
the one field in that dict not logged, which is why this took live-log correlation across the other
three fields to catch instead of a direct log grep.

**Feature, built on the same primitive:** `status.next_automation_action()` gained three new
candidate types, none of which existed before this issue:
- **Nat-vent/WHF start prediction** — scans `self.predictions.last_predicted_indoor` against a freshly-built
  outdoor forecast curve (`_build_future_forecast_outdoor()`) using `decide_nat_vent_gate()` from
  `nat_vent_gate.py` as the comparator — the same pure, already-production-validated activation gate
  `natural_ventilation.py`'s `natural_vent.check_natural_vent_conditions()` calls (formerly differentially tested against
  `_nat_vent_may_reactivate()`, deleted in Issue #1142). **Not** `target_band.nat_vent_cycling_band()` — that function
  describes the fan's on/off cycling midpoint *while a session is already active* (its own docstring
  says so explicitly, and `natural_vent.nat_vent_temperature_check()` early-returns when inactive) — a materially
  different formula (no ceiling-margin/fan-mode/aggressive-savings awareness) that would have
  silently repeated this section's own bug class had it been used as the activation threshold. Gated
  on `openings.any_open()` (a sensor READS open, not dark) — nat-vent cannot start with everything
  closed, so the candidate never promises a time contingent on the occupant opening a window first.
  **Issue #1299:** the gate used to be `ae.is_paused_by_door or openings.any_open()`, so a pause held
  only by a dark sensor (last reading open, #1181) promised "Natural ventilation at HH:MM" that every
  start site refuses (`natural_vent.no_live_open_sensor_for_start()`, #1289). A window still inside its own delay
  still qualifies: its start comes at the delay's end, before any forecast-grid time the scan returns.
  Pinned by `tests/test_status_sensors.py::TestNatVentStartCandidate::test_absent_when_only_a_dark_window_holds_the_pause`
  and `tests_ha/test_card_nat_vent_dark_sensor_1299.py`.
- **WARM/MILD warm-day-event candidates** — the same `nat_vent_cutoff`/`ceiling_breach_time`/
  `recovery_time` computed above (now timestamp-correct) were originally surfaced as three
  candidates: "Close windows — outdoor no longer helping" / "AC turns on to hold the ceiling" /
  "Reopen windows — outdoor helping again," gated on `c.windows_recommended` and a forecast curve
  being available. **The `nat_vent_cutoff` ("Close windows...") and `recovery_time` ("Reopen
  windows...") candidates were removed by Issue #849**: both instructed the occupant to physically
  operate windows — an action CA has no actuator for — duplicating what Next User Action already
  says, in violation of the Status Card Ontology (CLAUDE.md, "Status Card Ontology" section). The
  `ceiling_breach_time` candidate ("AC turns on to hold the ceiling") is unaffected — it describes
  an automation-executed setpoint change and remains a valid Next Automation candidate.
- **HOT-day window-cooling opportunities** — **removed by Issue #849.** `classifier.py`'s static
  `window_opportunity_morning`/`_evening` fields had been surfaced here as "Morning/Evening window
  cooling opportunity" candidates in addition to their pre-existing use on the Next User Action
  card; despite being "[d]eliberately worded to avoid implying the automation opens the window
  itself," the candidates still instructed an occupant action on a card whose contract is
  automation-executed actions only, duplicating Next User Action. See CLAUDE.md's Status Card
  Ontology section for the corrected invariant: every Next Automation candidate must be an action
  CA itself performs, independent of wording or time treatment.

**Test coverage:** `tests/test_temperature.py::TestFindTemperatureCrossing` (alignment, `after`
boundary, comparator receiving `ts`); `tests/test_briefing.py::TestDeriveWarmDayEvents`
(`test_misaligned_curves_pair_by_timestamp_not_index`, `test_misaligned_curves_recovery_time_after_true_cutoff`
— both fail against the pre-fix zip-based implementation, confirmed by reverting locally before
merge); `tests/test_status_sensors.py::TestHotDayWindowOpportunityCandidates`,
`TestNatVentStartCandidate` (including `test_uses_real_gate_ceiling_margin_not_naive_midpoint`,
proving the real gate's formula is used, not the cycling-band midpoint), `TestWarmDayForecastEventCandidates`.

---

## 10. Door/Window HVAC Pause

| Step | Behavior |
|---|---|
| Sensor opens | Debounce timer starts (`DEFAULT_SENSOR_DEBOUNCE_SECONDS = 600s / 10 min` as of Issue #504 — was 300s/5min, configurable) |
| During debounce | No HVAC action taken |
| Debounce expires (sensor still open) | `_hvac_command_pending` set; HVAC mode saved as `pre_pause_mode`; HVAC set to `off`; notification sent |
| Grace period active at debounce expiry | Pause **blocked** — no HVAC change, log message only. **Exception (Issues #1172, #1201):** a grace that protects no heating/cooling change -- the occupant's thermostat-BLOWER override grace (`_last_grace_trigger == "fan_manual_override"`, `fan_owner.override_is_hvac_fan`) or a `fan_off` grace (`_last_grace_trigger == "fan_off"`), with no protected thermostat change; `AutomationEngine._grace_protects_no_hvac_on_change()` -- does **not** block the pause -- a blower press turns no heating/cooling on (owner rule 3), so after the sensor debounce HVAC goes off while the occupant's blower keeps running (Issue #1180: the fan override is untouched, no `set_fan_mode(auto)`). The grace-expiry re-pause and `_sync_paused_by_door_with_live_sensors()` never consulted a fan grace and already behave this way. The same holds for a `fan_off` grace in either supported fan mode (`hvac_fan`, `whole_house_fan`): stopping a fan turns no HVAC on, so the pause proceeds (HVAC off, `_paused_by_door`, `_pre_pause_mode` captured, normal notification) while the grace still keeps the FAN off -- the nat-vent start below the grace branch is refused explicitly while a `fan_off` grace runs (Issue #1006 contract). A manual/automation grace and the occupant's protected thermostat change still block as before. |
| HVAC already `off` at pause time | No HVAC command; the pause flag is still recorded (`_paused_with_hvac_already_off`) and `pre_pause_mode` is reset to `None` — nothing to restore at close (Issue #1132) |
| Pause Off fails or goes unconfirmed (Issue #1302) | Occupant: the thermostat refuses CA's Off (cloud blip) or does not answer within 10 s, and the AC/heat kept running into the open window until the next 30-minute cycle. The pause is still recorded (the window IS open; `pre_pause_mode` is what closing it restores), and `_arm_open_window_off_retry()` re-sends the Off from device state: 15 s, then 60 s, then 300 s after each attempt, only while `_paused_by_door` is set, the occupant does not own the thermostat (`_manual_change_protected()`), no fan session owns the HVAC (the #1288 rule-2 backstop covers that) and the thermostat still reads an active mode. Three re-sends at most; after that the 30-minute DEFER_PAUSED force-off keeps trying. Visible: a WARNING per attempt and one `hvac_mode_not_applied` (`kind: open_window_retry`) Activity row per chain, beside the once-per-episode `hvac_command_failed` incident. `FAILED` = refused/errored, still in the old mode. `UNCONFIRMED` = no answer in time, usually applied: the pause is kept and the re-send only fires if the thermostat still reads heat/cool (no row otherwise). `WHF_BLOCKED` is never returned for an Off. The status refreshes a failure requests also re-run the DEFER_PAUSED force-off within ~10 s, so a blip shorter than that already recovered; the re-send closes the gap for anything longer. The nat-vent exit hold (`_hold_thermostat_off_for_open_window()`) uses the same re-send. Issue #1307: so does the blower-ventilation Off in `natural_vent.apply_nat_vent_hvac_state()` (`hvac_fan`, window open), with `session="blower"`: it acts only while the blower nat-vent session is active, a monitored sensor is settled open, no whole-house fan owns the HVAC, the occupant does not own the thermostat and it still reads heat/cool (no pause is recorded there, so the pause guard cannot be used); the session ending (its own restore or the exit hold) ends the chain. The schedule is shared by `_schedule_hvac_resend()`. Tests: `tests_ha/test_failed_open_window_off_1302.py`. |
| Restore after the last window closes fails or goes unconfirmed (Issue #1308) | Occupant: they close the last window, Climate Advisor's restore of the AC/heat is refused (cloud blip) or not answered in 10 s, and Climate Advisor still started its 5-minute automation grace, so the AC/heat stayed off until the grace ended and a cycle ran. Owner decision 2026-11-03 ("retry, no grace"): `_start_automation_grace_unless_restore_unsent()` judges the restore by its LAST command (the comfort write after the blind mode restore). `FAILED`, or `UNCONFIRMED` with the thermostat not reading the restored mode (`_restore_landed()`: the newest commanded mode), keeps the restore in `_pending_restore` and re-sends it at 15 s, 60 s, 300 s (`_retry_restore()`: the selector comfort write when a classification is known, else the blind mode); the grace (`sensor_closed_resume` / `nat_vent_exit_resume`) starts only once it lands. What "pending" means: the door/window pause flags ARE cleared (the window is closed; a kept pause would let the 30-minute DEFER_PAUSED force Off fight the restore and the card would say paused behind closed windows); only the restore target and the grace trigger are held, in memory (a restart re-applies the plan, which is the same restore). The chain stops (nothing sent, no grace) when the occupant's change is protected (`_manual_change_protected()`, G3), a window is open again (`_paused_by_door` or a sensor settled open: the pause owns it), or a fan session owns the HVAC (nat-vent or WHF ownership); a write that lands meanwhile (the cycle's own) finishes it. After three re-sends it is dropped (G2) and the 30-minute cycle, unblocked by any grace, re-applies the plan. Visible: WARNING per attempt and one `hvac_mode_not_applied` (`kind: restore_retry`) Activity row per chain. Same hold for the whole-house fan release restores in `fan_owner.deactivate()` (stranded-suppression and normal branches; they start no grace, trigger None) -- a caller's follow-up comfort write that lands ends it, one that does not inherits it. Observe-only (`DRY_RUN`) is unchanged (#1300). Tests: `tests_ha/test_failed_resend_blower_restore_1307_1308.py`. Issue #1312 (owner decision 2026-11-03, "same as #1308"): a dashboard Resume whose restore comes back `FAILED`/`UNCONFIRMED` (not landed) still clears the pause, then re-sends the restore on the same chain (`kind="dashboard_resume"`) and starts the MANUAL `dashboard_resume` grace only once it lands; the API reply then says the restore is being re-sent (`restore_pending: true`), never "grace period started". While it is pending (and while the Resume's own restore is in flight) `apply_classification()` skips its cycle and `_sync_paused_by_door_with_live_sensors()` does not re-pause, as the grace would have; an open window does not stop this chain (the occupant resumed with it open), a pause recorded again or a protected occupant change does. #1306's observe-only branch is unchanged. (Issue #1313's re-send of the occupant's own mode on window close is gone: it served only a setpoint change while the thermostat is Off, which is ignored, Issue #1325.) Tests: `tests_ha/test_failed_resume_and_occupant_restore_1312_1313.py`. Issue #1314: a dashboard Resume is a recognised manual action, so for its whole `dashboard_resume` grace (and while its restore is pending) neither `_sync_paused_by_door_with_live_sensors()` nor `_apply_comfort_band()`'s open-window safety check re-pauses (`_dashboard_resume_holds_open_window()`); grace expiry re-pauses a window still open ([grace-periods-spec](grace-periods-spec.md)). |
| Pause decision vs. FSM (Issue #1132) | Whenever `handle_door_window_open()` falls through to pausing (nat-vent gate rejected, forecast-peak / thermal-floor guard skipped nat-vent, override/grace exemption fell through) the pause is **always recorded**: the SENSOR_OPENED FSM dispatch means "the caller chose to pause" from both NORMAL and GRACE origins (Issue #1142 removed the old `nat_vent_gate_ruled_out` flag; the FSM records the pause it is told about). A paused window whose nat-vent reactivation is refused by the fan (overridden / rate-limited, `natural_vent._nat_vent_activation_applied()` false) keeps the pause; it is cleared only when a nat-vent session is actually recorded. `pre_pause_mode` never outlives a recorded pause (see [grace-periods-spec.md](grace-periods-spec.md) § A Door/Window Pause Is Always Recorded) |
| Pause sub-state (Issue #1143) | The pause is recorded as active (`PAUSED_ACTIVE`, `_paused_with_hvac_already_off=False`) when CA itself turned a running heat/cool off for the window, and as idle (`PAUSED_IDLE`) only when HVAC was already off. The live thermostat mode cannot tell the two apart once CA has commanded it off, so the answer comes from CA's own record: on the SENSOR_OPENED dispatches that follow a pause action it is `_pause_for_door_window_action()`'s pre-command `hvac_already_off` (`DoorWindowFsmInputs.hvac_already_off`); when a grace period expires with the pause still on (`PAUSED_DURING_GRACE`) it is `not pre_pause_mode_active` (on the pause path `_pre_pause_mode` is set only when CA turned HVAC off; the nat-vent-exit pause also sets it from the live mode, but that event's transition reads the same live mode, so the two agree), so the sub-state survives grace expiry. Paths where CA has not yet commanded the pause (plain-GRACE expiry re-pause; SYNC_RECONCILE, which only the FSM model and its tests dispatch, since production re-checks go through `_pause_for_door_window()`) still use the live mode. An active pause lets the paused-by-door nat-vent reactivation branch of `natural_vent.check_natural_vent_conditions()` run when conditions later favour ventilation; that branch clears the pause flags (`_paused_by_door`, `_paused_entity`, `_pre_pause_mode`) when it starts the fan, which the idle-open path does not |
| One nat-vent start decision (Issues #1138, #1140, #1141; #1142) | Every site that can START nat-vent asks the nat-vent FSM (`_transition_from_inactive`), which refuses the start (`NatVentTransition.veto`, `to_state=INACTIVE`) when (1) **no working fan**: `fan_mode` is `disabled` (`nat_vent_gate.fan_available_for_nat_vent`) -- or the fan command comes back DISABLED/SUPPRESSED (`_NAT_VENT_NO_WORKING_FAN_RESULTS`; no session is recorded); (2) the **forecast-peak** guard (highest hourly forecast in the next 2 h > `comfort_cool + natural_vent_delta`); (3) the **heat-side guards** (Issue #1872, replacing the former medium/high-confidence `k_passive` thermal-floor guard; asked only when there is no cooling need: no cooling day, recent heating, floor imminent -- §17 "Start veto: the heat-side guards"). (2) and (3) are `nat_vent_gate.decide_nat_vent_start_veto`, supplied as `NatVentFsmInputs.start_veto` by `natural_vent.build_nat_vent_fsm_inputs(start_guards=True)` at every start profile (`natural_ventilation.py` `NAT_VENT_START_*`: window-open handler, grace-expiry re-check, idle-open re-entry, paused-by-door reactivation, routine re-check, plus the coordinator's "Next Automation" prediction) and re-evaluated every tick; startup adoption of an already-running fan and the exit chain pass no guards. A refused start leaves the open window to the normal pause path (household rule 3: HVAC stays paused while a window is open). The Activity Report claims a fan transition (`fan_mode_change`) only when the fan command actually executed. Nat-vent exit with the window still open records the door/window pause only after the fan-off ran (`natural_vent.end_nat_vent_session()` returns False for a deferred command; the retry tick or the window closing completes the exit), and a deferred fan-off with the sensors closed starts neither the comfort restore nor the `nat_vent_exit_resume` grace until the fan has stopped |
| All monitored sensors close | Restore HVAC to `pre_pause_mode`; restore comfort temperature; start **automation** grace period. Issue #1068: if there is no `pre_pause_mode` because a nat-vent exit (floor/ceiling) paused with the window still open and the thermostat Off (`_paused_entity == "nat-vent-exit"`), comfort is re-armed immediately via `_set_temperature_for_mode()` on the resolved band (heat at the floor, cool at the ceiling) instead of waiting up to ~30 min; the close handler does not arm a thermostat left Off for any other pause (the next periodic cycle behaves as before). Both paths share `_restore_comfort_after_door_window_close()`. Tests: `tests/test_nat_vent_exit_rearm.py`. |
| Contact sensor re-reports closed (closed->closed, or unavailable->closed, e.g. after an HA restart) | Skipped with a DEBUG line (Issue #1050, #1048 change 19) unless something could need clearing: a door pause, an active nat-vent session or a live fan session (`_paused_by_door`, `natural_vent.active`, `fan_owner.active`, `fan_owner.override_active`). `old_state=None` always proceeds, and open->unavailable is still processed. Before this, every sensor re-registering after a restart logged an identical "all sensors closed" row (~48 per restart in one household). `openings.state_is_open()` is the polarity-aware definition shared with `openings.is_open()`; an unavailable/unknown state is never open. Tests: `tests/test_door_window_restart_flood.py`. |

**Issue #504 — the same debounce timer also gates nat-vent idle_open reactivation:** `natural_vent.check_natural_vent_conditions()`'s idle_open branch (§12b, Issue #244/#402) used to react to a sensor's raw instantaneous open state with no settle time at all — a real incident showed a monitored contact sensor group bouncing open/closed 7 times in 28 seconds, and each open transition independently re-armed the whole-house fan before the very next close tore it down via `natural_vent.exit_nat_vent()`. The coordinator now exposes `_sensor_debounce_pending_callback` (reusing the same per-entity `openings.open_timers` this section describes — an entity is present in that dict for exactly the duration of its debounce window), and idle_open only reactivates once no currently-open monitored sensor still has a pending timer. Issue #244's actual scenario (a sensor open long past any debounce window, outdoor cooling later) is unaffected — by the time that case occurs the debounce timer has long since resolved regardless.

**Issue #1540 — a calling compressor does not block the idle-open gate:** `_idle_open` = sensor open AND settled AND no grace AND no reactivation lockout. The #244/#402 "HVAC not actively calling" condition is gone: with the opening settled, heat/cool running into it is what household rule 3 (#1142) forbids, so the nat-vent start decision (which still refuses an occupant override, `override_active`, and anything below the floor) decides. `hvac_calling` is still named in the skip log, but only beside a real blocker. Tests: `tests/test_open_window_calling_compressor_1540.py`, pending `issue_935_natvent_activation_rate_limited_retry`.

**Issue #1289 — the idle-open gate asks per sensor:** "is the house open?" needs only ONE sensor reading open past its OWN delay. `_idle_open` now reads `AutomationEngine._any_monitored_sensor_open_and_settled()` (`openings.any_open_and_settled()` = any sensor with `openings.is_open(s) and not openings.in_delay(s)`, wired as the `sensor_open_settled` callback) instead of `not _sensor_debounce_pending` house-wide, so a door opened briefly (inside its delay) no longer hides a window open for hours and free cooling restarts on schedule. A dark (unavailable/unknown) sensor never counts — it never STARTS the fan (Issue #1181); this is why the holding-based `openings.any_settled_open()` is not used here. The `sensor_debounce_pending` skip blocker now means "a sensor reads open but none is past its own delay". Without a coordinator the engine falls back to raw-open AND nothing pending house-wide. The same rule now guards the two START sites that act on an existing door/window pause, `natural_vent.check_natural_vent_conditions()`'s paused-by-door reactivation and the grace-expiry re-check (`_on_grace_expired()`'s `_will_start` prediction and `_re_pause_for_open_sensor()`'s activation): `natural_vent.no_live_open_sensor_for_start()` refuses the start when no sensor reads open past its own delay, so a pause held only by a dark sensor (last reading open), or a re-check run on the refresh of a door still inside its delay, keeps HVAC off but never starts the fan or blower (before: the blower started and the pause was cleared; the whole-house fan was stopped only by the #1144 sealed-house guard in `fan_owner.activate()`). Without a coordinator it never refuses (previous behavior). Pinned by `tests_ha/test_nat_vent_restart_second_door_1289.py` and `tests/test_open_and_settled_per_sensor_1289.py`. **Issue #1298:** the quiet-pause prediction `natural_vent.fan_session_about_to_take_over()` (scheduled-routine re-check / re-enable reconcile in `_sync_paused_by_door_with_live_sensors()` and the `_apply_comfort_band()` guard) uses the same predicate: when `natural_vent.no_live_open_sensor_for_start()` is True it predicts no take-over and the pause is announced ("HVAC paused" notice), because every start site would refuse. Before, a pause held only by a dark sensor (e.g. reconciled on leaving observe-only) was kept quiet for a fan that could never start. Pinned by `tests_ha/test_quiet_pause_dark_sensor_1298.py`.
| User manually turns HVAC on during pause | Clears pause state; starts **manual** grace period; manual override activated |
| User clicks "Resume HVAC (override pause)" button | Clears pause state; restores classification's recommended HVAC mode; starts **manual** grace period; status set to `"resumed — door/window override"` |
| Command-pending flags (`_hvac_command_pending`, `fan_owner.command_pending`, `_temp_command_pending`) | Each flag is set `True` immediately before the integration issues the corresponding service call and cleared after it completes. `_async_thermostat_changed()` checks **all three** flags: if any is `True`, the state change is treated as automation-issued and both the pause-path and normal-path override detection are suppressed. This compound check is required because automation sequences (e.g., nat vent exit) call `fan_owner.deactivate()` before `_set_hvac_mode()` — the fan command sets `fan_owner.command_pending` but `_hvac_command_pending` is still `False`. Checking only `_hvac_command_pending` bypasses the guard. `_hvac_command_time` records the timestamp of the last HVAC command for the secondary `manual_changes.is_recent_hvac_command()` timestamp guard. See §9b for the full guard specification. |

---

## 11. Grace Periods

| Type | Trigger | Default Duration | Configurable? | Effect | Notify on Expiry (default) |
|---|---|---|---|---|---|
| Manual | User overrides thermostat — mode change **or setpoint-only change** (v0.3.55+, Issue #197) — or clicks "Resume HVAC (override pause)" | `1800s` (30 min) | Yes — `CONF_MANUAL_GRACE_PERIOD` | Blocks door/window sensor from re-pausing HVAC; classification skips HVAC mode changes | Yes (`CONF_MANUAL_GRACE_NOTIFY = True`, Issue #282). Message: "Your manual thermostat override has expired. Climate Advisor has resumed automated control." |
| Automation | Climate Advisor resumes HVAC after all sensors close | `300s` (5 min) | Yes — `CONF_AUTOMATION_GRACE_PERIOD` | Blocks door/window sensor from immediately re-pausing HVAC | Yes (`CONF_AUTOMATION_GRACE_NOTIFY = True`) |

Only one grace timer of each type is active at a time; starting a new one cancels the previous.

**Grace expiry sensor re-check:** When either grace period expires, the system re-checks whether any monitored contact sensor is currently open. If one or more sensors are still open, HVAC is re-paused immediately (`_paused_by_door = True`, HVAC set to `off`) rather than restoring normal automation. This prevents the safety issue of running HVAC with a door or window open after the grace window closes. If instead the nat-vent reactivation gate is satisfied (sensor open but outdoor conditions now favor free cooling), `_re_pause_for_open_sensor()` activates nat-vent and clears `_paused_by_door` (Issue #637, v0.6.23) — matching every other nat-vent-activation call site, so the away/vacation setback guard and dashboard/API status don't keep reporting "paused by door" once nat-vent has taken over.

### Clean-Slate Override State on HA Restart (Issue #282 / #306)

CA always starts in full clean-slate automation mode after an HA restart. `restore_state()` does **not** restore override, grace, or pause state. All three categories are intentionally kept out of `get_serializable_state()` (override/grace since Issue #282; pause state since Issue #306).

**What is preserved across restarts:**

| Field | Preserved? | Notes |
|---|---|---|
| `_paused_by_door` | **No** | Cleared on restart (Issue #306). Open sensors are re-detected quickly via the state-change listener (entity transitions from `None` → `"on"` when HA reconnects); HVAC re-arms briefly and re-pauses after the configured debounce (default 5 min). |
| `_pre_pause_mode` | **No** | Cleared on restart (Issue #306). Re-captured when the re-detected open sensor triggers a fresh pause. |
| `fan_owner.active` | **Hint only** (Issue #327) | Preserved as a hint; overwritten or disregarded by the coalesce reconcile step (§9e) — does not gate any action on its own after restart |
| `fan_owner.override_active` | **No** (Issue #327) | Cleared on restart — clean slate. Coalesce re-derives fan ownership from live state. Previously preserved, which caused permanent override lockout when no grace-expiry timer was rescheduled. |
| `fan_owner.override_time` | **No** (Issue #327) | Cleared on restart |
| `fan_owner.pre_fan_hvac_mode` | Yes | HVAC mode captured before whole-house fan activation; still needed for HVAC restoration if coalesce decides to turn off a whole-house fan |
| `_last_action_time` / `_last_action_reason` | Yes | Last automation action metadata |
| `_occupancy_mode` | Yes | Current occupancy state |
| `_manual_override_active` | **No** | Cleared on restart — clean slate |
| `_grace_active` / `_grace_end_time` | **No** | Cleared on restart — clean slate |
| `_override_confirm_pending` | **No** | Cleared on restart — clean slate |
| `_manual_override_mode` / `_manual_override_time` | **No** | Cleared on restart |
| Occupant heat/cool change with a window open (Issue #1872) | **Yes, narrowly** | `manual_override_mode` / `_source` / `_time` are persisted while an override is active. `restore_state()` keeps the clean slate and stashes the change (`_stash_manual_override_rearm`, through `_persisted_manual_grace(state, "override_confirmed")`, which drops an expired grace). `_do_startup_coalesce()` re-arms override AND grace together (`rearm_manual_override_after_restart`, FSM event `OVERRIDE_RESTORED`, remaining grace time only) BEFORE its door/window decision, only if a monitored sensor reads open, the thermostat still shows the saved mode and the grace has time left; otherwise the clean slate stands. Occupant view: heating by hand with a window open, a restart no longer turns the heat off and starts the whole-house fan. A cool change takes the same path (owner: symmetric). |
| Heating runs of the last 6 h (Issue #1872) | Yes | `heating_runs` (`hvac_action` heating only); an open run is closed at the last time heating was seen. Read by the nat-vent start veto's recent-heating guard (§17). |

**Why pause state is not restored (Issue #306):** Persisting `_paused_by_door` risks leaving CA paused indefinitely if cloud services (weather, thermostat) reconnect slowly — the sensor may not fire a state-change callback unless it transitions away from `None`. Re-detecting via the normal `None → "on"` listener path is more reliable than trusting stale persisted state. The sensor entity registers quickly after HA startup, but the re-pause takes the configured debounce (default 5 min) before `handle_door_window_open()` fires. During that window HVAC briefly re-arms — a small trade-off that is strictly better than sitting paused indefinitely on a hot day. This matches the existing clean-slate policy for manual overrides and grace periods.

**A window already open BEFORE restart never fires that listener at all (Issue #523).** The `None → "on"` state-change listener only fires on a genuine transition — if the sensor was already `"on"` before HA restarted (the common case: the window was open, causing the "briefly re-arms" trade-off above, right when the restart happened), there is no transition for `openings._async_door_window_changed` to catch. `_do_startup_coalesce()`'s own raw `openings.is_open()` read at the 5-minute mark is the *only* mechanism that observes this case. Before this fix, `_do_startup_coalesce()` hand-rolled its own incomplete nat-vent gate purely to decide whether to call `handle_door_window_open()` at all — when that pre-check favored declining nat-vent (e.g. outdoor warmer than indoor), the call never happened, `_paused_by_door` was never (re)set, and `apply_classification()` armed a fresh comfort band against the still-open window. Fixed by having `_do_startup_coalesce()` delegate unconditionally to `handle_door_window_open()` whenever a sensor is open, letting it make the nat-vent-vs-pause decision with its own complete gate — the same single source of truth the normal runtime path already uses. A second, compounding gap: `handle_door_window_open()`'s pause branch only ever set `_paused_by_door=True` when the current HVAC mode was not already `"off"` — exactly the state `_do_startup_coalesce()` finds after a restart where the window was already open (HVAC had already been paused/suppressed before the restart). Both `handle_door_window_open()` and `_re_pause_for_open_sensor()` now share a `_pause_for_door_window()` helper that sets the flag in both branches (mode-change or not), closing a drift the two call sites already had once (`_re_pause_for_open_sensor()`, added in #47, already got this right; the older `handle_door_window_open()` never did).

**Settling window:** the coordinator starts with `_startup_coalesce_active = True` and `_do_startup_coalesce()` delays the first full automation evaluation by 5 minutes (`STARTUP_COALESCE_SECONDS`, Issue #321) to let the thermostat and HA state settle before CA takes any HVAC action. This replaces the role previously played by persisted override state in preventing false automations after restart.

### Startup Coalescing Window — Occupant Changes Are Not Supported (owner decision, Issue #1235)

The 5-minute window after HA starts (`STARTUP_COALESCE_SECONDS` = 300 s, gated by
`coordinator._startup_coalesce_active`, Issue #321) exists so the system can **calm down and become stable** before
Climate Advisor acts: entities re-register, cloud integrations reconnect, restored states are replaced by live ones.
**Changing the thermostat or a fan during this window is not supported, and what happens is the intended behaviour:**

| When | What Climate Advisor does |
|---|---|
| During the window: thermostat mode / setpoint / `fan_mode` change | `_async_thermostat_changed()` returns early — no override, no confirm-pending, no grace, nothing deferred |
| During the window: equipment starts or stops (`hvac_action` edge) | Still tracked: runtime timer and heat/cool observation follow the real edge (`day_record.async_follow_run()` runs before the return, Issue #1286). An equipment edge is not an occupant change. |
| During the window: fan entity or RF-remote press | Dropped by `_suppress_during_startup_coalescing()` (#491); the remote's timestamp is still recorded (#1198) |
| Coalesce end (`_do_startup_coalesce()`) | `apply_classification()` applies the day's plan (a mode/setpoint set during the window is replaced, with no override and no notice); `fan_owner.reconcile()` decides from the live fan state |
| After coalesce end | Occupant changes are detected normally (override, confirm window, grace) |

**Simulator (Issue #1291):** the harness's `simulate_restart` event opens this window and also ends it as production
does: a 300 s virtual timer sets `_startup_timer_fired` and runs the real `_do_startup_coalesce()` behind the same gate
(`_startup_coalesce_active` and a classification; with no classification it re-checks every 30 min, the refresh
interval). Before, nothing ended it, so generated days with a restart ignored every later occupant thermostat change.
Pinned by `tests/test_sim_harness_restart_coalesce_1291.py`. The harness's own start-up (a coordinator scenario without
`skip_startup_coalesce`) ends its window the same way, 300 s after the coordinator starts (one second before the first
event), through the same helper `build_coordinator.arm_startup_coalesce_end()` (Issue #1297). Coalescing runs at most
once per window: an explicit `startup_coalesce` event that comes first ends the window and the timer's gate is false;
one that comes at or after the timer's instant is a no-op. Pinned by `tests/test_sim_harness_initial_coalesce_1297.py`.
Issue #1337: production's own refresh now coalesces with no forecast too (`_run_weather_independent_cycle()`, so a
restart during a weather outage ends its window at +300 s). The Tier A helper still owns the window's end and cancels
production's own 300 s timer (`_startup_coalesce_timer_cancel`): at a simulated restart that timer belongs to the old
instance, which production cancels on unload. The real-HA tier (`tests_ha/realha_session.py`) had the same gap: its
house has no weather entity, so before #1337 the refresh the real 300 s timer requests never reached the gate. The adapter
completes that gate after every real refresh (and re-checks every 30 min with no classification, as the periodic
refresh is cancelled there), so the initial start and every `simulate_restart` end their window at +300 s; an explicit
`startup_coalesce` event after the timer's coalesce is a no-op (Issue #1309). Pinned by
`tests_ha/test_restart_coalesce_ends_1309.py` (a change at +60 s is overwritten, one at +400 s is an override).
The multi-zone harness (`build_headless_multi_zone()` / `setup_entry_like_ha()`, which runs the real
`async_setup_entry`) arms the same `arm_startup_coalesce_end()` for every zone it sets up, including a reload; the
cancel joins the instance's `_unsub_listeners`, so shutdown/unload drops it as production drops its timer, and a
shut-down instance never coalesces (Issue #1317). Pinned by `tests/test_sim_harness_multi_zone_coalesce_1317.py`.

**Do not "fix" this by tracking or replaying state changes made during the window** (owner, Issue #1235: "if we
start tracking state changes during the coalescing period we create new mistakes and problems"). A change seen
during the window cannot be told apart reliably from restart artifacts (restored-vs-live differences, availability
recovery, late echoes of CA's own commands); that is the #321 failure (a spurious 30-minute grace after every
restart) the window was built to prevent. Issue #1235 proposed deferred detection at coalesce end and was closed as
intended behaviour. An occupant who wants a different setting right after a restart changes it again after the window.

**The one exception is safety, not ownership.** The rule-2 WHF/HVAC mutex still runs during the window and uses
`whf_safety._occupant_fan_on_at()` / `whf_safety._occupant_hvac_on_at()` (#1144) only to decide which of
two devices running together is newer, so the WHF and HVAC never run together. Those stamps never create an override.

**History:** the old "Startup Override Logic" table (heat on a cool day → "Manual override set", Issue #42,
`_check_startup_override`) was deleted in b17104d (Issue #321, v0.4.18); a restart never creates an override.
`_first_run` still exists but only gates the coordinator's first-update bookkeeping; the occupant-change gate is
`_startup_coalesce_active`. Pinned by `tests/test_startup_coalesce.py::test_no_override_during_coalesce_window`.

**Just after the window: the echo guards, not coalescing (traced for #1235 observation A).** Coalesce end makes two
thermostat writes: `apply_classification()` inside `_do_startup_coalesce()` (t = 0), then the
`async_request_refresh()` that `_do_startup_coalesce()` schedules as it returns. HA's refresh debouncer runs it about
10 s later, and its regular-cycle `apply_classification()` writes the setpoint again, even when nothing changed.
Each write stamps `_hvac_command_time` and `_temp_command_time`, and the recent-command guards in
`_async_thermostat_changed()` ([§9b guard table](#_is_expected_confirmation-issue-269-bug-a)) then treat an occupant
change as CA's own echo:

| Occupant change after coalesce end (real HA, 1 s clock) | Guard | Measured result |
|---|---|---|
| Mode, 0–2 s or 10–12 s after | `manual_changes.is_recent_hvac_command()` default 3 s | Not detected at once; since Issues #1612/#1613 re-checked about 4 s later (`manual_changes._note_dropped_change()`) and detected like any other change (before: the comfort-edge selector restored the plan's mode about 2.5 min later) |
| Mode, 3–9 s, or from 13 s | — | Detected: override, confirm window, grace |
| Setpoint, 0–39 s after | `manual_changes.is_recent_hvac_command(30)` / `manual_changes.is_recent_temp_command(30)` | Not detected at once. A change before the +10 s write is overwritten by it (the thermostat no longer shows it, so nothing is re-checked); since Issue #1613 a later one is re-checked once the 30 s guards clear and detected (before: CA's next 30-min cycle restored the plan's setpoint with no override and no notice). Not re-checked inside a CA fan-command window (a thermostat may restore its program setpoint after a fan command) |
| Setpoint, from 41 s | — | Detected, unless it is CA's own write reported late (Issue #1232: the value CA wrote, or its HA Context, for 180 s after each write, is recognised as CA's echo) |
| Thermostat `fan_mode` (blower, `hvac_fan`) | `manual_changes.is_recent_hvac_command(30)`, and `_is_expected_confirmation` (the 120 s "thermostat in CA's last commanded mode" window) | Measured (Issue #1613): not detected at once; re-checked until both windows clear (up to about 2 min) and then detected. Not re-checked inside a CA fan-command window (it may be CA's own blower echo) |

None of this is specific to restarts: the same 3 s (mode) and 30 s (setpoint, blower) windows follow **every** CA
climate write, including the setpoint re-affirmed each 30-minute cycle. They exist because a thermostat reports
CA's own command back asynchronously. The Issue #1109 command context cannot replace them, because a non-matching
context proves nothing on a polling cloud thermostat (owner decision D6). The two writes at coalesce end only put two
of these windows back to back, about 40 s for a setpoint change. Every guard dates from the original design
(#42/#47, #220, #321), so this is not a regression. Probe: real-HA `house.restart(settle=False)` with
`tests_ha/house/builder.SIM_STEP` patched to 1 s; see the 30 s-slice pitfall in
[DEVELOPMENT.md](DEVELOPMENT.md#real-ha-tier-the-house-markers-revert-proof-snapshots-step-2-issue-1127).

### PATH B Notification — Transient Thermostat Adjustment (Issue #200)

When the thermostat self-reverts to the expected mode within the `CONF_OVERRIDE_CONFIRM_PERIOD` confirmation window (PATH B — `override_self_resolved`), a user notification is sent:

> "Brief thermostat adjustment detected — treated as transient. Climate Advisor continues normal operation."

This informs the occupant that a brief thermostat blip was observed but was not treated as an intentional override. No grace period starts; normal automation resumes immediately. Notification is sent only when a notify service is configured.

For the full confirmation-window state machine (PATH A vs PATH B), see [Grace Periods Spec — Override Confirmation Delay](grace-periods-spec.md#override-confirmation-delay).

### Second Override During Active Grace (Issue #201)

If the user changes the thermostat to a **different mode** while `_manual_override_active = True` (i.e., a grace period is already running), the engine treats this as a new, distinct override:

1. The current override and grace timer are cleared via `clear_manual_override()`.
2. A new 10-minute `CONF_OVERRIDE_CONFIRM_PERIOD` confirmation window starts for the new mode.
3. If the new mode is still divergent after the confirmation window (PATH A), a fresh 30-minute grace period begins.

This prevents the scenario where an occupant makes two sequential manual adjustments and the second one is silently ignored because grace from the first is still active. The net effect is that the latest user intent always wins: CA monitors the newest mode change with a fresh confirmation window.

**Invariant:** only one confirmation window is active at a time. Starting a new window cancels the previous one (via `clear_manual_override()` then `start_override_confirmation()`).

---

## 12. Revisit Mechanism

After any HVAC action (mode change or temperature set), the coordinator calls `_schedule_revisit()`, which posts a delayed `async_request_refresh()` for 5 minutes later (`REVISIT_DELAY_SECONDS = 300`). When the refresh fires, the full automation evaluation runs again — including re-checking eligibility for the economizer, any pending pre-conditioning, and the current occupancy and time context.

If that re-evaluation results in another HVAC action, `_schedule_revisit()` is called again, scheduling yet another follow-up 5 minutes out. The loop terminates naturally when an evaluation pass finds no action is needed. There is no explicit iteration cap; the exit condition is that the system has reached a stable state.

This mechanism ensures that a multi-step transition (for example: economizer detects indoor temp still high after fan activation, then re-evaluates whether to switch to Phase 1 AC assist) converges without requiring a separate scheduling path for each step. It also catches edge cases where conditions change in the minutes immediately following an automated action (e.g., a window is closed just after the economizer activated).

Only one pending revisit is active at a time. If `_schedule_revisit()` is called while a revisit is already scheduled, the previous scheduled call is cancelled and replaced by the new one.

---

## 13. Logging Level

**Issue #585 superseded the original #37 rationale below.** Issue #37 promoted routine HVAC-action log statements to `_LOGGER.warning()` purely so they'd survive HA's default (unconfigured) log level for custom components — a visibility hack, not a statement about severity. That conflated "needs to be visible" with "something is wrong." `WARNING` is reserved for an actual anomaly, a value clamped or overridden by a guard, or a safety guard firing that would otherwise leave the HVAC in an unexpected state (see `docs/06-LOGGING-GUIDELINES.md` §Level Semantics, and CLAUDE.md's Observability Requirements). A routine, correctly-executed mode change, setpoint write, classification application, override acceptance, or fan activation is not a malfunction, regardless of how visible operators want it — so as of #585 these all log at `_LOGGER.info()`:

- `_set_hvac_mode()` — successful mode writes. The guard-blocked branch when the whole-house fan owns the thermostat (`_log_whf_write_blocked()`) also logs at `INFO` since Issue #874: the block is the mutex working, not an anomaly (see "Structural WHF/AC Mutual Exclusion" above)
- `_set_temperature()` — successful setpoint writes; its WHF guard-blocked branch goes through the same `_log_whf_write_blocked()` at `INFO` (Issue #874)
- `_record_action()` — action history bookkeeping
- `apply_classification()` — day classification application announcement, and its door/window-pause `DEFER_PAUSED` branch (the pause holding HVAC off as designed)
- `start_override_confirmation()` / `_confirm_override_action()` — override detected/confirmed/activated (the system correctly deferring to the user, not an error)
- Nat-vent/WHF manual-override conflict stand-downs (3 call sites) — correct conflict resolution
- Bedtime/morning-wakeup pending-override clearing — routine lifecycle transitions
- Fan activate/deactivate (WHF and HVAC fan-only), including the RF-remote-timer suppress/force cases (Issues #486/#748) — the mutex/timer logic working as designed is not a malfunction

**Still `WARNING`, because these describe an actual anomaly, a guard clamping/overriding a write, or a safety condition:** invalid occupancy mode input; a stale `fan_owner.override_active` flag being corrected; `_apply_comfort_band()`'s own door/window choke-point guard refusing to arm an active mode; a rejected setpoint write being retried; a nat-vent session force-closed due to an internal flag/sensor mismatch; a pre-cool target clamped to the comfort floor; a pre-cool overshoot below `comfort_heat`; a stale nat-vent FSM decision caught and corrected; a WHF control/physical-state disagreement being forced back into sync; a confirmed physical fan-state drift; a non-numeric sensor state; and `handle_occupancy_away()`'s "no day classification available" skip. Each of these is either malformed/missing input, an internal state inconsistency being corrected, or a guard actively preventing/clamping a write — genuinely warning-worthy, independent of HA's default log-viewer behavior.

Routine diagnostic messages (coordinator polling, entity state reads, skip-due-to-grace-period notices) remain at `_LOGGER.debug()` and are suppressed under normal operation.

**Visibility note:** the AI Investigator's SYSTEM LOG RECORDS block (`log_capture.py`) captures WARNING+ only, so the reclassified lines above no longer appear there — visibility is instead provided by the (deduplicated) Activity Timeline and the dashboard's Activity Record tab, both of which read `coordinator._event_log` directly, independent of Python log level. An install with an existing `logger:` override at info/debug for `custom_components.climate_advisor` sees no change in Settings → System → Logs either way — level is a filter threshold, not a data-loss operation.

---

## 14. "Prefer Savings Over Comfort" (aggressive_savings)

`aggressive_savings` currently affects three systems, each independently. Every fan-mode-scoped row below applies **only** to `FAN_MODE_HVAC` installs (the thermostat's own fan-only circulation, which coexists with the compressor) — it does **not** apply to a real whole-house fan (`FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`), which is always mutually exclusive with the compressor regardless of this flag. See §9 (Fan Archetype Behavioral Contract, Issue #277) for the underlying mutual-exclusion contract.

| System | Fan-mode scope | Normal (False) | Savings (True) |
|---|---|---|---|
| Everyday comfort band | All fan modes / no fan involved | `select_comfort_band()` holds `[comfort_heat, comfort_cool]` for Home/Guest, occupied+awake | Widens both edges by `CEILING_ESCALATION_SAVINGS_MARGIN_F` (2.0°F): `[comfort_heat − 2, comfort_cool + 2]` (`automation.py:375`) |
| Nat-vent ceiling-escalation threshold | `FAN_MODE_HVAC` only — `_ceiling_threshold()` returns `None` for `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH` while a window is open or no sensors are configured (no ceiling-based handoff concept for a running WHF); with sensors configured and all closed the ODE ceiling guard treats the home like `FAN_MODE_HVAC` (Issue #1093) | Escalates to active cooling once indoor crosses `comfort_cool` | Escalates once indoor crosses `comfort_cool + CEILING_ESCALATION_SAVINGS_MARGIN_F`; since Issue #1093 the ODE ceiling guard's breach scan, lead time and cool setpoint use that same savings ceiling (see §6c) |
| Nat-vent HVAC state (Issue #1142: AC assist removed) | `FAN_MODE_HVAC` only — a no-op for `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`/`DISABLED` | Thermostat Off while the blower ventilates; "close the windows" push if indoor exceeds `comfort_cool` | No band arm at all — floor protection comes solely from `decide_nat_vent_exit()`'s `COMFORT_FLOOR` exit (`automation.py:9709-9809`, Issue #843) |

**Economizer — not currently a distinct effect (corrected; a prior version of this table described stale pre-FSM behavior).** `decide_economizer_transition()` (`economizer_gate.py`) does select a `MAINTAIN`-vs-`COOL_DOWN` phase based on `aggressive_savings`, but both phases call the identical `fan_owner.activate()` action in the current FSM-authoritative path (`automation.py:11040-11067`); `window_cooling._apply_economizer_fsm_state()` only writes internal tracking flags, never a direct HVAC/band command. Whatever compressor activity happens during the economizer is governed entirely by the everyday comfort band row above, not by anything specific to the economizer's own phase. If a real behavioral difference is later added here, update this section with the specific mechanism and its fan-mode scope — do not describe it generically.

---

## 15. Defaults Reference

Complete list of all constants from `const.py` that affect runtime behavior.

| Constant Name | Default Value | Unit | Description |
|---|---|---|---|
| `DEFAULT_COMFORT_HEAT` | `70` | °F | Heating target when home/comfort |
| `DEFAULT_COMFORT_COOL` | `74` | °F | Cooling target when home/comfort |
| `DEFAULT_SETBACK_HEAT` | `60` | °F | Heating target when away |
| `DEFAULT_SETBACK_COOL` | `80` | °F | Cooling target when away |
| `DEFAULT_SLEEP_HEAT` | `64` | °F | Bedtime heating target when `sleep_heat` is not saved (#101) |
| `DEFAULT_SLEEP_COOL` | `72` | °F | Bedtime cooling target when `sleep_cool` is not saved (#101) |
| `THRESHOLD_HOT` | `85` | °F | today_high threshold for `hot` day type |
| `THRESHOLD_WARM` | `75` | °F | today_high threshold for `warm` day type |
| `THRESHOLD_MILD` | `60` | °F | today_high threshold for `mild` day type |
| `THRESHOLD_COOL` | `45` | °F | today_high threshold for `cool` day type |
| `TREND_THRESHOLD_SIGNIFICANT` | `10` | °F | avg_delta magnitude for significant trend |
| `TREND_THRESHOLD_MODERATE` | `5` | °F | avg_delta magnitude for moderate trend |
| `VACATION_SETBACK_EXTRA` | `3` | °F | Extra setback depth beyond normal away setback during vacation |
| `DEFAULT_SENSOR_DEBOUNCE_SECONDS` | `600` | seconds (10 min, Issue #504 — was 300s/5min) | Door/window sensor state must hold steady this long before Climate Advisor reacts — HVAC pause/resume, or nat-vent/WHF/HVAC-fan engage/exit |
| `DEFAULT_MANUAL_GRACE_SECONDS` | `1800` | seconds (30 min) | Duration of manual grace period after user override |
| `DEFAULT_AUTOMATION_GRACE_SECONDS` | `300` | seconds (5 min) | Duration of automation grace period after HVAC resumes |
| `DEFAULT_OVERRIDE_CONFIRM_SECONDS` | `600` | seconds (10 min) | Debounce window between detecting a thermostat mode change and formally accepting it as a manual override. During this window `apply_classification()` is blocked. Transient glitches (thermostat restart, HA echo) that resolve within the window are discarded without starting a grace period. Set to 0 to confirm overrides immediately. See [Grace Periods Spec — Override Confirmation Delay](grace-periods-spec.md#override-confirmation-delay). |
| `ECONOMIZER_TEMP_DELTA` | `3` | °F | Outdoor temp must be within this delta of comfort_cool for economizer eligibility |
| `ECONOMIZER_MORNING_START_HOUR` | `6` | hour (24h) | Economizer morning window start |
| `ECONOMIZER_MORNING_END_HOUR` | `9` | hour (24h) | Economizer morning window end |
| `ECONOMIZER_EVENING_START_HOUR` | `17` | hour (24h) | Economizer evening window start (5 PM) |
| `ECONOMIZER_EVENING_END_HOUR` | `24` | hour (24h) | Economizer evening window end (midnight) |
| `WARM_WINDOW_OPEN_HOUR` | `6` | hour (24h) | Warm-day window open time |
| `WARM_WINDOW_CLOSE_HOUR` | `10` | hour (24h) | Warm-day window close time |
| `REVISIT_DELAY_SECONDS` | `300` | seconds (5 min) | Follow-up re-evaluation delay after any HVAC action |
| `OCCUPANCY_SETBACK_MINUTES` | `15` | minutes | Delay before applying away setback temperature after departure |
| `MAX_CONTINUOUS_RUNTIME_HOURS` | `3` | hours | Reserved — maximum continuous HVAC runtime guard |
| `SUGGESTION_COOLDOWN_DAYS` | `7` | days | Not read by the code: an acknowledged suggestion is held back 30 days, a dismissed one stays dismissed (05 §Suggestion Lifecycle) |
| `MIN_DATA_POINTS_FOR_SUGGESTION` | `14` | data points | Learning engine: minimum records before generating suggestions |
| `COMPLIANCE_THRESHOLD_LOW` | `0.3` | ratio | Learning engine: below 30% compliance triggers a suggestion |
| `COMPLIANCE_THRESHOLD_HIGH` | `0.8` | ratio | Learning engine: above 80% compliance means advice is working |
| `DEFAULT_FAN_MODE` | `disabled` | — | Fan control default (no fan control) |
| `DEFAULT_SETBACK_DEPTH_F` | `4` | °F | Used only by the v15 migration, to fill in a missing `sleep_heat` as `comfort_heat − 4°F` |
| `DEFAULT_SETBACK_DEPTH_COOL_F` | `3` | °F | Used only by the v15 migration, to fill in a missing `sleep_cool` as `comfort_cool + 3°F` |
| cycle model constants (`THERMAL_CYCLE_*` in `const.py`) | see §5e-vi | — | Issues #1512/#1516: the pooled cycle model's gates, prior and evidence displacement (`THERMAL_EVIDENCE_*`), listed in the §5e-vi tables; the per-run `THERMAL_HVAC_RUN_MIN_MINUTES` is retired |
| `THERMAL_OBS_KIND_CAPS` | passive 80, vent_window 40, vent_fan 30, solar 20, heat 10, cool 10, other 10 | observations | Issue #1523: each kind's share of `THERMAL_OBS_CAP` (200); only a kind's own newer observations push its oldest out, nothing leaves with time. (`THERMAL_RATE_HALF_LIFE_DAYS`, 21 days, retired by #1523: the ageing weight halves per `THERMAL_EVIDENCE_HALF_N` newer observations instead) |
| `THERMAL_LEGACY_OBS_WEIGHT` | `0.25` | — | Added Issue #1512: weight multiplier of legacy observations (no `method` key) in the ageing median |
| `THERMAL_SAMPLE_INTERVAL_SECONDS` | `60` | seconds | Active-phase HVAC sampling cadence (ungated; all polls recorded) |
| `THERMAL_MAX_ACTIVE_SAMPLES` | `120` | samples | Cap on active-phase samples (2 hours at 60s cadence) |
| `THERMAL_MIN_R_SQUARED` | `0.2` | — | Minimum R² for k_passive OLS regression to accept an observation |
| `THERMAL_MIN_POST_HEAT_SAMPLES` | `4` | samples | Only the default sample floor of `compute_k_passive` now (Issue #1512: HVAC runs have no post-heat phase) |
| `THERMAL_HVAC_MIN_SIGNAL_F` | `0.5` | °F | Retired as a rate gate (Issues #1512/#1516): the cycle model's gate is three sensor steps of reading movement. Kept for older callers (Issue #130 D23) |
| `THERMAL_K_PASSIVE_MIN` | `-0.5` | hr⁻¹ | Sanity lower bound for k_passive (very leaky envelope) |
| `THERMAL_K_PASSIVE_MAX` | `-0.001` | hr⁻¹ | Sanity upper bound for k_passive (very well insulated) |
| `THERMAL_K_ACTIVE_HEAT_MIN` | `0.5` | °F/hr | Minimum credible HVAC heating contribution |
| `THERMAL_K_ACTIVE_HEAT_MAX` | `15.0` | °F/hr | Maximum credible HVAC heating contribution |
| `THERMAL_K_ACTIVE_COOL_MIN` | `-15.0` | °F/hr | Maximum credible HVAC cooling contribution (magnitude) |
| `THERMAL_K_ACTIVE_COOL_MAX` | `-0.5` | °F/hr | Minimum credible HVAC cooling contribution (magnitude) |
| `THERMAL_DECAY_MAX_WINDOW_MINUTES` | `60` | minutes | Wall-clock limit before `vent_window_decay` / `vent_fan_decay` abandon (H4) |
| `THERMAL_ROLLING_WINDOW_MINUTES` | `30` | minutes | Rolling commit+restart interval for all four non-HVAC decay types (H2) |
| `THERMAL_ROLLING_MIN_DELTA_T_F` | `0.2` | °F | Minimum total indoor ΔT to commit a short rolling window (H2 ΔT guard) |
| `THERMAL_PASSIVE_SAMPLE_INTERVAL_S` | `300` | seconds (5 min) | Sample gate for `passive_decay`, `vent_window_decay`, and `vent_fan_decay` (H1) |
| `THERMAL_VENT_MIN_SAMPLES` | `20` | observations | Min committed samples for `vent_window_decay` / `vent_fan_decay` to populate `k_vent_window` / `k_vent_fan` (Issue #587) |
| `THERMAL_VENT_MIN_SIGNAL_F` | `0.3` | °F | Min \|T_indoor − T_outdoor\| for `vent_window_decay` / `vent_fan_decay` commit (Issue #587) |
| `THERMAL_SOLAR_SAMPLE_INTERVAL_S` | `300` | seconds (5 min) | Sample gate for `solar_gain` (H1) |
| `THERMAL_SOLAR_FACTOR_MIN_RANGE` | `0.30` | — | Minimum solar_factor range (max−min) across vent_window_decay samples to trigger 2-param OLS (Issue #126) |

**User-facing config keys** (set via config flow, stored in the config entry):

| Config Key | Default | Description |
|---|---|---|
| `temp_unit` | `fahrenheit` | Temperature unit for display and input (`fahrenheit` or `celsius`). All internal calculations use Fahrenheit as the canonical unit; this setting controls conversion at the HA boundary (inbound sensor readings and outbound thermostat setpoints) and the display unit in briefings and logs. |

**AI settings** (set via config flow, affect AI feature behavior):

| Constant Name | Default Value | Unit | Description |
|---|---|---|---|
| `DEFAULT_AI_ENABLED` | `False` | — | AI features disabled by default; user must opt in |
| `DEFAULT_AI_AUTO_REQUESTS_PER_DAY` | `5` | requests/day | Maximum automated AI requests per day |
| `DEFAULT_AI_MANUAL_REQUESTS_PER_DAY` | `20` | requests/day | Maximum user-triggered AI requests per day |
| `AI_CIRCUIT_BREAKER_THRESHOLD` | `5` | failures | Consecutive failures before the circuit breaker trips |
| `AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS` | `300` | seconds (5 min) | Cooldown duration after circuit breaker trips before retrying |
| `AI_REQUEST_HISTORY_CAP` | `50` | entries | Maximum in-memory request history entries (prevents unbounded growth) |

**Fan state tracking fields** (runtime coordinator state, not configurable constants):

| Field | Initial Value | Description |
|---|---|---|
| `fan_owner.active` | `False` | Whether the integration currently has the fan on |
| `fan_owner.on_since` | `None` | UTC timestamp of last fan activation by the integration |
| `fan_owner.override_active` | `False` | Whether a user manual fan override is in effect |
| `fan_owner.override_time` | `None` | UTC timestamp of when the fan override was detected |
| `fan_owner.command_pending` | `False` | Set during integration-issued fan commands to suppress false override detection |
| `fan_owner.command_time` | `None` | UTC timestamp of the most recent `fan_owner.activate()` / `fan_owner.deactivate()` call; read by `fan.is_recent_command()` |
| `fan_owner.pre_fan_hvac_mode` | `None` | HVAC mode captured before whole-house fan activation; restored on deactivation (`FAN_MODE_WHOLE_HOUSE` / `both` only) |

---

## 16. Planned Window Period

`_is_within_planned_window_period()` is a predicate in `AutomationEngine` that returns `True` when opening sensors should be treated as expected — because the current classification recommends opening windows right now.

### The Three Conditions

All three must be true simultaneously for the check to return `True`:

| # | Condition | Details |
|---|---|---|
| 1 | `windows_recommended == True` | The classifier's shared outside-air rule (Issue #1211) on a `warm` or `mild` day, then the live outdoor gate |
| 2 | Current local time is within the recommended open window | `warm`: 6:00 AM – 10:00 AM; `mild`: 10:00 AM – 5:00 PM (constants: `WARM_WINDOW_OPEN_HOUR`, `WARM_WINDOW_CLOSE_HOUR`, `MILD_WINDOW_OPEN_HOUR`, `MILD_WINDOW_CLOSE_HOUR`) — but see the ODE-cutoff override note below; these static hours are only the fallback bound |
| 3 | HVAC mode is `off` | The classification itself set HVAC to `off` for warm/mild days — if HVAC is running (e.g. classification changed to cool/heat), normal pause rules apply |

**Condition #2's real close bound (Issues #817, #1218/#1231):** the static
`WARM_WINDOW_CLOSE_HOUR`/`MILD_WINDOW_CLOSE_HOUR` in the table above is a fallback only. The predicate compares
**dated** datetimes (`open_dt <= now <= close_dt`, the upper bound inclusive), where `open_dt` is today at
`window_open_time` and `close_dt` comes from `nat_vent_plan.effective_window_close()` — the same helper the
briefing uses, so the period and the briefed close time cannot disagree:

| State of `self._nat_vent_cutoff` (set by `apply_classification()` from `window_advice.plan`) | Close used |
|---|---|
| `nat_vent_cutoff_already_reached` is True (the forward-only scan found the crossing already behind us; the cutoff is only the next grid point after "now") | The period has **ended** — the predicate returns False |
| Dated another day than now (e.g. tomorrow 11:00 or 16:00) | Today's static close (`window_close_time`) |
| Dated today | The cutoff |
| None | Today's static close; False when there is none |

Before #1231 the predicate used `cutoff.time()` and ignored the already-reached flag, so a cutoff that kept
sliding to the next grid point held the period open for hours past the briefed close (production logged
"Planned window period ended" at 20:02 for a 17:00 close), the Status card kept saying "windows open (as
planned)", and the background open-window pause was skipped; a cutoff dated tomorrow also ended today's period
early or kept it open. `apply_classification()` now takes `nat_vent_cutoff_already_reached` (stored as
`self._nat_vent_cutoff_already_reached`) and all 7 production call sites pass both the cutoff and the flag: 4 in
`coordinator.py`, the engine's own re-assert, the grace-expiry re-apply (`_apply_current_scheduled_state()`) and the
cancel-override follow-up in `api.py`. The last two used to pass neither, which reset the engine to the static
close and re-opened a period the plan had already ended, for up to one 30-minute cycle; an AST test now requires
every production call to carry both. The held plan (`_stabilize_cutoff_reason()`, §6d) holds the flag
together with the cutoff it describes.

**What #869 does and does not stabilize:** the sustain-confirm (`_stabilize_cutoff_reason()`, §6d)
only holds the cutoff/reason/evening-open trio while a cutoff-*reason* flip is pending (90 s). It does not
freeze the cutoff time against ordinary recomputes, and the already-reached flag is not held. The earlier claim
here that the control boundary "no longer flickers" was therefore too strong: the boundary still follows the
latest accepted plan (a genuine ODE change moves it). Latching a per-day close, a drift-proof live recompute and
regenerate-on-change are Issue #1230.

### What It Suppresses

Issue #1211 (A3, owner decision O8b) narrowed this: the planned window is **no longer an exemption in the door/window event handlers**.

- **Door/window open (after the debounce) inside the period:** `handle_door_window_open()` runs the nat-vent entry gate itself. Gate passes → nat-vent starts from the handler (before, it returned silently and nat-vent started only through the next coordinator refresh: the comfort-band guard paused, then the paused re-activation started it — observed 14.5 minutes late with the AC cooling into the open window). Gate refuses (no working fan, indoor not above the floor, outdoor not cooler, hvac_fan above the ceiling, …) → the handler **pauses right there**. The hvac_fan "above the ceiling → wait" refusal, rule 2 (`fan_owner.owns_hvac`) and the manual-override / fan-off-hold protections are unchanged (they run before this point).
- **Grace expiry and `_re_pause_for_open_sensor()`:** the planned-window branch is gone; a sensor still open at expiry is re-paused or handed to nat-vent by the nested gate.
- **Still exempt:** the lazy `_sync_paused_by_door_with_live_sensors()` reconcile (no event, no occupant action) does not pause for an open sensor inside the period. Because the period ends silently (clock past the close time, or the flag cleared by the live gate / a reclassification), `consume_planned_window_exit_edge()` reports the active → inactive edge from the 5-minute tick and from the gate, and `async_sync_after_planned_window_exit()` then runs that same pause-only reconcile (owner decision O4: no wait for the next 30-minute cycle).

Natural ventilation is never suppressed by the planned window (matrix rows C2/C5, golden mild_all_day_nat_vent_only). Goldens `mild_day_planned_window_no_fan_pauses`, `warm_day_planned_window_no_fan_pauses` and `grace_window_period_no_fan_pauses_once` were renamed to say what they test now and assert `paused` for a no-fan install; the fan-configured twins are pending `*_planned_window_natvent_start_1211`.

### Where It Is Checked

| Call site | Purpose |
|---|---|
| `_sync_paused_by_door_with_live_sensors()` (automation.py) | The one remaining exemption: the lazy reconcile does not pause for an open sensor inside the period (the 600 s open-window pause) |
| `handle_door_window_open()` (automation.py) | Log line only ("Door/window open ... during planned window period — running the nat-vent gate"); since #1211 it does not exempt — the nat-vent gate decides, pausing when it refuses |
| Door/window FSM input (automation.py, `within_planned_window=`, consumed by `door_window_fsm.py`) | The FSM twin of the predicate, passed on each decision |
| `consume_planned_window_exit_edge()` / `async_sync_after_planned_window_exit()` (automation.py; driven by the coordinator's 5-minute tick and the outdoor-temp path) | Reports the active -> inactive edge once and runs the pause-only reconcile so a window left open past the close is paused immediately |
| `status.automation_status()` (status_live.py) | Returns `"windows open (as planned)"` when inside the period and a sensor is open |

`_grace_expired()`, `_re_pause_for_open_sensor()` and `status.next_automation_action()` no longer read the
predicate (the first two lost their planned-window branch in #1211; the next-action card has its own gate).

---

## 17. Natural Ventilation

### Philosophy

Natural ventilation is the cheap path. When outdoor air is cooler than indoor air, pulling it through an open door or window moves heat out of the house at zero energy cost. Running the HVAC system to achieve the same result burns electricity or gas. Climate Advisor treats outdoor air as a free resource to be used whenever three conditions are simultaneously true: the airflow is directionally beneficial, the house has not yet reached the comfort floor, and the outdoor air is not too warm to be useful. When any of those conditions fails, the system either suspends ventilation (if outdoor conditions have temporarily turned unfavorable) or restores heating (if the comfort floor has been reached). HVAC resumes only when outdoor air stops being the better option.

### Activation Conditions

All four must be true simultaneously for natural ventilation to activate.

| Condition | Guard | Rationale |
|---|---|---|
| `outdoor_temp < indoor_temp` | Directional — outdoor must be cooler than indoor | Pulling in warmer air heats the house instead of cooling it; nat vent would work against the goal |
| `indoor_temp > comfort_heat` | Floor guard | If indoor is already at or below the comfort floor, nat vent would immediately trigger a comfort-floor exit — no benefit from activating first |
| `outdoor_temp < comfort_cool + nat_vent_delta` | Ceiling | Outdoor air too warm (even for transitional cooling) should not enter; `nat_vent_delta` provides a configurable tolerance band above `comfort_cool` |
| At least one door/window sensor open | Physical prerequisite | Natural ventilation requires an open path for airflow |

When all conditions are met: the comfort band **stays armed** (HVAC is **not** set to `off` — Issue #249; the thermostat self-arbitrates with the open window), the fan is activated (per the configured `fan_mode`), and `natural_vent.active` is set to `True`. Activation is gated on **fan configuration + temperature, not occupancy** — a configured fan is the user's opt-in to fan-assisted ventilation, so nat-vent runs for free cooling home or away (#231 handles the comfort-ceiling exit so an empty home is not over-cooled); a user opts out of nat-vent by not configuring a fan.

### Exit Hierarchy

Exit conditions are evaluated in priority order on every continuous-monitoring check (`natural_vent.check_natural_vent_conditions()`). The highest-priority matching condition wins.

| Priority | Trigger | Condition | Action | Event emitted | Notes |
|---|---|---|---|---|---|
| 1 | All monitored sensors close | — | Exit nat vent; resume HVAC from current classification | — | — |
| 2 | `indoor_temp ≤ comfort_heat` (daytime) or `indoor_temp ≤ sleep_heat − hysteresis` (sleep window) | — | Exit; restore heat mode at the applicable floor temperature | `nat_vent_comfort_floor_exit` (Issue #1268: `hvac_restore` = `{mode, outcome, held_reason?}` -- what the exit actually wrote, from `_last_mode_write`; `held_reason` `window_open` (window still open, thermostat held Off), `occupant_change` (occupant's change kept), `fan_off_pending` (fan-off deferred by the 5-minute floor; the retry's row reports the restore). Emitted after the restore. Issue #1605: the slow-loop comfort-floor exit now goes through `natural_vent.exit_nat_vent()` too (`replay_pre_fan_mode=False` with a classification, so the selector alone writes the mode, #1066 F4); a deferred fan-off there no longer restores or starts the `nat_vent_exit_resume` grace while the fan runs (#1141 rule). Replaces `hvac_mode_restored`, which held the day label, not what was written; old rows still render it.) | Sleep-window variant: `sleep_heat − hysteresis` is one step below the cycling-off threshold, so the session ends only after the fan has already paused — see Fan Cycling section below |
| 3 | `outdoor_temp ≥ indoor_temp` | — | Exit to paused state; fan off; start hysteresis lockout timer | `nat_vent_outdoor_rise_exit` | — |
| 4 | `outdoor_temp > comfort_cool + nat_vent_delta` | — | Exit to paused state; fan off | — | — |

**Priority 1 (sensor closes)** always wins. When the physical path for airflow is closed, nat vent ends immediately regardless of outdoor temperature comparisons. This priority's actual implementation is `handle_all_doors_windows_closed()`, a separate sensor-close listener — **not** `natural_vent.check_natural_vent_conditions()`. Until Issue #418, it did not route through `natural_vent.exit_nat_vent()` (see below) at all; it hand-rolled a classification-aware immediate re-arm (comfort band for warm/mild days, direct mode restore for hot days) that finished before returning. Issue #418 unified it with the other exit sites, trading that instant re-arm for the same eventual state reached via the generic restore + grace period (`_apply_current_scheduled_state()` → `apply_classification()`, up to `DEFAULT_AUTOMATION_GRACE_SECONDS` = 5 min later) — an accepted, deliberate tradeoff for full unification, not a correctness gap.

**Priority 2 (comfort floor)** restores heat rather than simply pausing. During the daytime, the exit fires at `comfort_heat`; during the sleep window it fires at `sleep_heat − hysteresis` (one step below the cycling-off threshold). In both cases the right action is to restore heat, not wait for outdoor conditions to change. The sleep-window threshold is deliberately set below the cycling-off point so the fan can complete a graceful pause at `sleep_heat` before the session ends.

**Priority 3 (outdoor warms above indoor)** starts a hysteresis lockout timer (see Re-activation section below). Without this lockout, the system would oscillate at thermal equilibrium: outdoor rises above indoor → exit → cooling resumes → outdoor drops below indoor → re-activate → repeat.

**Duplicate floor check — keep in sync (Issue #402):** `natural_vent.fan_thermostat_check()` (called on every thermostat temperature tick, far more frequently than this 30-min-cycle function) implements its own independent copy of the Priority 2 comfort-floor exit, using the same sleep-aware formula. This exists because `natural_vent.fan_thermostat_check()` needs to react between classification cycles for the tick-level safety net it's designed for (Issue #327). Issue #374 updated `natural_vent.check_natural_vent_conditions()`'s copy to be sleep-aware but missed `natural_vent.fan_thermostat_check()`'s copy, which caused nat-vent to be permanently stopped at the flat `comfort_heat` floor every night regardless of sleep window — because the more-frequent tick-level check always won the race before the correct sleep-window cycling ever got a chance to run. Any future change to the Priority 2 floor formula must be applied to both functions.

**Unified exit handoff — `natural_vent.exit_nat_vent()` (Issue #411, extended by Issue #418):** Every real nat-vent exit path now hands off through one function, `natural_vent.exit_nat_vent(self, *, reason: str, set_outdoor_exit_time: bool = False) -> None`, instead of each call site independently deciding whether to restore HVAC or pause. `natural_vent.exit_nat_vent()` clears `natural_vent.active`, then checks the monitored sensor state itself: if a sensor is still open, it pauses (`fan_owner.deactivate(restore_hvac=False)`, sets `_paused_by_door=True`, captures `_pre_pause_mode`) rather than restoring HVAC into an open window; if sensors are closed, it restores HVAC (`fan_owner.deactivate(restore_hvac=True)`, the default) and starts a grace period. Only outdoor-reversal call sites pass `set_outdoor_exit_time=True`, since only that lockout timer (`natural_vent.outdoor_exit_time`, consumed by the reactivation gate below) depends on it.

Call sites unified so far:
- Priority 2 comfort-floor hard exit, Priority 3 outdoor-rise exit (`natural_vent.check_natural_vent_conditions()`), and `apply_classification()`'s proactive/predictive floor exit — unified in Issue #411. Before that fix, the proactive/predictive exit hand-rolled its own restore (`_set_hvac_mode(c.hvac_mode)` using the day classification's mode, regardless of sensor state) on top of `fan_owner.deactivate()`'s already-correct restore, and never checked whether a monitored door/window sensor was still open — producing a contradictory log narrative (nat-vent "exiting" and re-entering repeatedly for hours) when a window stayed open overnight.
- Priority 1 sensor-all-close (`handle_all_doors_windows_closed()`) and the fast-loop mirror of the Priority 3 outdoor-rise exit inside `natural_vent.fan_thermostat_check()`'s Check 1 — unified in Issue #418. The fast-loop site had a live bug before this fix: it set `_paused_by_door=True` but called `fan_owner.deactivate()` with the default `restore_hvac=True`, restoring HVAC into a window it had just marked as "still open" — the exact contradiction `natural_vent.exit_nat_vent()` exists to prevent — and never captured `_pre_pause_mode` or checked whether a sensor was genuinely still open. The sensor-all-close site's tradeoff is described above (Priority 1 note).

Away-mode ceiling exit is intentionally **not** routed through `natural_vent.exit_nat_vent()` — it has no pause/grace state machine and remains a separate, simpler path by design.

**`natural_vent.end_nat_vent_session()` — sole writer of the session flags, gated on the fan command's actual result (Issue #931):** `natural_vent.exit_nat_vent()` itself, plus 8 other sites that hand-write the same "clear `natural_vent.active`/`natural_vent.soft_start` in connection with a fan-stop command" pattern (the Priority-2/3 exit bypass branches inside `natural_vent.check_natural_vent_conditions()` and `natural_vent.nat_vent_temperature_check()`, bedtime's two no-op branches, the ceiling escalation guard, and the manual-override-conflict standdown path below, `natural_vent.stand_down_whf_for_override_conflict()`), used to clear these flags **unconditionally** — before, or independent of, whether the paired `fan_owner.deactivate()` call actually turned the fan off. If that command came back `RATE_LIMITED_NEW`/`RATE_LIMITED_DUP` (the 300s anti-cycling floor from Issue #641), the fan stayed physically running but the flags said the session had ended — and since `natural_vent.nat_vent_temperature_check()` (the one function that retries a stalled pause) opens with `if not natural_vent.active: return`, nothing ever tried again. A live incident let a WHF run 2.5 hours past its overnight floor this way, confirmed via production logs and the real power-detect entity's history.

All 9 sites now funnel through one method:

```python
def end_nat_vent_session(self, result: FanCommandResult) -> None:
    if result in (FanCommandResult.RATE_LIMITED_NEW, FanCommandResult.RATE_LIMITED_DUP):
        return  # command never reached the fan — leave the session active for retry
    self.active = False
    self.soft_start = False
```

Each caller captures the `FanCommandResult` from its own `fan_owner.deactivate()` call and passes it to `natural_vent.end_nat_vent_session()` immediately after the command resolves — never before. A rate-limited/deferred result leaves the session flags untouched, so `natural_vent.nat_vent_temperature_check()` keeps evaluating (and retrying the stop) on every subsequent tick instead of going silent; only a real, executed stop actually ends the session. A grep-based test guard (`tests/test_end_nat_vent_session.py::TestEndNatVentSessionIsSoleWriter`) asserts exactly 3 raw `natural_vent.active = False` assignments remain in `automation.py`: the one inside `natural_vent.end_nat_vent_session()` itself, the fan-reconcile "no fan running" site (clears the flag to match reality — no command is in flight to race with, a different situation from this bug), and `fan_owner._clear_fan_flags_and_start_grace()`'s `preserve_nat_vent_session` gate (a general-purpose reset helper whose callers explicitly decide whether to preserve the session, not tied to one command's result). A future call site hand-writing a 4th raw assignment fails this test instead of silently reintroducing the bug.

**`natural_vent.apply_nat_vent_fsm_state_after_activation()` — entry-side mirror of `natural_vent.end_nat_vent_session()`, opposite fallback state (Issue #706 Bug F, widened by Issue #935):** All 6 production call sites that compute a nat-vent FSM `to_state` decision, then `await fan_owner.activate(...)` — a real event-loop yield point — under `_decision_lock`/`_decision_pass`, apply that pre-await decision through this one choke point rather than writing `natural_vent.active`/`natural_vent.soft_start` directly. `fan_owner.activate()`'s returned `FanCommandResult` decides whether the pre-await `to_state` is still trustworthy:

```python
def apply_nat_vent_fsm_state_after_activation(
    self, to_state: NatVentLifecycleState, activation_result: FanCommandResult
) -> None:
    if activation_result in (
        FanCommandResult.OVERRIDDEN,
        FanCommandResult.RATE_LIMITED_NEW,
        FanCommandResult.RATE_LIMITED_DUP,
    ):
        self._apply_nat_vent_fsm_state(NatVentLifecycleState.INACTIVE)
    else:
        self._apply_nat_vent_fsm_state(to_state)
```

`OVERRIDDEN` (Bug F, Issue #706) means a manual override arrived during the await and rejected the real command — the pre-await decision is definitively stale. `RATE_LIMITED_NEW`/`RATE_LIMITED_DUP` (Issue #935) mean the Issue #641 anti-cycling floor deferred the fan-ON command by up to 5 minutes instead of issuing it now — the command never reached the fan either. In both cases `INACTIVE` is applied instead of the stale `ACTIVE_FULL_GATE`/`ACTIVE_SOFT_START` decision.

This is the **mirror image of `natural_vent.end_nat_vent_session()` above, with the opposite correct fallback state** — do not copy that method's "preserve on rate-limit" pattern here:
- **Exit side (`natural_vent.end_nat_vent_session()`, #931):** a rate-limited *stop* command means the fan is still physically running, so the session flags must stay **active** — `natural_vent.nat_vent_temperature_check()`'s per-tick retry loop (gated on `if not natural_vent.active: return`) needs the flag True to keep trying to stop it.
- **Entry side (`natural_vent.apply_nat_vent_fsm_state_after_activation()`, #935):** a rate-limited *start* command means the fan was never actually told to turn on, so the session flags must go **inactive** — the idle-open re-evaluation loop (`handle_door_window_open()`'s idle-open re-entry, `natural_vent.check_natural_vent_conditions()`'s comfort-ceiling re-entry, both gated on `not natural_vent.active`) needs the flag False to retry activation on its own next cycle. Applying the stale `ACTIVE_*` state instead left the status page claiming nat-vent was running while the fan command was still pending, with nothing left to retry it once the cooldown cleared.

Before Issue #935, a 6th call site (`_re_pause_for_open_sensor()`'s grace-expiry reactivation branch) hand-wrote `natural_vent.active = True` directly after its own `await fan_owner.activate(...)`, bypassing this choke point entirely — the same class of gap Issue #931 fixed on the exit side for 8 hand-rolled sites. It is now routed through `natural_vent.apply_nat_vent_fsm_state_after_activation()` like the other 5 sites.

#### Mirrored onto the economizer (Issue #936)

The economizer's `window_cooling._check()`/`window_cooling.end()` pair had the identical two gaps on its own activate/deactivate flow — a pre-await FSM-state write on activation, an unconditional flag-clear on deactivation. Fixed by `window_cooling._apply_economizer_fsm_state_after_activation()` (direct mirror of `natural_vent.apply_nat_vent_fsm_state_after_activation()` above) and a gated `window_cooling.end()` (direct mirror of `natural_vent.end_nat_vent_session()` above), same fallback-state reasoning per side. See `docs/economizer-lifecycle-spec.md`'s [Rate-Limit / Override Symmetry section](economizer-lifecycle-spec.md#rate-limit--override-symmetry-issue-936-mirrors-931935) for the full writeup — not duplicated here to avoid the two specs drifting out of sync.

#### Observe-only fan commands record nothing (Issue #1304)

With automation switched off (`dry_run`), `fan_owner.activate()` and `fan_owner.deactivate()` send nothing and now return `FanCommandResult.DRY_RUN` (before: `EXECUTED`, so every caller recorded a start or stop that never happened -- nat-vent sessions started and ended "on paper" and the ODE ceiling guard wrote "Nat-vent escalated to AC -- nat-vent ended, AC armed" with nothing sent). Owner decision 2026-11-03 ("no paper sessions"), same rule as #1293/#1295/#1301. Every caller treats `DRY_RUN` as "nothing happened":

- **Starts** (window open, idle-open / soft-start re-entry, paused reactivation, grace-expiry recheck, economizer, min-runtime cycle): `DRY_RUN` is in `_NAT_VENT_ACTIVATION_NOT_APPLIED` and `_FAN_START_NOT_APPLIED_RESULTS` and in the economizer's not-applied set, so no session is recorded (INACTIVE), a door/window pause recorded with automation on is kept, and no `sensor_opened` "natural_ventilation", `nat_vent_soft_start_entered` or `nat_vent_reactivated_while_paused` row is written. The window-open handler returns without pausing (Climate Advisor would have ventilated; the pause would be `DRY_RUN` too).
- **Stops** (`natural_vent.exit_nat_vent()`'s three branches, comfort-floor and away-ceiling exits, bedtime, manual-override stand-down, indoor-blind stop, ceiling escalation, economizer off, min-runtime off): `natural_vent.end_nat_vent_session()` keeps the session (returns False), no exit/escalation/cycling row, no restore, no grace, no pause. The fan is really still running, so the house picture stays right. `natural_vent.exit_nat_vent()`'s sensors-closed branch arms the #1195 closed-exit retry (below), which re-asks every 5 min (`DRY_RUN` again while observe-only, logged at DEBUG) and ends a blower session within 5 min of re-enabling; a whole-house fan is stopped sooner by the WHF safety check (`trigger=automation_enabled`, sealed house). With a window open the slow-loop tick re-runs the exit after re-enabling. The #1296 re-enable refresh sees the kept session and defers to it (DEFER_NAT_VENT) until that exit runs.
- **Ceiling escalation**: in observe-only no `nat_vent_ceiling_escalation` row at all (the AC is never armed there, #1301); INFO `[DRY RUN] ODE ceiling guard would end nat-vent and escalate to AC`. Note: with any fan configured `apply_classification()` returns at DEFER_NAT_VENT while a session is live (#1142 D7), so this branch is reached with a session recorded only when no fan is configured.
- **A fan observed off is recorded off (Issue #1311).** The fan reconcile's "no-fan" branch (fan physically off, e.g. it stopped by itself and its off event was missed) is bookkeeping, not a command: in observe-only it sets `fan_owner.active = False` before its `fan_owner.deactivate()` call, which then takes the already-inactive branch and releases the fan's HVAC ownership as #1305 decided (restore `DRY_RUN`, nothing sent, no row; INFO `[DRY RUN] Fan reconcile: fan observed off while recorded running`). Before, the `DRY_RUN` return skipped it: the fan stayed "running" on paper and after re-enable the next start read ALREADY_IN_STATE with the fan off. With automation on `fan_owner.active` is left for the normal path (`fan_deactivated`, #949). Test: `tests_ha/test_observe_only_fan_stops_unseen_1311.py`.
- **A fan CA does not own is neither stopped nor adopted on paper (Issues #1499, #1501).** The fan reconcile's turn-off branch (fan running without warrant) used to set `fan_owner.active = True` for a moment so `fan_owner.deactivate()` would act on it; in observe-only the stop came back `DRY_RUN`, which keeps the flags (#1304), so the fan stayed "running" on paper: fan card "active", a false `whf_sealed_observe_notified` alert, a `nat_vent_reconcile_exit` row, the #790 lockout, the #446 cooldown, and a turn-off on re-enable. Now, with `dry_run` and `fan_owner.active` False, the branch returns first (INFO `[DRY RUN] Fan reconcile: would stop a fan Climate Advisor does not own`); a session CA really started still goes to `natural_vent.exit_nat_vent()` and is kept. The mirror, the adopt-on branch (fan running, nat-vent warranted), returns the same way when no nat-vent session is recorded (INFO `[DRY RUN] Fan reconcile: would adopt the running fan`), so no session, `fan_activated` row or backstop is recorded for a fan CA is not managing. On re-enable the WHF safety check (sealed house) or the next reconcile decides for real. Tests: `tests_ha/test_whf_reconcile_1499_1500.py`, `tests/test_whf_reconcile_generated_day_1499.py`.
- `[DRY RUN] Would activate/deactivate fan -- <reason>` logs at INFO once per caller per 30 min, then DEBUG (observe-only re-asks every tick now that no paper session stops it).

Before #1304 the observe-only nat-vent exit with a window open (#1295) and the observe-only stranded restore (#1305) were reached through paper sessions; a session really started with automation on keeps the thermostat Off (WHF suppression, or the blower's open-window Off hold), so #1295's `DRY_RUN` hold branch is now defense in depth. Tests: `tests_ha/test_observe_only_no_paper_sessions_1304.py`, `tests_ha/test_observe_only_nat_vent_exit_1295.py`, `tests/test_ceiling_escalation_observe_only_1304.py`.

**Closed-window exit deferred by the toggle floor is retried (Issue #1195).** `natural_vent.exit_nat_vent()`'s sensors-closed branch keeps the session when the fan-off is rate-limited (#931/#1141), which is right: the fan is still on. For a whole-house fan the sealed-house enforcer (#1144, run right after `handle_all_doors_windows_closed()`) then stops it, bypassing the floor. For an `hvac_fan` blower nothing re-ran the exit: "all closed" is not an exit reason in `decide_nat_vent_exit()` and the slow-loop tick (`natural_vent.check_natural_vent_conditions()`) only runs while a sensor is open, so a blower started less than 5 minutes before the windows closed ran on with Status "nat-vent" until an unrelated exit condition fired (hours, on a mild night). The deferral now arms `natural_vent._nat_vent_closed_exit_retry_cancel` (`natural_vent._schedule_deferred_closed_exit_retry()`, due when `fan_owner.rate_limited_until` passes, +1 s); `natural_vent._retry_deferred_closed_exit()` re-enters `natural_vent.exit_nat_vent()` under the decision lock only if the session is still live and no monitored sensor is open or settling, so restore, grace and events behave exactly as for an immediate exit. A reopened window cancels nothing but makes the retry a no-op (the open-window exit chain owns the session again); `cleanup()` cancels the timer. This was chosen over a new exit reason in `decide_nat_vent_exit()` because that function also serves the open-window chain and the #1141 pause ordering (session ends first, pause recorded only after) must not change.

**Retry binding (Issue #1195 review).** The retry is scheduled from every `natural_vent.exit_nat_vent()` caller (outdoor-rise, comfort-floor, reconcile, stale-session force-close), not only the door/window one, so it carries the original exit's reason and `event_type`/`event_payload` and re-enters `natural_vent.exit_nat_vent()` with them (log and Activity Report stay truthful; the completion event is emitted when the fan-off finally runs). It is bound to its session: `_decision_pass` bumps `natural_vent._nat_vent_session_seq` and cancels the timer on every session start/end, and the retry re-checks the sequence, the latch (`_latched()`), and logs-and-swallows exceptions like `whf_safety._run_whf_safety_check`. A new session (e.g. hvac_fan with sensors closed, #134/#984) is never ended by a stale retry. #1196: an early-restriction refusal also clears a stale `activate` deferral, and the WHF leg stamps the toggle floor only when a control-entity command was actually issued.

**A refused fan start is not a toggle (Issue #1196, mirror of the #1144 deactivate-side rule).** The 300 s floor counts commands that actually went out. `fan_owner.activate()` used to stamp `fan_owner.fan_toggle_command_time` before the `hvac_fan_restrict_mode` check, so a restriction-refused start (SUPPRESSED) made the next attempt in the same window look rate-limited; the grace-expiry site then armed `fan_owner.fan_manual_origin_unclosed` on that RATE_LIMITED result, assuming a deferred CA run was pending. Later, after the restriction lapsed and CA legitimately started the blower, the occupant's blower-off found the stale marker, `fan_owner.on_fan_turned_off()` skipped the 30-minute fan-off grace (#829) and CA turned the blower back on ~5 minutes later. Now (a) for `hvac_fan` the restriction is checked before the floor, so a refused start is neither deferred nor stamped; (b) any later path that sends nothing (restriction on the blower leg of `both`, no usable "on" fan mode) rolls the provisional `fan_owner.command_time`/`fan_owner.fan_toggle_command_time` stamps back; (c) the grace-expiry site arms the marker only when a deferred activation is really recorded (`fan_owner.rate_limited_until` set, direction `activate`). Issue #1205 refines the last rule: a genuinely deferred CA start records a *pending* fact, not the marker, and the marker is armed (bound to the run) only when the deferred start applies; see the §9c-i rows and `grace-periods-spec.md` (Manual-Origin Unclosed Marker). Issue #1205 also removed the skipped grace itself: the occupant's off always starts the fan-off grace and the marker only selects the Activity Record wording.

**An abandoned toggle-floor deferral is cleared (Issue #1212).** A start/stop deferred by the 300 s floor is recorded in `fan_owner.rate_limited_until`/`_direction` (the card's "(on/off pending ...)" suffix and the "applying deferred ..." log read it). It is dropped by `fan_owner.clear_fan_deferral_record()` when abandoned: the door/window pause ends or all sensors close ("activate"), the occupant switches the fan on or off (both directions), or CA's own next request goes the opposite way (`fan_owner.activate()` clears "deactivate", `fan_owner.deactivate()` clears "activate", before any early return). Exception: the reconcile "no-fan" branch calls `fan_owner.deactivate(abandons_deferral=False)` — it is bookkeeping ("fan confirmed off, release stranded suppression"), not a stop decision, and a deferred grace-expiry reactivation is still retried by `natural_vent.check_natural_vent_conditions()` while the pause lasts, so its record and #1205 pending fact must survive. A same-direction retry that lands clears it inline. There is no HVAC toggle floor, so no HVAC mirror.

**A deferral record far past its `applies_at` is expired (Issue #1247).** The min-runtime cycle retries a refused/deferred start only after `_MIN_RUNTIME_REFUSED_RETRY_S` (3600 s, unchanged), so the "activate" record used to survive that hour and the retry (or any unrelated start) logged "5-minute floor expired -- applying deferred activation" up to an hour late. `fan_owner.activate()`/`fan_owner.deactivate()` now call `fan_owner._expire_stale_fan_deferral_record()` before the FSM reads the record: if `deferral_record_is_stale()` (pure, `fan_toggle_rate_limit.py`) says `now - applies_at > FAN_DEFERRAL_STALE_AFTER_S` (2100 s), the record goes through `fan_owner.clear_fan_deferral_record()` (reason `stale_past_applies_at:<direction>`; drops the #1205 pending manual-origin fact bound to it, logs INFO) and the start/stop runs as an ordinary one. 2100 s = one 30-minute coordinator cycle (the paused-reactivation retry cadence) + one 300 s floor of slack, and sits below the >= 3300 s gap of the hourly retry; on-time retries (`applies_at` + 1 s timers, the next cycle) still count as applying the deferral. The DUP comparison in `decide_fan_toggle_rate_limit()` ignores a stale record too (defensive: a fresh `applies_at` can never equal a stale record). No fan or HVAC decision changes. Tests: `test_stale_deferral_time_bound_1247.py`.

**Manual-override-conflict standdown timing changed too:** `natural_vent.stand_down_whf_for_override_conflict()` (Issue #714/#748 — see "Structural WHF/AC Mutual Exclusion" below) now also calls `natural_vent.end_nat_vent_session()` with its own `fan_owner.deactivate()` result, rather than clearing the flags itself unconditionally. Its fire-and-forget caller — `start_override_confirmation()`'s WHF-conflict branch, which dispatches the standdown via `self.hass.async_create_task(...)` rather than awaiting it inline — previously cleared `natural_vent.active`/`natural_vent.soft_start` synchronously at the dispatch site, before the scheduled task had even run, so same-tick code reading those flags would observe the session as already ended even though the fan-stop command hadn't been issued yet. That synchronous clear is gone: the flags now only change once `natural_vent.stand_down_whf_for_override_conflict()`'s own dispatched task actually executes and resolves a real fan-command result, on a later event-loop iteration — not within the same tick as the dispatch. The other call sites — the `MANUAL_OVERRIDE_CONFLICT` bypass branches inside `natural_vent.check_natural_vent_conditions()` and `natural_vent.nat_vent_temperature_check()`, both of which `await` `natural_vent.stand_down_whf_for_override_conflict()` directly rather than dispatching it — are unaffected by this timing change: they already ran the standdown inline, and now simply gain the same rate-limit-aware flag clear as every other site.

### Re-activation from Pause

When nat vent has exited due to an outdoor-warm event (Priority 2 above), re-activation requires all three of the following simultaneously:

| Condition | Value | Rationale |
|---|---|---|
| `outdoor_temp < indoor_temp - 1.0°F` | 1°F hysteresis band | Prevents immediate re-activation when temperatures are nearly equal; outdoor must be meaningfully cooler |
| Time elapsed since last outdoor-warm exit ≥ 300 seconds | 5-minute lockout | Prevents oscillation when outdoor and indoor temperatures are at near-equilibrium; gives thermal conditions time to settle |
| `outdoor_temp < comfort_cool + nat_vent_delta` | Ceiling still valid | Ensures outdoor air is still within the useful temperature range |

If all three conditions are met, nat vent re-activates: HVAC remains off, fan turns on, `natural_vent.active` is set back to `True`.

**Gate rejection reasons (Issue #1095):** `nat_vent_gate.explain_nat_vent_gate(inputs) -> list[str]` is the single implementation of this 4-part gate; `decide_nat_vent_gate(inputs)` is defined as `not explain_nat_vent_gate(inputs)` so a logged reason can never drift from the decision. Reason slugs: `temperature_unavailable`, `outdoor_not_cooler_than_indoor`, `indoor_at_or_below_comfort_floor`, `outdoor_above_threshold`, `indoor_above_ceiling`. The soft-start sub-gate has the same pairing (`explain_nat_vent_soft_start_gate`) with `full_gate_already_applies`, `fan_mode_not_whole_house`, `insufficient_peak_samples`, `outdoor_not_past_peak`, `indoor_at_or_below_comfort_floor`, `indoor_at_or_below_comfort_ceiling`, `outdoor_warmer_than_indoor`. This is the entry-side counterpart of the exit side's `NatVentExitReason`. Logged by `natural_vent.check_natural_vent_conditions()` as `Nat-vent evaluation not engaged: reason=…`; see `grace-periods-spec.md` for the grace-blocked `skipped` reasons.

#### (Historical) Archetype-aware reactivation gate (Issue #392 Fix 1; unified into `_nat_vent_may_reactivate()` in Issue #411; deleted in Issue #1142) — cross-reference §6c and §9

> **Historical — Issue #1142 deleted `_nat_vent_may_reactivate()`, `natural_vent._nat_vent_may_soft_start()` and the six hand-wired call sites described below.** "May a fan session start?" now has one owner: the nat-vent FSM, reached through the single shell helper `natural_vent.nat_vent_start_decision(profile)`, which takes a `NatVentStartProfile` (`NAT_VENT_START_WINDOW_OPEN`, `_GRACE_RECHECK`, `_IDLE_OPEN`, `_PAUSED_REACTIVATION`, `_ROUTINE_RECHECK`) and returns the FSM's own transition (see [02-ARCHITECTURE-REFERENCE.md](02-ARCHITECTURE-REFERENCE.md) "One owner" and [nat-vent-lifecycle-spec.md](nat-vent-lifecycle-spec.md)). The pure 4-part gate itself still lives in `nat_vent_gate.py` (`decide_nat_vent_gate()`), and the archetype-aware ceiling (`_ceiling_threshold()`) and sleep-aware floor (`natural_vent.nat_vent_reactivation_floor()`) it uses are unchanged. Everything below, including the call-site table, is kept as a record of why the gate was unified and how it drifted; method names and the "call sites" it lists no longer exist.

The re-activation condition table above is the primary, direction/floor/ceiling-delta gate. As of Issue #392, all call sites that (re)activate nat-vent additionally require the **archetype-aware ceiling condition** from §6c — `self._ceiling_threshold(comfort_cool) is None OR indoor <= ceiling_threshold` — before proceeding, mirroring the ODE ceiling guard's own dormancy check so the guard and the reactivation gates can no longer disagree with each other. For `FAN_MODE_HVAC`, this blocks reactivation once indoor is already past the ceiling (same behavior as before Issue #392). For `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`, `_ceiling_threshold()` returns `None`, so this condition is always satisfied and reactivation is governed purely by the direction/floor/ceiling-delta gate above — a WHF keeps running (or resumes) whenever outdoor is still cooler than indoor, regardless of how far indoor has drifted above `comfort_cool`. See §9 (Structural WHF/AC Mutual Exclusion) for why this is safe: mutual exclusion with the compressor is enforced structurally, not by this gate.

**Issue #411 — one choke point, not 4 hand-copies:** these sites originally hand-copied the identical 4-part boolean gate (`outdoor < indoor − hysteresis`, `indoor > comfort_heat`, `outdoor < threshold`, and the archetype-aware ceiling check above), each kept in sync by hand across past issues — a documented prior production bug (#402: rapid escalate/reactivate oscillation with redundant thermostat writes) came from exactly this duplication drifting out of sync. `_nat_vent_may_reactivate(self, *, outdoor, indoor, comfort_heat, comfort_cool, threshold, hysteresis=0.0) -> bool` now owns only that shared boolean gate — mirroring how `_ceiling_threshold()` is already scoped as a value helper, not a whole decision. Each call site keeps its own additional guards (e.g. the door-open path's rising-outdoor-forecast check) and its own post-gate actions (starting the fan, clearing `_paused_by_door`, calling `natural_vent.apply_nat_vent_hvac_state()`) — the extraction does not touch those.

<a id="issue-417--sleep-aware-comfort_heat-and-a-5th-site-folded-in"></a>
**Issue #417 — sleep-aware `comfort_heat`, and a 5th site folded in:** every call site below computed `comfort_heat` as the flat `self.config.get("comfort_heat", 70)`, with no sleep-window branch — unlike `natural_vent.nat_vent_temperature_check()`'s own cycling thresholds and `natural_vent.fan_thermostat_check()`'s Priority-2 floor check (both already sleep-aware per Issue #402, see the note above). Overnight, indoor temperatures that were perfectly fine relative to the (lower) `sleep_heat` floor but sitting below the (higher) flat `comfort_heat` floor caused the reactivation gate to repeatedly reject re-entry — producing an every-~5-minute flap between `nat-vent` and `paused — door/window open` while the window never actually changed state. All 5 call sites (the 4 below plus `fan_owner.reconcile()`, previously a 5th hand-rolled copy of this same gate that had never been folded into `_nat_vent_may_reactivate()` at all) now compute their floor via `natural_vent.nat_vent_reactivation_floor()`, which returns `sleep_heat` during the sleep window and `comfort_heat` otherwise — mirroring the pattern already used correctly for the exit-hierarchy floor.

**Issue #427 — the exit-side proactive floor check had the same bug, one cycle later:** Issue #417 fixed the 6 *reactivation/entry* call sites above, but `natural_vent.check_natural_vent_conditions()`'s Phase 2 "proactive floor exit" — a *different* mechanism that predicts an imminent floor crossing from the thermal model's `k_passive` and pre-emptively ends the session (see Phase 2 Note below) — still read the flat `self.config.get("comfort_heat", 70)` directly, never migrated to `natural_vent.nat_vent_reactivation_floor()`. During the sleep window, indoor sitting between `sleep_heat` and the flat `comfort_heat` made Phase 2's `time_to_floor` calculation go negative (the floor already "breached" by the wrong, higher reference point) hours before the real (sleep-aware) floor was anywhere close. Because `time_to_floor < MIN_VIABLE_NAT_VENT_HOURS` is true for any negative value, this fired every ~5 min all night, fully tearing down the session (`natural_vent.exit_nat_vent()`) each time. The physical fan kept running independently in the meantime (thermostat circulation, or hardware stop lag), which the coordinator's untracked-fan detection then re-adopted as a **brand-new** session via `fan_owner.reconcile()` — which Phase 2 immediately re-exited on the very next tick, for a continuous multi-hour exit/untracked/reconcile-adopt loop (as opposed to #417's every-~5-min entry-side flap, which never got past a single paused/reactivate cycle). Fixed by routing Phase 2's floor read through the same `natural_vent.nat_vent_reactivation_floor()` helper, plus guarding the block to only fire when `time_to_floor >= 0` (a negative value means the floor is already at/below indoor right now — not a *prediction* — so it correctly falls through to Priority 2's hard exit or `natural_vent.nat_vent_temperature_check()`'s in-session cycling instead).

**Removed in Issue #959 — this section is now historical only.** The "proactive floor exit" mechanism this section describes (`PROACTIVE_FLOOR` in `nat_vent_exit.py`, formerly `natural_vent.check_natural_vent_conditions()`'s Phase 2 predictive check) has been deleted from production entirely, not merely patched again. Its predictive full-session exit, combined with a low reactivation bar, caused overnight nat-vent sessions to settle at the bare comfort floor instead of holding near their intended cycling target — a different, deeper problem than the sleep-aware-floor bug fixed above. `decide_nat_vent_exit()`'s exit chain is now 4 real checks (`COMFORT_FLOOR`, `AWAY_CEILING`, `OUTDOOR_RISE`, `CEILING_THRESHOLD`), not 5. The Issue #417/#427 fixes above remain accurate history for the mechanism as it existed at the time; do not use them as evidence that a proactive/predictive floor exit still runs in current code.

**Issue #775 — the reactivation floor matched raw `comfort_heat`, not the daytime cycling band a live session already holds:** production incident 2026-08-29 — WHF reactivated at 08:15 with indoor=69°F, outdoor=63°F, comfort_heat=68°F, comfort_cool=72°F. The reactivation gate's own log line read `indoor > comfort_heat 68.0°F` — literally true (69 > 68), but looser than the ~69-71°F daytime cycling band `natural_vent.nat_vent_temperature_check()`'s own `off_threshold` (`(comfort_heat+comfort_cool)/2 - hysteresis`) already holds a *live* session to. A prior fix (Issue #696) closed a related-looking but distinct gap — a reactivation-lockout timer that wasn't consulted at all on one FSM path — and this incident confirmed that fix is still intact (the lockout ran correctly here); the remaining gap was the threshold *value* used once the lockout has already cleared. Fixed by changing `natural_vent.nat_vent_reactivation_floor()`'s daytime branch from raw `comfort_heat` to the same `off_threshold` formula, so a stopped session can't restart any lower than a continuously-running one would have cycled off at. The sleep-window branch (`sleep_heat`) was already correct — it already equals the live session's own sleep-window `off_threshold`, which is why this gap only showed up during the day.

**Issue #1872 update:** a first activation below the cycle-off point is now refused when there is no cooling need (the start veto's cycle-off check, "fix A/B" in §17 "Start veto: the heat-side guards"); with a cooling need (indoor above mid-band, or a next-24 h forecast high at or above `comfort_cool`) the window-open profile still uses the plain floor, so a summer pre-cool morning at 69 °F still starts. The two goldens named below were re-verdicted (their mornings were raised above mid-band so they keep testing the lifecycle they exist for). The original #775 scoping follows.

Scoped deliberately to *reactivation only*, not first-time daily activation: tightening the shared FSM entry gate universally was tried first and broke two existing golden regression tests (`733_restart_reconcile_clobbers_fresh_nat_vent`, `issue-359-fan-state-machine`) whose indoor values sit between the raw floor and the tightened one for a session that had never run yet that day — there is no live cycling band to protect on a fresh activation, so holding it to the tighter threshold was an unwanted side effect, not the reported bug. The fix is scoped via a new `apply_reactivation_floor` parameter on `natural_vent.build_nat_vent_fsm_inputs()` (`natural_ventilation.py`), set `True` only at the 3 call sites genuinely re-arming a session that already ran and exited — `natural_vent.check_natural_vent_conditions()`'s idle-open re-entry check, its paused-by-door reactivation block, and `_re_pause_for_open_sensor()` — left `False` (default, unchanged raw-floor behavior) at `handle_door_window_open()`'s entry gate and `fan_owner.reconcile()`'s adopt gate, which are genuine first-activation/adoption questions. Both changed and unchanged golden scenarios pass unmodified; see `tools/simulations/pending/issue_775_natvent_daytime_reactivation_floor.json`.

The call sites, all in `automation.py` (historical -- see the note at the top of this section):

| # | Function | Role |
|---|---|---|
| 1 | `handle_door_window_open()` | Sensor-open debounce callback — initial nat-vent activation |
| 2 | `natural_vent.check_natural_vent_conditions()` (initial gate) | Grace re-entry branch — reactivation after a grace period |
| 3 | `natural_vent.check_natural_vent_conditions()` (Issue #134 branch) | Comfort-ceiling re-entry check, folded into this same choke point in Issue #411 as a 4th duplicate found during the reactivation-gate extraction. Issue #1205: the #134 grace bypass (`nat_vent_fsm.overheat_bypasses_grace()`) is skipped while the occupant's fan-off hold is in force (`fan_owner.off_hold_active()`: the hold's own deadline, which outlives the fan-off grace when a thermostat override replaces it); the FSM's `_grace_blocks_natvent()` uses the same predicate via `NatVentFsmInputs.fan_off_hold_active` |
| 4 | `natural_vent.check_natural_vent_conditions()` (paused-by-door block) | Paused-state reactivation while `_paused_by_door=True` — corrected in Issue #417 docs from a prior mislabeling as `natural_vent.nat_vent_temperature_check()`, which is a different function entirely (the fan-cycling function, not a reactivation-gate caller) |
| 5 | `_re_pause_for_open_sensor()` | Re-pause-time reactivation check after grace expires with a sensor still open. Also calls `natural_vent.apply_nat_vent_hvac_state()` after `fan_owner.activate()`, matching the other sites — this was previously the one site that skipped that call, an inconsistency independent of the ceiling logic, fixed alongside it (Issue #392). |
| 6 | `fan_owner.reconcile()` | Post-startup / post-hvac_action-transition reconcile (Issue #347) — previously a hand-rolled 5th copy of the gate with no sleep-awareness at all; folded into `_nat_vent_may_reactivate()` in Issue #417. Its turn-off branch now also routes through `natural_vent.exit_nat_vent()` (Issue #411's choke point) instead of hand-rolling the pause/grace decision, emitting a new `nat_vent_reconcile_exit` event. |

`hysteresis` defaults to `0.0` for call sites that don't apply it (`handle_door_window_open`, `_re_pause_for_open_sensor`); the paused-state reactivation site passes the configured nat-vent hysteresis. `threshold` (the effective outdoor ceiling, typically `comfort_cool + nat_vent_delta`) is computed by each caller and passed in, keeping `_nat_vent_may_reactivate()` a pure boolean gate with no recomputation of its own.

The ODE ceiling guard's own dormancy check (§6c, a different decision — "escalate to AC," not "start nat-vent") intentionally still calls `_ceiling_threshold()` directly rather than `_nat_vent_may_reactivate()` — only the ceiling sub-condition is shared with it, not the full 4-part reactivation gate.

All are wrapped in `self._decision_lock` (§9g) as part of Issue #392 Fix 3, so a reactivation decision from any one of them cannot interleave with a decision from `apply_classification()` or another locked entry point.

**`apply_classification()` short-circuits for WHF (Issue #392 Fix 1b)** — see §9 (Structural WHF/AC Mutual Exclusion) for the full mechanism. In summary: when `natural_vent.active` is `True` and `aggressive_savings` is `False` (the default), `apply_classification()` used to fall through to `_apply_comfort_band()` regardless of fan archetype, re-arming `cool` on the thermostat every 30-minute cycle even while a WHF session was actively suppressing HVAC. It now returns immediately after `natural_vent.apply_nat_vent_hvac_state()` when `fan_mode` is `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH`, so the classification cycle never attempts a comfort-band write that the choke-point guard would otherwise silently block. `FAN_MODE_HVAC` keeps falling through unchanged, since fan and compressor coexist for that archetype.

**Issue #620 — `_idle_open` must respect an active grace period:** `natural_vent.check_natural_vent_conditions()`'s outer guard (line ~3021, distinct from the (historical) `_nat_vent_may_reactivate()` call-site table above — this is what decides whether to *enter* that block at all) computes `_idle_open = self._any_monitored_sensor_open() and _hvac_off_244 and not self._sensor_debounce_pending`, then proceeds if `(self._grace_active and indoor > comfort_cool) or _idle_open`. The first clause (Issue #134) is a deliberate, narrow exception letting overheating re-engage nat-vent even during grace; `_idle_open` (Issue #244/#402/#504) had no grace check at all, letting a fan-off grace (which `docs/grace-periods-spec.md` documents as unconditionally gating re-activation) be bypassed by this one path. Confirmed live 2026-08-11: a user turning the WHF off had it reactivated 5 seconds later via this exact gate. Fixed by adding `and not self._grace_active` to `_idle_open`'s definition — the Issue #134 clause is unaffected.

**Issue #1205 — the #134 clause is for CA's own graces only:** the outer guard is now `(overheat_bypasses_grace(grace_active, fan_off_hold_active, indoor, comfort_cool)) or _idle_open`, where `overheat_bypasses_grace` = `grace_active AND NOT fan_off_hold_active AND indoor > comfort_cool` (`nat_vent_fsm.py`, the same predicate `_grace_blocks_natvent()` applies to the FSM; `fan_off_hold_active = fan_owner.off_hold_active()`: the hold's own deadline `fan_owner.off_hold_until`, which outlives the fan-off grace when a thermostat override replaces it). Occupant view: a house above `comfort_cool` with a window open and cooler air outside no longer brings back, about 240 s later, a fan the person just switched off; the fan stays off for the whole fan-off grace. CA's own graces (automation / comfort-floor, nat-vent-exit resume) keep the #134 behavior. `hvac_fan` note: `decide_nat_vent_gate()` returns `indoor_above_ceiling` above `comfort_cool` (`+2 F` with `aggressive_savings`), so only whole-house-fan mode (no ceiling) and the `aggressive_savings` band were affected. `fan_owner.activate()` also refuses any CA start during the fan-off hold (backstop; covers the economizer start, which has no grace check of its own).

**Issue #620 — `natural_vent.fan_thermostat_check()`'s two other stop outcomes never checked live sensor state before restoring HVAC:** this function (the fast, tick-level thermostatic-backstop check, distinct from `natural_vent.check_natural_vent_conditions()`) has three stop outcomes. `STOP_VIA_NAT_VENT_EXIT` was already routed through `natural_vent.exit_nat_vent()` (Issue #411's single choke point) by Issue #418, specifically because the un-migrated version "set `_paused_by_door=True` while still restoring HVAC via `fan_owner.deactivate()`'s default `restore_hvac=True`, contradicting the pause semantics." Its two siblings, `STOP_DEACTIVATE` ("free cooling gone", outdoor≥indoor) and `STOP_COOLED_TO_FLOOR` (comfort floor reached — the exact trigger in the 2026-08-11 incident), were never migrated and still had that identical bug. Both now route through `natural_vent.exit_nat_vent()` too, with event emission made conditional on whether a genuine nat-vent session was active (these two outcomes, unlike `STOP_VIA_NAT_VENT_EXIT`, can also fire for a non-nat-vent CA fan, e.g. a min-runtime cycle) to avoid mislabeling that case's Activity Record entry — see `tests/test_fan_control.py::TestFanThermostatCheck::test_stops_non_natvent_fan_without_natvent_event`.

**Issue #620 — routine comfort-restore writes never checked live sensor state at all:** `decide_scheduled_band_gate()` (Issue #498, §9c above) only ever saw `_paused_by_door` as an input — a flag set exclusively by event-driven paths (`handle_door_window_open()` on a fresh sensor-open event, `natural_vent.exit_nat_vent()`'s sensor-open branch). A sensor that had been open since *before* either of those ever ran (this incident's exact shape — open since bedtime, no fresh open event in the window) left `_paused_by_door=False` forever, so `apply_classification()`/`handle_bedtime()`/`handle_morning_wakeup()`/`handle_pre_cool()` — all 4 of `decide_scheduled_band_gate()`'s callers — could write an active HVAC mode into an open window with zero live check. Fixed with a new helper, `_sync_paused_by_door_with_live_sensors()` (automation.py), called at the top of all 4 functions before they build the gate's inputs: if a monitored sensor is open, debounce-settled (reusing the same `_sensor_debounce_pending` property `_idle_open` uses — not a new debounce mechanism), and not already claimed by nat-vent/WHF/a planned-window period, it calls the existing `_pause_for_door_window()` (Issue #523) to set `_paused_by_door=True` before the gate is evaluated. No change to `decide_scheduled_band_gate()` itself — once the flag is truthful, its existing `DEFER_PAUSED` handling takes over unchanged. See `issue_620_routine_classification_pauses_for_already_open_sensor` pending scenario.

**Issue #1119 — the #620 re-check must not undo a manual override:** occupant symptom: a door open all night, the user turns heat on at 05:53, CA confirms it and announces a 3-hour grace, then the 06:30 wake-up switches the heat off and the 06:35 revisit says "automation agrees" and switches it off again. `_sync_paused_by_door_with_live_sensors()` (now called from six sites: the four above plus `apply_tou_precondition()` and `apply_tou_away_vacation_precondition()`) ran before each routine's `DEFER_OVERRIDE` gate and never checked the override. It now returns early while `_manual_override_active` or `_override_confirm_pending` is set; grace expiry's sensor-still-open branch re-pauses at the designed time. A grace with no override (fan-off/automation grace) does not block it. The pure copy `door_window_fsm._sync_reconcile_next_state()` mirrors the guard through the new `DoorWindowFsmInputs.manual_override_owns_hvac` field. Separately, `_override_decision_mode_and_target()` (#1073) now returns `(None, None)` while the open-window hold is live (`_paused_by_door` or `decide_open_sensor_hold()`), so override adoption (production, the override/grace FSM inputs and the coordinator shadow, all through `_override_match_inputs()`) never adopts a heat/cool override that the window guard would switch off. Tests: `tests/test_override_vs_open_window.py`, `tests/test_override_match.py::TestOpenWindowHoldNeverAdopts`.

**Issue #1119 follow-up (owner decisions):** (1) `handle_morning_wakeup()`, `handle_bedtime()` and `handle_pre_cool()` now wait while `_override_confirm_pending` is set (`_scheduled_routine_waits_for_pending_override()`, checked first, before the re-check and the gate), matching `apply_classification()` and the two TOU paths; this also applies with no window open, so a just-made manual change is no longer replaced at wake-up/bedtime/pre-cool. Kept out of `decide_scheduled_band_gate()` so its other consumers (`apply_classification`, TOU, `classification_fsm`, the harness) are unchanged. (2) With `manual_grace_seconds=0`, a manual heat/cool change made with a window open stays until another override-ending path ends it; it never falls back to the window pause on its own. See grace-periods-spec.md § Manual Grace.

**Issues #1133 / #1148 / #1147 / #1146 / #1152 (the #1131 setpoint-while-Off case is impossible and ignored, Issue #1325) -- the occupant's manual change is never undone by Climate Advisor (owner rules: 1. HVAC stays off while a window is open UNLESS a manual override turns it on; 2. the WHF never runs on a sealed house; 3. WHF and HVAC are mutually exclusive).** One predicate, `AutomationEngine._manual_change_protected()` (`_manual_override_active or _override_confirm_pending`, deliberately not grace-based because `manual_grace_seconds=0` has no grace flag), now guards every automation-initiated HVAC write that could undo the change: (1) `handle_door_window_open()` returns before any grace branch, so a window opening *later* never pauses a confirmed or pending override (#1133) and the #655 real-gate bypass can no longer fall through to a pause over a protected manual grace (#1148; the nat-vent FSM refuses entry while an override is active, so the fall-through always paused); grace expiry still re-pauses because `_on_grace_expired()` clears the override before scheduling `_re_pause_for_open_sensor()`; (2) `natural_vent.exit_nat_vent()` stops the fan and releases `fan_owner.pre_fan_hvac_mode` without a comfort write, grace or pause record, and writes no HVAC mode while a change is protected (#1147, and its sensor-open mirror; an occupant fan press replaces any earlier change, so no protected change coexists with a fan session -- see the owner principle in [grace-periods-spec.md](grace-periods-spec.md)); (3) a setpoint-only change while the thermostat is Off is ignored by the coordinator (no override, confirmation or grace; Issue #1325 retired the #1131 pre-pause-mode record and the #1157(b) family substitution); (4) `_confirm_override_expired()` passes the confirm source into `_resolve_override_grace_fsm_state(confirm_source=...)` because it clears the bookkeeping first, so a setpoint-only override with a matching mode lands on ACTIVE_PROTECTING_OVERRIDE instead of (IDLE, NONE) (#1146); (5) the coordinator's dead third copy of the override/grace FSM (`_evaluate_override_grace_fsm` and its feeds) was deleted (#1152). Owner principle (2026-10-31): the latest manual change replaces the old override -- an occupant fan press replaces any thermostat change at any grace, and nothing is handed back when the fan session ends (CA restores what the fan paused and resumes its plan). Epic #1125 calibration (10 seeds x 100 coordinator days): `override_respected` 30 hits on 21 days before, 0 after. See [grace-periods-spec.md](grace-periods-spec.md) § Manual Grace. Tests: `tests/test_protect_manual_change.py`, `tests/test_sim_generator.py::test_the_occupants_manual_change_is_respected_on_the_days_that_used_to_break_it`, `tests_ha/test_protect_manual_change_1133.py`.

**Issue #623 — the `_sensor_debounce_pending` signal Fix A introduced a regression via reuse:** the property both `_idle_open` and `_sync_paused_by_door_with_live_sensors()` share delegates to a coordinator callback that used to be `lambda: bool(openings.open_timers)` — true only once `openings._async_door_window_changed()` (the `state_changed` event listener) has registered a debounce timer for the transition. But `_any_monitored_sensor_open()` reads `hass.states.get(entity_id).state` directly, reflecting a fresh open the instant HA's state machine commits it — independent of when the event loop schedules our listener coroutine. A concurrent, unrelated coordinator refresh cycle could reach `apply_classification()` before the listener ran, observe "open, no timer registered" and misread a *just-opened, still-transient* sensor as *settled*, bypassing the debounce window entirely. Confirmed live 2026-08-11: a user exiting through a door got an instant pause notification, and the log showed the pause fire 5ms before "debounce started" was logged for the same transition. Fixed in the coordinator's `_sensor_debounce_pending()` (a bound method instead of a lambda, today `openings.delay_pending()`) by also checking each open sensor's HA-authoritative `state.last_changed` timestamp against `CONF_SENSOR_DEBOUNCE` — a signal immune to listener scheduling order. Five-whys root cause: `openings.open_timers` membership was validated only for its original caller (`_idle_open`, Issue #504); Issue #620 reused the same signal in a new caller context without re-verifying the "registration precedes evaluation" ordering assumption still held there — a caution for any future reuse of a timing-dependent shared signal. See `issue_623_debounce_race_transient_open_not_paused` pending scenario (revert-tested against the pre-fix lambda).

**Issue #629 — `_apply_comfort_band()` had no independent check of its own, and `_set_temperature()`'s bundled mode was invisible in logs:** Issues #620/#623 above both fixed how `_paused_by_door` gets *set* — but `_apply_comfort_band()` (the single function `apply_classification()`/`handle_bedtime()`/`handle_morning_wakeup()`/`handle_pre_cool()`/`handle_occupancy_away()`/`handle_occupancy_vacation()`/the post-fan-off reassert path all funnel through to actually write a mode) never re-checked live window state itself — it trusted the gate computed once at the top of the caller to still be accurate by the time it ran. A coordinator refresh that fires `apply_classification()` in the same tick nat-vent releases ownership can reach `_apply_comfort_band()` with `_paused_by_door` still `False` (correct at the moment it was checked — the thermostat genuinely was still off then) but a window still genuinely open, and `select_comfort_band()`'s two-way ternary (`active = "floor" if hvac_mode == "heat" else "ceiling"`, deliberate for the Issue #249 "lazy comfort band" safety net) treats an "off"-day classification the same as "cool" for edge selection — so the routine band-arm silently commands an active mode through the still-open window via `_set_temperature()`'s bundled `hvac_mode` parameter (Issue #301), with no `set_hvac_mode` call and no log line even naming the mode. Confirmed live 2026-08-13: WHF turned off at 06:13:44.097, `apply_classification()` fired 9ms later via the coordinator's `async_request_refresh()`, and `_set_temperature(mode="cool")` committed 14ms after that — `_paused_by_door` stayed `False` throughout because nothing re-checked it after the initial gate. Fixed by a structural choke-point guard directly in `_apply_comfort_band()` — mirroring the WHF/AC mutex choke-point already inside `_set_hvac_mode()` (Issue #392 Fix 1b) — that refuses to arm an active mode whenever a monitored sensor is genuinely (debounce-settled) open, reusing the existing `_pause_for_door_window()` machinery instead of inventing a parallel one. Exempted while nat-vent/WHF genuinely owns HVAC: `decide_scheduled_band_gate()` checks occupancy *before* nat-vent (Issue #498), so `handle_occupancy_away()`/`handle_occupancy_vacation()` legitimately arm a wide, usually-inert setback band while an active nat-vent session continues to own real HVAC behavior — confirmed against the `away_natvent_exits_at_comfort_ceiling`/`away_with_active_natvent_transition`/`bedtime_natvent_continuation` golden scenarios, all of which regressed without this exemption. `_set_temperature()`'s log line now includes `mode=` so a mode-changing write is visible without cross-referencing `_async_thermostat_changed` timing. See `issue_629_comfort_band_arm_through_open_window` golden scenario (revert-tested — fails on unfixed code with the exact `Set temperature to 74°F` / no-mode-logged signature this incident showed).

**Issue #645 — a restart-caused sensor reconnect blip fed a false-fresh `last_changed` into `openings.delay_pending()`, defeating the Issue #629 choke-point guard:** a monitored group/helper contact-sensor entity blips `unavailable → on` during HA startup — confirmed via live `tools/ha_logs.py --history` REST data: `binary_sensor.group_contact_sensors_climate_advisor` transitioned `unavailable → on` at 07:54:53 → 07:56:05 local, precisely bracketing a 07:55:00 redeploy — which stamps a fresh `last_changed` on a window that had physically been open for hours, exactly like a genuine open would. `openings.delay_pending()`'s `last_changed` fallback (Issue #623, above) then reads "pending" for up to `CONF_SENSOR_DEBOUNCE` (default 600s/10 min) even though nothing physically changed, and both `_apply_comfort_band()`'s choke-point guard and `_sync_paused_by_door_with_live_sensors()` (Issue #620) treat "pending" as a reason to *skip* the pause rather than to be *more* cautious. Confirmed live 2026-08-15: `apply_classification()` logged `wants='off', thermostat='off'` immediately followed by `Set temperature to 74°F (mode=cool)` at 08:00:11, 10 seconds after the post-restart startup-coalescing window closed at 08:00:01 — `hvac_action` stayed `idle` throughout (indoor 69°F was below the 74°F setpoint), so no energy was wasted this occurrence, but the safety check that should have caught it did not run. **First fix attempt (reverted):** dropping the `not self._sensor_debounce_pending` clause entirely from both arm-blocking guards — this broke the `issue_623_debounce_race_transient_open_not_paused` golden scenario, since debounce exists precisely to avoid an instant pause on a genuinely brief door-open, not just to protect against restart artifacts; blanket-removing it reintroduced that nuisance-pause regression. **Actual fix:** `coordinator.openings._async_door_window_changed()` now inspects `old_state` when a monitored sensor reads open — if `old_state.state` is `"unavailable"`/`"unknown"` (a reconnect, not a genuine transition; `old_state is None` is deliberately *not* treated the same way, since that's not a confirmed blip signature), it records that specific `last_changed` value in a new `openings._reconnect_blips` dict and skips debounce-timer registration entirely. `openings.delay_pending()` excludes any `last_changed` value recorded as a known blip for that sensor — a *later* genuine off→on transition moves `last_changed` again, so this exclusion can never mask a real open. The two arm-blocking guards in `automation.py` are unmodified; they simply now read a correct signal. `_idle_open`'s debounce check (Issue #244/#402/#504, reactivation-widening, described below) was never touched — "wait and see" is the correct default for *reactivating* a fan regardless of blip-vs-genuine, so it doesn't need this distinction. Discovered in the same investigation: the sim harness's `simulate_restart` event (Issue #627) reuses the same live `AutomationEngine` instance across a simulated restart rather than constructing a fresh one, so `_paused_by_door`/`_pre_pause_mode`/`natural_vent.active` (which `restore_state()` relies on a fresh `__init__` to zero, per its own docstring) were silently leaking across simulated restarts — `simulate_restart` now also explicitly resets those fields to match the real clean-slate guarantee. See `tests/test_sensor_reconnect_blip.py` and `issue_645_restart_debounce_bypass_open_window` pending scenario (both revert-tested — fail on unfixed code with the exact `Set temperature to 74°F (mode=cool)` signature this incident showed; the golden `issue_623_debounce_race_transient_open_not_paused` scenario continues to pass unmodified, confirming the fix is scoped to reconnect blips only).

### Start veto: the heat-side guards (Issue #1872)

Occupant view: on a cold morning the whole-house fan must not pull 44 °F air into a house the occupant is heating, and on a mild or warm day it must still start and cool the house. Incident 2026-12-10 09:20: 44.4 °F outside, a window open, the occupant heating by hand to 70 °F, the house at 69.6 °F; after a restart the window-open start used the plain 68 °F floor, the old floor guard was silent on a "low" model, and the fan ran.

`nat_vent_gate.decide_nat_vent_start_veto` (every start profile, through `NatVentStartVetoInputs`, built by `natural_vent._build_nat_vent_start_veto_inputs`):

1. Guard 0 outdoor air not suitable (#1867), Guard 1 forecast peak in 2 h (#1138) -- unchanged.
2. **Cooling need** (`nat_vent_gate.nat_vent_cooling_need`, the ONE predicate the start gate and the bedtime window advice share): indoor above the middle of the band in force (`NatVentBand.mid`; day: `(comfort_heat + comfort_cool)/2`; sleep window: `(sleep_heat + sleep_cool)/2`; away/vacation: the armed setback band), OR a forecast high at or above `comfort_cool + NAT_VENT_COOLING_NEED_HIGH_MARGIN_F` (0 °F): the hourly 24 h high (any coverage), or the day classification's today/tomorrow high when the hourly forecast does not cover the next 24 h. With a cooling need the heat-side guards below are not asked.
3. Without one, in order (first refusal wins; each abstains when its data is missing):
   - **No cooling day** (`no_cooling_day`): next-24 h forecast high < `comfort_cool - NAT_VENT_NO_COOLING_DAY_MARGIN_F` (2 °F) AND outdoor < floor - `NAT_VENT_NO_COOLING_DAY_OUTDOOR_BELOW_FLOOR_F` (5 °F). Abstains unless the hourly forecast covers at least `FORECAST_BLOCK_MIN_COVERAGE_H` (22 h): a short or expiring forecast misses tomorrow's afternoon and may only permit, never block.
   - **Recent heating** (`recent_heating`): outdoor < floor AND (>= `NAT_VENT_RECENT_HEAT_MIN_MINUTES` (10) minutes of `hvac_action` heating in the last `NAT_VENT_RECENT_HEAT_WINDOW_H` (3 h), OR the occupant's own heat change -- the live override, or a user mode change to heat in that window -- with any heating in it). Heating minutes come from the engine's heating-run record (`note_heating_state`, fed through the coordinator's one equipment hook `day_record.note_equipment_activity`: every thermostat event, both sources of a two-source zone via `zone_hvac_action`, and the cycle's read; persisted; `hvac_action` only; the 3 h window is real time across DST).
   - **Floor imminent** (`floor_imminent`): fix B -- indoor at or below the band's cycle-off point (`NatVentBand.off`, the point a running session switches the fan off at; no rate needed); else, with a full forecast, Newton time to the session's hard exit (`NatVentBand.hard_exit`: `comfort_heat` by day, `sleep_heat - h` at night) at the resolved venting rate (`resolve_vent_rate(model, "fan")`: `k_vent_fan`, else `k_vent_window`, at any grade, else `DEFAULT_NAT_VENT_RATE_PER_H` = 0.1/h; the `"window"` mode reads `k_vent_window`, else `DEFAULT_OPEN_WINDOW_RATE_PER_H` = 0.025/h) < `MIN_VIABLE_NAT_VENT_HOURS` (1 h). Abstains without a full forecast (it cannot tell a pre-cool from a harmful start without one).
4. Guard 3 humid air (#1691) -- unchanged, never bypassed.

"Forecast high over the next 24 h" (`engine_inputs.summarize_hourly_forecast`, one cached parse per hourly list): `EngineFacts.forecast_high_24h` (any coverage; may permit) and `forecast_24h_full` (covers >= 22 h; only then may it block). The day classification's today/tomorrow highs (`EngineFacts.day_high_max`; the coordinator passes this cycle's classification, which exists before startup coalescing runs) are carried only when the hourly forecast is not full, and only permit. The "Next Automation" prediction asks the same veto at the scanned time (band at that time; an open heating run counts up to it). The operation timeline asks it per simulated step with what the snapshot knows (its hourly forecast and learned rate; no heating facts, so recent heating abstains), and a fan already on in the previous step keeps running to the cycle-off point.

Fix A (the window-open profile's plain floor) lives in the veto's cycle-off check, so it applies only without a cooling need; `NAT_VENT_START_WINDOW_OPEN.apply_reactivation_floor` stays False so summer pre-cools between the plain floor and the cycle-off point still start (replay: unconditional fix A blocked 29 good summer-morning starts).

Each refusal: an INFO line with the numbers and the floor used, and one Activity row per reason per `NAT_VENT_HEAT_VETO_REPORT_INTERVAL_S` (`nat_vent_no_cooling_day_skip`, `nat_vent_recent_heat_skip`, `nat_vent_floor_imminent_skip`) from every start site. The window-open handler's debug line prints the gate floor and the start floor it actually used (fix C).

Thresholds come from a replay of one house's 2026 season (229 fan sessions: 12 of 16 comfort-harming starts blocked, 0 of 186 useful starts blocked). The four October/November night pre-cools on a marginal forecast (74-75 °F) are not caught by the start gate; Issue #1876 handles them (night start headroom).

**The one band function.** `nat_vent_cycling.nat_vent_band()` returns `target`, `off` (cycle-off point = start/re-arm floor), `on`, `hard_exit` (`resolve_hard_exit_floor`, asymmetric), `comfort_floor` (`resolve_comfort_heat`) and `mid` (`(comfort_floor + ceiling)/2`, ceiling = `sleep_cool` at night when given, else `comfort_cool`; the cooling-need line) for the band in force. While away / on vacation the start veto reads the armed setback band, and its cooling-need and no-cooling-day thresholds compare against that band's ceiling (Guard 1 keeps `comfort_cool`). `natural_vent.nat_vent_reactivation_floor`, the cycling decision, the live cycling check, the coordinator's dashboard band (`target_band.nat_vent_cycling_band`) and the operation timeline (per segment: its floor, ramps included, and its sleep state; `fan_session_step` simulates a session: a start through `fan_would_run`, then the live cycling hysteresis, off at `off` and back on at `on`, ending at `hard_exit`) all read it.

**Restart.** An occupant's confirmed heat or cool change survives a restart while a window is open (§11 "Clean-Slate Override State on HA Restart").

### `natural_vent_delta` Semantics

`natural_vent_delta` is a ceiling tolerance: the number of degrees above `comfort_cool` that outdoor air is still considered acceptable for natural ventilation. The effective outdoor temperature ceiling is `comfort_cool + natural_vent_delta`.

**Worked example:** indoor = 78°F, outdoor = 74°F, comfort_heat = 70°F, comfort_cool = 72°F, delta = 3°F.

- Ceiling threshold = 72 + 3 = **75°F**
- `outdoor (74) < indoor (78)` ✓ — airflow is directionally beneficial
- `indoor (78) > comfort_heat (70)` ✓ — above comfort floor
- `outdoor (74) < ceiling (75)` ✓ — outdoor is within the useful range

All conditions met → natural ventilation activates.

If outdoor were 76°F instead, the ceiling check would fail (`76 ≥ 75`) and nat vent would not activate despite outdoor still being cooler than indoor.

Default value: `NAT_VENT_DELTA_DEFAULT = 3°F` (see §15 Defaults Reference).

### Soft-Start Sub-Mode (Issue #540, scoped from #533)

**Occupant impact:** without soft-start, the whole-house fan sits idle for the entire
approach-to-parity window in the evening — even once the home has clearly passed its
daily peak and outdoor air is falling toward indoor — because every other activation
path requires outdoor to be *measurably* cooler than indoor (see Activation Conditions
and Re-activation from Pause above). Soft-start closes that gap: it lets the WHF start
at outdoor/indoor **parity** for air-movement comfort and attic/thermal-mass purge,
distinct from bulk free-cooling.

**Opt-out, on by default** (`nat_vent_soft_start_enabled` config key). Issue #533
recommended opt-in given the comfort benefit is subjective; the project chose to default this on instead, so every
WHF install gets the benefit unless the user explicitly disables it in settings. Since Issue #1691 the humid-air
guard refuses a soft start on humid outdoor air, through the same start veto as every other start
([Humid-air guard on fan starts](#humid-air-guard-on-fan-starts-issue-1691)).

**Gate** (`decide_nat_vent_soft_start_gate()` in `nat_vent_gate.py`), all of the
following must hold:

| Condition | Rationale |
|---|---|
| `fan_mode in (whole_house_fan, both)` | The attic-purge claim is WHF-specific; HVAC-only fan archetypes don't qualify for v1 (a general comfort-fan mode is a separate, larger decision — see Related Condition (C) in Issue #533) |
| At least one door/window sensor open | Same physical prerequisite as the full gate |
| `indoor > comfort_heat` | Same floor guard as the full gate |
| `indoor > comfort_cool` | Still warm enough that purge/air-movement has value |
| `outdoor_sample_count >= 3` AND `outdoor < today's observed peak − PEAK_DECLINE_MARGIN_F (1.0°F)` | "Past peak and declining" — built from `coordinator._outdoor_temp_history` (already sampled every 30 min for forecast high/low correction), not a new sensor. The minimum-sample guard fails closed after a restart that crosses local midnight, when the history buffer is briefly thin (see Timezone/Day-Boundary note below) — it doesn't risk a false "already past peak" read from 0-2 samples |
| `outdoor <= indoor` | Parity, not the full gate's `outdoor < indoor − hysteresis` — this is the core relaxation |
| `not decide_nat_vent_gate(...)` for the same inputs | Soft-start only fires in the gap *before* the full bulk-cooling gate would already apply — the two gates never compete for the same activation |

**Qualifier flag, not a second session:** soft-start sets `natural_vent.soft_start = True`
alongside `natural_vent.active = True` — it is a qualifying sub-flag on the *same*
session (mirroring how `_grace_protects_override` coexists with `_grace_active`), not a
parallel state machine. It reuses the existing fan-activation machinery, HVAC-band
arming, and — critically — the existing Exit Hierarchy above completely unchanged: an
outdoor-rise exit, comfort-floor exit, ceiling exit, etc. all end a soft-start session
exactly the same way they end a full one, clearing both flags together.

**Upgrade path:** every cycle a soft-start session is active, the engine re-checks
whether the full bulk-cooling gate (`decide_nat_vent_gate()`) now independently holds. If
it does, `natural_vent.soft_start` clears (logged as an upgrade) — the fan keeps running
uninterrupted; only the status label changes from soft-start to full nat-vent. There is
no downgrade path (full → soft-start): once the full gate has been satisfied, exiting and
re-entering soft-start on a later temperature dip is intentionally out of scope for v1.

**Status/logging:** surfaced via the existing Status card (`status.automation_status()`
returns `"nat-vent — soft-start (purge)"` instead of `"nat-vent"` — no new card, per the
Status Card Ontology in the root `CLAUDE.md`). Entry is logged at INFO and emits
`nat_vent_soft_start_entered` (rendered in the Activity Report via
`ai_skills_context.py`'s `EVENT_RENDERERS`).

**Timezone/day-boundary note:** `coordinator._outdoor_temp_history` is written and
cleared entirely in HA local time (`dt_util.now()`, `async_track_time_change` at
23:59:00 local) and restored on restart only when the persisted date matches today's
local calendar date — consistent with the Issue #190 local-date convention used
elsewhere in `coordinator.py`. The one edge case is an overnight outage that crosses
local midnight: the buffer starts thin until the next 30-min cycle, which is exactly
what the `outdoor_sample_count >= 3` guard protects against.

**Test coverage:** `tests/test_nat_vent_gate.py::TestDecideNatVentSoftStartGate` (pure
gate logic); `tests/test_nat_vent_soft_start.py` (engine-level entry, precedence over the
full gate, HVAC-only fan exclusion, thin-buffer fail-safe, upgrade, and exit-hierarchy
reuse).

### Fan Cycling Within an Active Session (Issues #321, #374)

Once `natural_vent.active = True`, the fan does not simply stay on until the session ends. Instead, the engine targets a context-dependent temperature and cycles the fan on and off using a hysteresis band to prevent rapid toggling. The target and thresholds differ between the daytime and sleep windows.

**Target and threshold table** (constant `NAT_VENT_HYSTERESIS_F = 1.0°F`):

| Context | `nat_vent_target` | Fan cycles OFF (`off_threshold`) | Fan cycles ON (`on_threshold`) | Hard-exit floor |
|---|---|---|---|---|
| Daytime | `(comfort_heat + comfort_cool) / 2` | `target − hysteresis` | `target + hysteresis` | `comfort_heat` |
| Sleep window | `sleep_heat + hysteresis` | `sleep_heat` (= `target − hysteresis`) | `sleep_heat + 2 × hysteresis` (= `target + hysteresis`) | `sleep_heat − hysteresis` |

*Sleep-window note:* The sleep target is the sleep floor plus one hysteresis step, so the fan cools the home to `sleep_heat` (cycling off there) and then maintains it by re-activating at `sleep_heat + 2 × hysteresis`. The hard-exit threshold (`sleep_heat − hysteresis`) sits one step below the cycling-off point, so the session ends only if indoor temperature falls past `sleep_heat` — i.e., after the fan has already paused.

*Dashboard display note (Issue #415):* `nat_vent_target` is used to compute the cycling band shown on the Status card, but is never embedded as a number in the `automation_status` string itself. `automation_status` is cached for up to `update_interval` (30 min), while `api.py` recomputes `target_band.nat_vent_cycling_band()` live on every dashboard poll — so a number embedded in the cached string can drift from the live band across a sleep-window boundary. Do not reintroduce a numeric target into `automation_status`; the live cycling-band line is the sole place this temperature is displayed.

**Fan cycles off (indoor ≤ off_threshold):**
- `fan_owner.active` is set to `False`; fan deactivated.
- `natural_vent.active` remains `True` — the session is still active.
- `fan_status` sensor reports `"nat-vent (session active, fan idle)"`.
- The comfort band stays armed throughout; the thermostat continues to self-arbitrate.

**Fan cycles on again (indoor ≥ on_threshold):**
- Fan reactivates if `outdoor_temp < indoor_temp` (directional check still applies).
- The on_threshold guard prevents re-activation the moment the fan turns off (1°F dead band).
- **Sensor re-validation gate (Issue #561, `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH` only):** before
  reactivating, `natural_vent.nat_vent_temperature_check()` now calls
  `AutomationEngine._any_monitored_sensor_open()` — the single choke point for "is a monitored
  door/window sensor currently open" (also used by `natural_vent.exit_nat_vent()`, the idle-open reactivation
  gate, and `resume_from_pause()`). If no sensor is open, the session is force-closed via
  `natural_vent.exit_nat_vent()` (with a WARNING log) instead of cycling the fan on. `natural_vent.active` is
  otherwise trusted as a proxy for "windows are open," and this closes the gap where that proxy
  could go stale — e.g. `fan_owner._reconcile_physical_drift()`'s `CORRECT` outcome preserving the
  session (see §E below) after windows had already closed. Not applied to `FAN_MODE_HVAC`: its
  fan-only mode has no separate physical-exterior-airflow requirement (it's the thermostat's own
  blower, not an exhaust fan), and its Issue #134 reactivation path is intentionally allowed to
  re-engage without an open sensor.
- **Outdoor-freshness contract (Issue #561):** `natural_vent.nat_vent_temperature_check()` takes `outdoor` as a
  required keyword-only parameter (mirroring `natural_vent.fan_thermostat_check()`'s existing convention)
  instead of reading `self._last_outdoor_temp` internally. Both real callers
  (`coordinator._async_thermostat_changed`, `automation._thermo_backstop_task`) source it fresh at
  the call site — this was previously the one nat-vent gate in this module that read the cached
  attribute directly rather than receiving a caller-sourced value.

**Hard exit (session ends) — takes priority over cycling:**
The exit hierarchy (§17 Exit Hierarchy above) is evaluated before the cycling logic. Priority 2 fires first if indoor drops to the applicable floor, ending the session (`natural_vent.active = False`) and restoring heat mode. Fan cycling cannot keep the session alive past the hard-exit floor.

**Daytime example** (comfort band [68°F, 74°F], target = 71°F):
1. Indoor = 73°F → fan on, session active.
2. Indoor falls to 70°F (= off_threshold) → fan cycles off, session stays active.
3. Indoor drifts back to 72°F (= on_threshold) → fan cycles on again.
4. Indoor falls to 68°F (= comfort_heat = hard-exit floor) → hard exit; heat mode restored.

**Sleep-window example** (sleep band [65°F, 72°F], `sleep_heat=65`, `hysteresis=1°F`):
1. Indoor = 73°F (above on_threshold 67°F) → fan on, session active.
2. Indoor falls to 65°F (= off_threshold = sleep_heat) → fan cycles off, session stays active.
3. Indoor drifts back to 67°F (= on_threshold) → fan cycles on again.
4. Indoor falls to 64°F (= sleep_heat − hysteresis = hard-exit floor) → hard exit; heat mode restored.

**Fan event `fan_device` field (Issue #374):** All fan-related events — `nat_vent_fan_on`, `nat_vent_fan_off`, `fan_activated`, `fan_deactivated`, `nat_vent_bedtime_continue` — carry a `fan_device` field indicating which hardware was activated: `"whf"`, `"hvac_fan"`, `"both"`, or `"none"`.

**Removed event:** `nat_vent_sleep_ceiling_reached` is no longer emitted. The Priority 0 exit that fired when `indoor_temp ≤ sleep_cool` during the sleep window has been removed. The session now persists through the sleep window, cycling the fan to maintain the sleep floor.

**`fan_status` sensor values** (complete list, including the value added in Issue #374):

| Value | Meaning |
|---|---|
| `"active"` | CA commanded the fan on (nat vent or HVAC fan-only mode); physical state confirmed for WHF |
| `"active (unconfirmed)"` | CA flag `fan_owner.active=True` but WHF physical state reads off — stale flag after manual stop; WARNING logged. Since Issue #510, only shown within the transient ~30s post-command window (`fan.is_recent_command()`); a settled disagreement past that window returns `"inactive"` instead — ground truth wins for display once the transient window has passed. |
| `"nat-vent (session active, fan idle)"` | Nat-vent session alive but fan has cycled off (indoor at or below off_threshold). Since Issue #510, this is only returned when physical ground truth ALSO confirms the fan is off — if `natural_vent.active` is stale but the fan is physically confirmed running, `"running (untracked)"` is returned instead (ground truth wins over the session flag). |
| `"running (manual override)"` | Fan is running; CA's `fan_owner.override_active` flag is set |
| `"running (untracked)"` | Thermostat reports fan running but CA's `fan_owner.active=False` — typical after HA restart or user-initiated fan run. Since Issue #510, also returned when a stale `natural_vent.active` flag disagrees with confirmed-running physical state (see above). Since Issue #571, NOT returned within 30s of CA's own most recent fan command — `"inactive"` instead, since the physical/thermostat signal simply hasn't caught up to CA's own off-command yet (§9e-G). |
| `"inactive"` | Fan is off and CA has no record of activating it |
| `"off (manual override)"` | Override still in effect but physical fan is off (`fan_owner.override_active=True AND fan_owner.active=False`) |
| `"disabled"` | Fan control feature is turned off in configuration |

**Test coverage:** `tests/test_nat_vent_thermostat.py`; golden scenario `nat_vent_thermostat_cycling` (Issue #321). Sleep-window cycling behavior added in Issue #374.

### Night sessions start idle (Issue #1876)

**Occupant view:** on a cool autumn evening with the windows open, the whole-house fan no longer starts the moment a
window opens when the bedroom is only just above the night floor. Before, a fresh start needed only indoor above the
cycling-off point (`sleep_heat`), while a running session switches its fan on only at the on-point
(`sleep_heat + 2 × hysteresis`); the fan's 5-minute minimum run (`FAN_MIN_TOGGLE_INTERVAL_S`) then took the bedroom
(which cools 0.2-0.3 °F a minute under the fan) 1-2 °F under the floor, and the open window kept it there for hours
(replay of Oct/Nov 2026: 4 such nights, heat or a manual +1 °F next morning on 3). Now, in the sleep window, a NEW
session starts **idle**: the session is recorded (window cooling ready; the thermostat is held as after a cycle-off),
the fan stays off, and the in-session cycling rule above switches it on at the on-point. Replay: catches 12 of 13
"too cold" night starts; delays 7 good ones by at most about 1 °F of overnight pre-cooling.

| Start in force | Bedroom vs night on-point (`sleep_heat + 2h`, 68 °F for 66/1) | Session | Fan |
|---|---|---|---|
| Daytime (any site), indoor above the day cycle-off point (`band.off`) | any | starts | on (unchanged) |
| Daytime (any site), indoor at or below `band.off` (Issue #1879) | at or below the off-point (70 °F for 68/74) | starts **idle** | off until the day on-point (`band.on`, 72 °F): a start never runs the fan where the session would stop it at once |
| Sleep window, any start site (window open, idle-open re-entry, paused re-activation, grace-expiry re-check, soft start) | below | starts **idle** (`FanCommandResult.SESSION_IDLE`) | off until the cycling on-point |
| Sleep window | at or above | starts | on |
| Sleep window, runtime refusal (occupant fan override or protected thermostat change, fan-off hold, fireplace, fan switch gave up, blower restriction, indoor unreadable) | below | not recorded (same results as `fan_owner.activate()`), the window pauses HVAC as before | off |
| Sleep window, observe-only | below | not recorded (`DRY_RUN`, no paper sessions #1304) | off |
| A day session still running at bedtime | — | continues | follows cycling (not a new session) |

- **One rule, no copy:** every start question carries `start_idle_cycling` (the live band's cycling inputs: the
  configured hysteresis, the real edges and sleep window, the real fan state);
  `nat_vent_fsm._transition_from_inactive()` asks `nat_vent_cycling.decide_nat_vent_cycling()` (the same pure
  function the live session cycles with: at night as an idle fan, so on only at `band.on`; by day as a running fan,
  so off at or below `band.off`, Issue #1879) and returns `fan_should_be_active`. `natural_vent.start_nat_vent_fan()`
  then either calls `fan_owner.activate()` or starts idle (`fan_owner.suppress_hvac()` for a whole-house fan; the blower's
  `natural_vent.apply_nat_vent_hvac_state()` holds the thermostat Off for the open window as for any blower session).
- **Exits are unchanged** and apply to an idle session as to one whose fan cycled off: window close (heat restored),
  the night hard floor (`sleep_heat − hysteresis`), the day floor once the sleep window ends, outdoor rise, the
  occupant's fan or thermostat change, the indoor-blind stop, observe-only.
- **Economizer:** gated off while any nat-vent session is active (unchanged); a night start below the on-point is far
  below its `comfort_cool` entry anyway. **Soft start (#540):** needs indoor above `comfort_cool`, which is above the
  night on-point on any valid band, so a night soft start always runs its fan; it goes through the same rule.
- **Refusals, one list** (review B-F2): the idle start, `fan_owner.activate()` and the pause's take-over check all read
  `fan_owner.fan_start_refusal()` (no fan, fireplace, the occupant's fan override, fan-off hold, an occupant
  press settling, a protected thermostat change, already running, indoor unreadable, fan switch gave up, a sealed house
  for a whole-house-fan-only install, the blower restriction), in that order. A fan already running is never reported
  as an idle start: the start inputs carry the real fan state and the idle path hands a running fan to
  `fan_owner.activate()` (`ALREADY_IN_STATE`).
- **Heat-side guards apply** (owner decision 2026-12-10): #1872's recent-heating, no-cooling-day and floor-imminent
  start guards refuse a night start exactly as a day start, idle or not (no night exemption); a refused night start
  pauses HVAC for the open window like any refused start.
- **No coexistence with the bedtime advice** (owner decision 2026-12-10): while the bedtime window advice holds (below),
  every start site's FSM question carries `bedtime_advice_holds` and the start is vetoed
  (`VETO_BEDTIME_CLOSE_WINDOWS`, INFO `Nat vent skipped: bedtime window advice holds`); the open window then pauses
  HVAC like any refused start. So no session (idle or with its fan) starts on a night the advice says to close up, and
  Status / Next Automation / the plan never say "window cooling ready" while the advice says close. A session already
  running when the advice begins (a warm evening's day session) is not ended.
- **Surfaces:** the start rows (`sensor_opened` natural_ventilation, `nat_vent_reactivated_while_paused`) carry
  `fan_starts_at` (the on-point) and read "window cooling ready, fan starts at X" (never when the fan already runs);
  the Status fan line reads "{fan}: window cooling ready, fan starts at X" only when the room is below the on-point
  (the cycling rule is what keeps the fan off); otherwise it names the block (`coordinator.fan.nat_vent_held_by()`:
  humid air, outdoor air not suitable, fireplace, the occupant's fan-off pause, outside not cooler, the 5-minute switch
  floor, other). The Next Automation card and the plan read "Natural ventilation (fan starts at X)"
  (`natvent_start.predicted_idle`) when the engine's predicted start would begin idle (`window_advice.predict_nat_vent_start`
  returns `(start, fan_starts_at)`); in the sleep window the prediction reads the predicted curve shifted by today's
  bedroom-vs-main difference when a sleep sensor is configured, so it judges the same room as the live start.

### Bedtime window advice (Issue #1876)

**Occupant view:** Climate Advisor cannot close windows. From 60 minutes before the sleep time
(`BEDTIME_WINDOW_ADVICE_LEAD_MINUTES`) until wake it projects the sleep-window comfort sensor (the bedroom when one is
configured, `AutomationEngine.sleep_comfort_temp_f()`) to wake time with the windows open. If it would reach the sleep
floor before wake, the open-window advice is withdrawn and the occupant is told: "Close the windows before bed — the
bedroom would drop to about X by morning." Advice only.

- **Projection** (`bedtime_window_advice.decide_bedtime_window_advice`): Newton drift toward the forecast overnight low
  (hourly forecast from an hour ago to wake, else the classification's low) at the windows-only rate
  (`nat_vent_gate.resolve_vent_rate(model, mode="window")`, #1872's one rate table: learned `k_vent_window`, else
  `DEFAULT_OPEN_WINDOW_RATE_PER_H` = 0.025/h, never the fan rate); crossing = `nat_vent_gate.hours_to_threshold(bedroom, low, sleep_heat, rate) < hours to wake` (#1872's
  shared helper); "about X" = the projected bedroom at wake.
- **Cooling-need permit:** the start gate's ONE predicate, `nat_vent_gate.nat_vent_cooling_need` (#1872), with the
  same margin (`NAT_VENT_COOLING_NEED_HIGH_MARGIN_F` = 0), the band the gate reads at that moment
  (`natural_vent.nat_vent_start_band`, its `mid`) and the same `EngineFacts` forecast (`forecast_high_24h`, else `day_high_max`):
  no advice while the room is above the band's middle or a forecast high reaches `comfort_cool`. So the advice and a
  fan start can never contradict each other. On a night whose next day is forecast at or above `comfort_cool` (the
  four Oct/Nov nights had 74-75 °F against 74) the advice stays silent and the night start (idle below the on-point)
  is judged by the gate as any start.
- **Surfaces** (review A-F1: "before bed" only before bed, and only when there is something to say):
  - windows gate: `windows_recommended` cleared while the advice holds (lead and night; planned window period ends;
    only clears, the next classification after wake restores it);
  - the Next Action card: `close_windows_before_bed` only before the sleep time with a window open; at any time in the
    period an invitation to open becomes `keep_closed_tonight` ("Keep the windows closed tonight ...");
  - the briefing Windows row: only before the sleep time and only with a window open or the day's forecast
    recommending windows (so the 06:00 briefing on a cold night with everything shut never says "close before bed");
  - one notice per night (`WindowAdviceLive._tick_bedtime_notice`): before the sleep time only, a window open past its delay,
    keyed on the wake date in memory, through the ONE close-the-windows sender and gate shared with the humid (#1692)
    and blower (#1142 D7) pushes (`automation.close_windows_notice_refusal` / `claim_close_windows_notice`: the humid and
    blower pushes one per ventilation session; none within 60 minutes of another of a different kind; an earlier humid
    or blower push in a long session never mutes the bedtime push (review C5); `door_window_pause` preference, no email),
    with an Activity row `bedtime_close_windows_advised`;
  - the start veto above (no session while the advice holds).
- **Wording:** "the bedroom" when a sleep sensor is configured, else "the house" (ICU `room` select; the timeline's
  `timeline.room.*`). One INFO log per outcome change (`Bedtime window advice: outcome=...`).

### Phase 2 Note

Trajectory-aware look-ahead — using the thermal model and short-range outdoor temperature forecast to project the activation window into the future — is deferred to Issue #116.

---

## 18. Automation Logic Table

This is the definitive reference for expected system behavior across all classification contexts and sensor/user events. Every cell describes what the automation engine does when a given event fires in a given classification context.

### Classification Contexts

| Code | Day Type | HVAC Mode / Band | windows_recommended | Window Period |
|------|----------|-----------|---------------------|---------------|
| C1 | Hot | cool | False | N/A |
| C2 | Warm | band `[comfort_heat, comfort_cool]` ¹ | True | In period (6–10 AM) |
| C3 | Warm | band `[comfort_heat, comfort_cool]` ¹ | True | Outside period |
| C4 | Warm | band `[comfort_heat, comfort_cool]` ¹ | False | N/A (outside air does not help: `today_low` too high, or a missing/estimated low) |
| C5 | Mild | band `[comfort_heat, comfort_cool]` ¹ | True (the high reaches `comfort_heat`; otherwise this is a C4-shaped row) | In period (10 AM – 5 PM) |
| C6 | Cool | heat | False | N/A |
| C7 | Cold | heat | False | N/A |

¹ Issue #249: warm/mild days arm a comfort band rather than setting `hvac_mode=off`. The band values shown are for home/guest occupancy; setback bands apply when away/vacation. See [§6e Comfort-Band Programming](#6e-comfort-band-programming-issue-249).

### Events

| Code | Event |
|------|-------|
| E1 | Door/window sensor opens (after debounce) |
| E2 | All door/window sensors close |
| E3 | Grace period expires with sensor still open |
| E4 | Manual HVAC override during pause |
| E5 | Fan mode change |
| E6 | Classification changes (e.g., warm→hot) |
| E7 | User clicks "Resume HVAC (override pause)" |
| E8 | HA restart — coalesce reconciliation fires (Issue #327) |
| E9 | QuietCool RF remote timer event received (Issue #486) |
| E10 | Occupancy returns home (`handle_occupancy_home()`, Issue #1050) |

### Expected Outcomes

| | E1: Sensor Open | E2: All Closed | E3: Grace+Open | E4: Override | E5: Fan Change | E6: Class Change | E7: Resume | E8: Restart Reconcile |
|---|---|---|---|---|---|---|---|---|
| C1 (hot/cool) | Pause HVAC→off, notify | Resume to cool, auto grace | Re-pause, notify | Clear pause, manual grace | Fan override grace; thermostatic loop exits fan if `outdoor ≥ indoor` (§9e) | Re-apply classification | Resume cool, manual grace | Fan adopt-on (nat-vent eligible) or turn-off (not eligible); `Fan reconcile:` logged |
| **C2 (warm/band/win=T/in)** | **Nat-vent starts in the handler when the gate passes** (§6c/§17 — WHF: direction-only; HVAC-fan: blocked once indoor > ceiling); **gate refuses → pause in the handler** (Issue #1211, no planned-window exemption) | No-op (not paused) | **Re-pause or nat-vent hand-off by the same gate** (no planned-window exemption, Issue #1211) | N/A (not paused) | Fan on, band stays armed for `FAN_MODE_HVAC`; for WHF, `apply_classification()` short-circuits before the band write (Issue #392 Fix 1b, §9) | Re-apply band `[comfort_heat, comfort_cool]` (`FAN_MODE_HVAC` only — WHF short-circuits per §9); §6b backstop fires if indoor < comfort_heat | N/A (not paused) | Fan adopt-on (nat-vent eligible) or turn-off; band re-armed by coalesce |
| C3 (warm/band/win=T/out) | No pause (band armed, not paused); same archetype-aware ceiling gate | No-op | N/A | N/A | Fan on, band stays armed for `FAN_MODE_HVAC`; WHF short-circuits per §9 | Re-apply band (`FAN_MODE_HVAC` only); §6b backstop fires if indoor < comfort_heat | N/A | Fan turn-off (outside window period → not nat-vent eligible) or no-fan |
| C4 (warm/band/win=F) | No pause (band armed, not paused) | No-op | N/A | N/A | Band stays armed | Re-apply band; §6b backstop fires if indoor < comfort_heat | N/A | Fan turn-off if physically running (no sensors open → not nat-vent eligible) |
| **C5 (mild/band/win=T/in)** | **Nat-vent starts in the handler when the gate passes; gate refuses → pause in the handler** (same archetype-aware ceiling gate, Issue #1211) | No-op | **Re-pause or nat-vent hand-off by the same gate** | N/A | Fan on, band stays armed for `FAN_MODE_HVAC`; WHF short-circuits per §9 | Re-apply band `[comfort_heat, comfort_cool]` (`FAN_MODE_HVAC` only) | N/A | Fan adopt-on (nat-vent eligible) or turn-off; band re-armed |
| C6 (cool/heat) | Pause HVAC→off, notify | Resume to heat, auto grace | Re-pause, notify | Clear pause, manual grace | Fan override grace; thermostatic loop exits fan if `outdoor ≥ indoor` | Re-apply | Resume heat, manual grace | Fan turn-off (heat day → not nat-vent eligible) or no-fan |
| C7 (cold/heat) | Pause HVAC→off, notify | Resume to heat, auto grace | Re-pause, notify | Clear pause, manual grace | Fan override grace; thermostatic loop exits fan if `outdoor ≥ indoor` | Re-apply | Resume heat, manual grace | Fan turn-off (cold day → not nat-vent eligible) or no-fan |

**Bolded cells** have corresponding test coverage in `tests/test_windows_recommended_integration.py`.

**E10 -- Occupancy returns home (Issue #1050, #1208).** Every context has a restore to defer, because every context arms a comfort band. The restore family is derived from the resolved band's active edge (`_comfort_restore_family()` -> `_band_day_mode()`: ceiling = cool, floor = heat), NOT from the classification label: warm/mild days (C2-C5) carry `hvac_mode` "off" yet are armed, and before Issue #1208 their arrival restore was a silent no-op while the push still said "Restoring comfort temperature" (the away setback stayed up to 30 min). The comfort-edge selector may then arm the other family next to its edge (a mild day next to the floor writes heat); `occupancy_comfort_restored.mode` reports what was armed.

| | No hold | Manual override / unconfirmed change | Door pause or open (non-nat-vent) sensor | Nat-vent / WHF session open |
|---|---|---|---|---|
| C1 (hot/cool) | Restore cool comfort + `occupancy_comfort_restored`; push "Restoring comfort" | **Defer** (`occupancy_restore_deferred`, `manual_override` / `override_confirm_pending`); push says comfort resumes once the change clears | **Defer** (`paused_by_door` / `open_sensor`); push says it resumes once the door/window clears | Unchanged from before #1050 (not a hold) |
| C2-C5 (warm/mild, band) | Restore the band edge for the resolved family (cool at the ceiling, or heat at the floor) + `occupancy_comfort_restored` (Issue #1208) | Defer (same) | Defer (same) | Unchanged (a WHF session still blocks the write; a blower session with a window open keeps the thermostat Off, #1142 D7) -- Issue #1245: the report now says `occupancy_comfort_restore_held` (`whf_session` / `blower_hold`) instead of `occupancy_comfort_restored`, and the welcome-home push says comfort "will resume once ventilation ends" |
| C6 (cool/heat) | Restore heat comfort | Defer (same) | Defer (same) | Unchanged |
| C7 (cold/heat) | Restore heat comfort | Defer (same) | Defer (same) | Unchanged |

**Same label-keyed no-op, same fix (Issue #1208):** `_set_temperature_for_mode()` (the single comfort-restore choke point) now derives the family from the resolved band when no `target_override` is given. That repairs every restore that reaches it on a warm/mild day: arrival home, the door/window-closed restore (`_restore_comfort_after_door_window_close`, including the nat-vent-exit re-arm from Off), the nat-vent sensors-closed exit and the comfort-floor exit, economizer-off (`window_cooling.end`, whose `hvac_mode == "cool"` gate is removed: the economizer ends on a hot day that may be reclassified warm/mild) and dashboard Resume (`resume_from_pause`: the `restore_mode != "off"` guard from Issue #47 is gone; the blind `set_hvac_mode("off")` it protected against stays excluded). A blower ventilation session with a window open keeps the thermostat Off in this choke point too (Rule 3; also closes the same gap on hot/cold days). TOU `target_override` callers are unchanged. **Issue #1541:** these restores go through the same selector, so on a warm/hot day a reading only inside the floor's margin keeps cool instead of arming heat (for example the nat-vent / whole-house-fan comfort-floor exit on a warm day keeps cool; heat arms when a reading is below the floor).

Leaving home (away/vacation) while a change is unconfirmed cancels it and applies the setback (§6a). Tests: `tests/test_occupancy_restore_hold.py` (`TestArrivingHomeHold`, `TestLeavingWithPendingChange`, `TestPureDecisions`).

**Comfort-band model (Issue #249, §6e):** In C2–C5 contexts (warm/mild days), `apply_classification()` now programs a comfort band rather than setting `hvac_mode=off`. The band arms the thermostat with both a floor and a ceiling; the thermostat self-arbitrates between them. Nat-vent and economizer activate the fan only — the band remains armed throughout, so free cooling stays free and the compressor engages only if the breeze can't hold the ceiling.

**Settling guard (Issue #1073, §6f):** in every context C1-C7, an against-the-grain switch (natural side tolerance 0) right after the opposite side ran or the user acted is HELD (no mode write, `comfort_switch_held`) while the house is no more than `comfort_deadband_{day_type}_f` past the target edge, **including the margin zone inside the band**, until `comfort_family_recency_window_min` lapses; going deeper than the tolerance past the edge switches immediately. Cells: E2 (all closed, resume restore), E6 (class change / re-apply band), E7 (user resume), E8 (restart reconcile) and E10 (occupancy home) all go through the selector and the guard, so a restore never flips a shallow overshoot. Tests (names are the contract): `tests/test_comfort_settling_guard.py::test_R2_shallow_breach_after_opposite_ran_holds` (E6), `::test_R6_same_rules_in_every_context` (E2/E7/E10), `::test_R3_ran_source_includes_equipment_commands_and_user_and_survives_restart` (E8), `::test_R5_override_expiry_does_not_undo_user_action` (E4), `::test_R1_deep_breach_switches_immediately` (all cells, deep breach).

**Comfort-floor guard (§6b — SUPERSEDED, see the §6b banner; no `warm_day_comfort_gap` emitter exists):** In C2, C3, and C4 contexts, the band floor (`comfort_heat` while home + awake; `setback_heat` away/asleep) keeps the home from falling below the floor autonomously. The `warm_day_comfort_gap` event and §6b heat-up path remain as a safety backstop for situations where the band has lapsed (HA restart, thermostat reconnect). Test coverage: `tests/test_warm_day_comfort_gap.py`.

**Thermostatic fan loop (Issue #327, §9e):** In all C1–C7 contexts, once the fan is CA-owned and running, `natural_vent.fan_thermostat_check()` re-evaluates on every indoor or outdoor temperature change. The fan is turned off immediately when `outdoor ≥ indoor` — it does not wait for the next 30-minute coordinator poll. See §9e for the full exit hierarchy and trigger-source table.

**Restart reconciliation (E8, Issue #327, §9e):** `fan_owner.override_active` is always cleared on restart; `_do_startup_coalesce` decides adopt-on, turn-off, or no-fan based on live thermostat state. E8 applies uniformly to all contexts — the decision depends on current physical conditions, not the day classification.

**RF remote timer event (E9, Issue #486, precedence corrected by Issue #748):** Applies uniformly to all C1–C7 contexts — like E8, the decision does not depend on day classification. A recognized `timer_*` token calls the same `fan_owner.handle_fan_manual_override()` as E5 (fan manual change), with an optional `duration_override` that makes the grace period last exactly the remote-selected duration instead of the configured `manual_grace_seconds`. While that override is active, suppression is absolute (log-only WARNING) at `fan_owner.deactivate()` for every *routine* automation-driven shutoff (nat-vent cycling, bedtime, comfort-floor breach, economizer-off, etc.) — E1/E2/E3/E6's fan-off outcomes in every context above are suppressed exactly as they are for any other active manual fan override. **Exception (Issue #748):** the hard AC/WHF mutex always wins over this protection — a manual HVAC-mode override detected while the WHF owns HVAC ends the session immediately regardless of the RF timer, via `fan_owner.deactivate(bypass_absolute_override=True)` from the single shared helper `natural_vent.stand_down_whf_for_override_conflict()`. See [grace-periods-spec.md](grace-periods-spec.md#invariants) invariant 10 for the full precedence rule, and [fan-remote-spec.md](fan-remote-spec.md) for the RF event contract.

**Archetype-aware nat-vent ceiling and structural WHF/AC exclusion (Issue #392):** In C2/C3/C5, E1/E3 (reactivation) now consistently apply the archetype-aware ceiling threshold from §6c/§17 across all four reactivation gate sites (`handle_door_window_open()`, `natural_vent.check_natural_vent_conditions()`, `natural_vent.nat_vent_temperature_check()`, `_re_pause_for_open_sensor()`) — `FAN_MODE_HVAC` blocks reactivation once indoor exceeds `comfort_cool` (unchanged from before #392); `FAN_MODE_WHOLE_HOUSE`/`FAN_MODE_BOTH` reactivates purely on outdoor/indoor direction. In E5/E6, `apply_classification()` now short-circuits before the comfort-band write when a WHF session owns the thermostat (§9), and the `fan_owner.owns_hvac()` choke-point guard in `_set_hvac_mode()`/`_set_temperature()` (§9) makes WHF/AC mutual exclusion structural for every cell in this table, not just the ones exercised by nat-vent. All six automation entry points relevant to this table (`apply_classification`, `handle_door_window_open`, `handle_all_doors_windows_closed`, `natural_vent.check_natural_vent_conditions`, `_re_pause_for_open_sensor`, `natural_vent.nat_vent_temperature_check`) are additionally serialized by `self._decision_lock` (§9g) so that concurrent E1/E3/E5/E6 triggers cannot interleave on shared engine state.

This logic table MUST be kept current for any changes to automation behavior.

### Blower-mode and open-window decision rows (Issue #1142)

| Situation | Whole-house fan | `hvac_fan` (blower) |
|---|---|---|
| Window open past the debounce, a fan session may start (full gate or soft start) | Handler starts the session directly (no "HVAC paused" message first); HVAC suppressed | Handler starts the session; thermostat switched **Off**, blower on; never an armed band |
| Same, but the start is vetoed (forecast peak, thermal floor), locked out, or the occupant's fan-off hold is in force | HVAC paused and announced | HVAC paused and announced |
| Scheduled routine / comfort-band guard finds a window open and a fan session is about to take over | Pause kept, **no** notification | Pause kept, **no** notification |
| Same, but the fan cannot start: a runtime refusal (#1225) or no sensor reads open past its delay (only a dark sensor, last reading open, holds the pause -- #1298) | Pause kept and announced | Pause kept and announced |
| Window opens inside Climate Advisor's OWN (automation) grace | Rule 3: no hold. Start if the nat-vent FSM says so (full or soft start), otherwise pause now (forecast veto and gate failure alike); notify unless a fan session is about to take over | same |
| Window opens inside an occupant-side manual grace (dashboard resume, no override) | Held unless a fan session would really start now | same |
| Ventilation ends (outdoor rise, ceiling, comfort floor, away ceiling) with a window still open | Window pause recorded, thermostat Off at that moment (away: setback lands when the window closes) | Same, plus the armed band (if any) is switched Off immediately; closing re-arms in one write (no flap) |
| Indoor rises above `comfort_cool` during blower ventilation | n/a | AC stays off; one "close the windows" push per session |
| The occupant changes the thermostat during ventilation | Their change is protected | Their change is protected (never overwritten) |

### Test Reference Mapping

| Cell | Test File | Test Name |
|------|-----------|-----------|
| C2×E1 | test_windows_recommended_integration.py | test_pauses_inside_warm_planned_window_when_gate_refuses (+ tests_ha/test_door_open_in_period_1211.py) |
| C5×E1 | test_windows_recommended_integration.py | test_pauses_inside_mild_planned_window_when_gate_refuses |
| C1×E1 | test_windows_recommended_integration.py | test_pause_still_fires_for_hot_day |
| C2×E1 (grace) | test_windows_recommended_integration.py | test_pause_without_grace_inside_planned_window |
| C2×E3 | test_windows_recommended_integration.py | test_grace_expiry_repauses_during_window_period |
| C2→C1×E6 | test_windows_recommended_integration.py | test_classification_change_warm_to_hot_enables_pause |
| C3×E1 | test_windows_recommended_integration.py | test_pause_fires_outside_window_period_with_active_hvac |
| C2×E6 (band armed) | test_warm_day_comfort_gap.py | TestWarmDayBandArmingReplacesComfortGap — band `[comfort_heat, comfort_cool]` armed; §6b backstop only if band lapses |
| C4×E6 (band armed) | test_warm_day_setback.py | TestWarmDayBandArming::test_warm_day_dual_thermostat_uses_single_cool_setpoint |
| C2×E5 / C3×E5 / C5×E5 (band stays armed on nat-vent) | test_window_hvac_interaction.py, test_door_window.py | Band remains armed when fan activates; no `hvac_mode=off` issued |
| C2×E6 / C5×E6 (band applied on re-classification) | test_thermostat_program.py, test_production_harness.py | `apply_classification` arms band `[comfort_heat, comfort_cool]` (occupied+awake, any day type) |
| C1–C7 × any heat/cool setpoint write (explicit awaited `set_hvac_mode` before the setpoint when live mode differs; 120 s dedupe; no switch for `None`/`unavailable`/`unknown`) | test_hvac_mode_switch_decision.py, test_hvac_mode_switch_sensi.py | Issue #1049 — `decide_explicit_mode_switch`; Sensi-like Off thermostat ends in heat |
| C1–C7 × any climate write (`_call_climate` blocking; FAILED -> one episode-gated `hvac_command_failed`, REJECTED skipped quietly, TIMEOUT = unknown not failed; `hvac_command_recovered` closes) | test_hvac_command_visibility.py | Issue #1049 |
| C1–C7 × any heat/cool write (mode read-back at 10 s / 130 s; `hvac_mode_not_applied` / `hvac_mode_applied_recovered`; excluded during override, WHF, pause, dry-run, unavailable) | test_hvac_mode_alignment.py, test_hvac_control_issues.py | Issue #1049 — `decide_mode_alignment` |
| All C × any cycle with automation OFF (observe-only: orphan release, setpoint-nudge retry, mode switch before write, WHF drift off-command send nothing; `fan_orphan_released` marked `dry_run`; no `setpoint_nudge` / `hvac_mode_not_applied`) | test_observe_only_gates.py, test_teardown_static.py (T7c) | Issue #1108 |
| All C × any mode or setpoint write while the only thermostat is `unavailable` (not sent, `FAILED`, no episode; one update cycle on its return) | test_thermostat_unavailable_command_2173.py (unit and real-HA) | Issue #2173 — `_refuse_while_unavailable`, `resend_after_outage` |
| All C × thermostat `unavailable`/`unknown` -> X state change (not an override at the four detection sites) | test_availability_recovery_override.py | Issue #1049 — `is_availability_recovery` |
| C1/C6/C7 x E10 (arriving home: held while manual override / unconfirmed change / door pause / open non-nat-vent sensor -> `occupancy_restore_deferred`, no `occupancy_comfort_restored`; no hold -> restore as before; nat-vent unchanged; deferred event windowed) | test_occupancy_restore_hold.py | `TestArrivingHomeHold` -- Issue #1050 |
| C1/C6/C7 x E10 (leaving home with an unconfirmed change cancels it and applies the setback) | test_occupancy_restore_hold.py | `TestLeavingWithPendingChange` -- Issue #1050 |
| C1/C6/C7 x E10 (chart target band shows the setback while the restore is held; accessor `occupancy_restore_hold_reason()`) | test_phase2_coordinator_followups.py | `TestBandRestoreHold`, `TestOccupancyRestoreHeldAccessor` -- Issue #1050 |
| C1/C6/C7 x bedtime (a write < 30 s old skips bedtime only when it was inside the sleep period; unset sleep config keeps the old skip) | test_bedtime_recent_write_guard.py | `TestBedtimeRecentWriteGuard` -- Issue #1050 |
| All C x E2 (closed->closed / unavailable->closed re-report skipped unless paused / nat-vent / fan session live; `old_state=None` proceeds; restart-while-paused still clears) | test_door_window_restart_flood.py | `TestRestartFlood` -- Issue #1050 |
| C1/C6/C7 x E5 and C2/C3/C5 x E5 (WHF fan-on ignored by the command entity: retry once without grace, then give up with one warning; `assumed_state` / unavailable / manual / HVAC-fan left alone) | test_fan_command_readback.py | `TestReadback`, `TestFanEntityOn` -- Issue #1050 |
| All C x any cycle (house off-target > 1 F for 3 h with no equipment in the needed direction -> `hvac_output_stall`, push only; quiet exclusions; recovery; 12 h reminder) | test_comfort_stall.py | `TestDecideComfortStall`, `TestStallShell` -- Issue #1050 |
| C1/C6/C7 x E1 (window opens while a manual override is confirmed or pending, grace 0 or running: no pause, HVAC stays as the occupant set it; override-less grace/automation grace unchanged; grace expiry with the sensor still open (E3) re-pauses) | test_protect_manual_change.py | `TestLaterWindowDoesNotPauseTheOccupantsChange`, `TestGraceExpiryStillSwitchesOffForAnOpenWindow` -- Issue #1133 |
| C1/C6/C7 x E1 (#655 real-gate bypass during a manual grace with a viable nat-vent gate: no fall-through pause) | test_protect_manual_change.py | `TestBypassDoesNotFallThroughToAPause` -- Issue #1148 |
| All C x nat-vent exit (sensors closed or still open) with a protected override: fan stops, `fan_owner.pre_fan_hvac_mode` released, no HVAC write / grace / pause | test_protect_manual_change.py | `TestNatVentExitKeepsTheOccupantsChange` -- Issue #1147 |
| setpoint-only change while the thermostat is Off (both fan modes): ignored, no override / confirmation / grace | test_protect_manual_change.py, tests_ha/test_second_change_p4_1325.py | `TestSetpointChangeWhileTheThermostatIsOffIsIgnored` -- Issue #1325 (retires #1131/#1157) |
| two distinct changes inside 5 min: both emit `override_detected`, identical repeat suppressed; journal keeps the newer episode protected | test_override_dedup.py, test_promise_journal.py, tests_ha/test_second_change_p4_1325.py | `TestDedupSuppressesOnlyIdenticalRepeats1325`, `TestIssue1325TwoChangesInsideFiveMinutes` -- Issue #1325 |
| C1/C6/C7 x setpoint-only override with matching mode, confirm expiry: ACTIVE_PROTECTING_OVERRIDE, `_grace_active` True | test_protect_manual_change.py | `TestSetpointOnlyOverrideLandsProtecting` -- Issue #1146 |
| C1/C6/C7 x own fan start (min-runtime / economizer) with a confirmed or pending protected active mode: refused | test_protect_manual_change.py | `TestOwnFanStartsRefuseAProtectedActiveMode` -- Issue #1133 F-D |
| C1/C6/C7 x temperature-only change while the WHF owns HVAC (confirmed or pending): ignored -- fan keeps running, no HVAC write, no override recorded or counted; mode change unchanged (#714); a non-numeric setpoint registers nothing | test_protect_manual_change.py | `TestSetpointChangeWhileWhfOwnsHvacIsIgnored`, `TestNonNumericSetpointRegistersNothing` -- Issue #1133 (owner decision 2026-10-31) |
| C1/C6/C7 x pending change self-resolves: window pause applied now, reclassify requested | test_protect_manual_change.py | `TestPendingChangeThatSelfResolvesAppliesTheWindowPauseNow` -- Issue #1133 F-E |
| All C x door pause with a failing notify service: pause recorded, HVAC restored on close | test_protect_manual_change.py | `test_door_pause_is_recorded_and_restored_even_when_notify_raises` -- Issue #1133 M3 |
| C1/C6/C7 x thermostat setpoint echo of CA's own command with a missing prior setpoint (30-120 s late): not an override | test_protect_manual_change.py | `TestLateCaEchoWithMissingPriorSetpoint` -- Issue #1133 L6 |
| C1/C6/C7 x thermostat change (pending or confirmed, any grace incl. 0) then the occupant runs the WHF: the change is replaced (pending cancelled, never confirmed -- not as `off` on a hot day either); when the fan session ends CA resumes its own plan (a CA-initiated stop also restores what the fan paused), nothing is revived; a press of the thermostat's own fan (`hvac_fan`) or a mode+`fan_mode` change in one event replaces nothing | test_protect_manual_change.py | `TestFanSessionEndRestoresThePreFanModeAndResumesCaPlan`, `TestPendingChangeIsDroppedByAFanPress`, `test_a_pending_change_is_replaced_by_a_fan_press_and_never_confirms`, `TestOnlyAWholeHouseFanPressReplacesAThermostatChange` -- Issue #1133 (owner principle 2026-10-31) |
| C1/C6/C7 x thermostat-blower press (`hvac_fan`; any fan_mode) with a confirmed or pending heat/cool change, any grace: change kept (pending stays pending, timer intact), no HVAC suppression under `whole_house_fan`/`both`; WHF entity/RF press still replaces + suppresses; blower On->Auto does not end a WHF RF-timer override (and vice versa); a mode change + fan-off in one event still processes the fan-off | test_protect_manual_change.py | `TestOnlyAWholeHouseFanPressReplacesAThermostatChange`, `TestOnePredicateGatesTheWhfConsequences`, `TestAFanOffReportOnlyEndsItsOwnFansOverride`, `test_a_mode_change_event_still_processes_the_fan_off_direction` -- Issues #1133, #1163, #1164 |
| All×E8 (coalesce: turn-off, no nat-vent) | _(test-ref pending)_ | restart clears `fan_owner.override_active`; coalesce turns off fan when nat-vent not eligible |
| All×E8 (coalesce: adopt-on) | _(test-ref pending)_ | coalesce adopts running fan as CA nat-vent when conditions hold; `natural_vent.active=True` |
| C1×E5 / C6×E5 / C7×E5 (thermostatic exit: `outdoor ≥ indoor`) | _(test-ref pending)_ | `natural_vent.fan_thermostat_check` turns fan off on `outdoor ≥ indoor` before next 30-min poll |
| D×E5 (economizer: `outdoor ≥ indoor` blocked) | _(test-ref pending)_ | economizer `window_cooling.check` rejects activation when `outdoor ≥ indoor` |
| C2/C3/C5×E1/E3 (archetype-aware ceiling, `FAN_MODE_HVAC` blocks reactivation past ceiling) | test_nat_vent_activation.py, test_fan_control.py | Issue #392 Fix 1 — function names pending as of this doc pass; see files directly |
| C2/C3/C5×E1/E3 (archetype-aware ceiling, `FAN_MODE_WHOLE_HOUSE` reactivates direction-only past ceiling, incl. #392 repro sequence) | test_nat_vent_activation.py, test_whole_house_fan_hvac_suppression.py | Issue #392 Fix 1 — function names pending as of this doc pass; see files directly |
| C2/C3/C5×E5/E6 (`fan_owner.owns_hvac()` choke-point guard blocks active-mode writes; `apply_classification()` WHF short-circuit) | test_whole_house_fan_hvac_suppression.py, test_fan_control.py | Issue #392 Fix 1b — function names pending as of this doc pass |
| All×E1/E2/E3/E5/E6 (idempotent `fan_owner.activate()`/`fan_owner.deactivate()`; no duplicate `fan_activated`/`fan_deactivated` on redundant calls) | test_fan_control.py | Issue #392 Fix 1c — function names pending as of this doc pass |
| All×E1/E2/E3/E5/E6 (`_decision_lock` serializes the six entry points; no interleaved execution under `asyncio.gather()`) | test_nat_vent_activation.py | Issue #392 Fix 3 — function names pending as of this doc pass |
| Fan archetype activity-log labels (`fan_activated`/`fan_deactivated`/`fan_manual_override`/`fan_cancel` render `fan_device`) | test_activity_renderers.py | Issue #392 Fix 2 — function names pending as of this doc pass |
| All×E9 (`event_type` → hours parse, all timer tokens + non-timer ignored) | test_fan_remote.py | TestParseRemoteTimerEvent |
| All×E9 (`duration_override` sets exact grace duration; `timer_none`/physical path use configured default) | test_fan_remote.py | TestDurationWiring |
| C1/C6/C7×E1/E3/E5/E6 (`fan_owner.deactivate`/`natural_vent.fan_thermostat_check` suppressed + WARNING while E9 timer active) | test_fan_remote.py | TestSuppressionAbsoluteWithRemoteTimer |
| All×E9 (last-wins refresh; grace expiry clears override and resumes) | test_fan_remote.py | TestLastWinsRefresh, TestGraceExpiryResumes |
| All×E8/E9 (RF timer does not survive restart — clean-slate) | test_fan_remote.py | TestRestartCleanSlate |
| All×E9 (coordinator dispatch: event → shared `fan_owner.handle_fan_manual_override()`) | test_fan_remote.py | TestCoordinatorFanRemoteDispatch |
| Any C×any E, during a configured `cost_period` schedule's lead-time window (TOU scheduler, Issue #786 — orthogonal to day classification, not a new C/E code) | test_scheduler.py, test_tou_precondition.py, test_target_band.py, test_status_sensors.py, tools/simulations/pending/issue_786_*.json | Pre-conditions toward the comfort-band floor/ceiling (whichever `resolve_comfort_heat()`/`resolve_comfort_cool()` resolves) ahead of a scheduled `cost_tag="high"` window; zero new "coast" code once the window starts — see [TOU Scheduler Spec](scheduler-spec.md) |
| Home/Guest×heat or cool day, during a high-cost period whose schedule says "During the period: Lower" (Issue #1984 part B) | test_tou_peak_1984b.py, tools/simulations/golden/tou_home_*period_lower*_1984.json | Heating floor lowered (cooling ceiling raised) by the schedule's "Lower by", never past the safety limit (`safety_limits`, Vacation fallback); context `tou_peak_lower`; edge timer + 5-minute backstop restore the normal range at the period end — see [TOU Scheduler Spec, During the period](scheduler-spec.md#during-the-period-issue-1984-part-b) |
| Any occupancy×heat or cool day, during a high-cost period whose schedule says "During the period: Off" (Issue #1984 part C) | test_tou_peak_1984c.py, tests_ha/test_tou_peak_off_1984c.py, tools/simulations/golden/tou_*period_off*_1984.json | Heating floor held at the lowest safe temperature on a heating day (cooling ceiling at the highest on a cooling day; `safety_limits`, Vacation fallback) through `safety_hold` (`HOLD_PEAK_OFF`), only when that moves the edge outward (never warmer, never cooler in summer); context `tou_peak_off`; edge timer + backstop restore the normal range on time; Activity `tou_peak_floor_reached` — see [TOU Scheduler Spec, During the period](scheduler-spec.md#during-the-period-issue-1984-part-b) |
| Any C×any E, a bank whose schedule has "Pre-heat no higher than" / "Pre-cool no lower than" (Issue #1984) | test_tou_preheat_limit_1984.py, tests_ha/test_tou_preheat_limit_1984.py, tests_ha/test_tou_bank_surfaces_1404.py, tools/simulations/golden/tou_home_*_1984.json | The bank target is capped at the schedule's limit (Away / Vacation: the limit snapped to the thermostat's step toward the setback edge); a limit at or past the setpoint in force at the period start means no bank (`TOUPhase.NONE`, `limited`). Recorded once per bank as `tou_bank_limited` — see [TOU Scheduler Spec, Pre-heat and pre-cool limits](scheduler-spec.md#pre-heat-and-pre-cool-limits-issue-1984) |
| Home/Guest while awake, any C, during a comfort period (Issue #2004) | test_comfort_periods_2004.py, tests_ha/test_comfort_periods_2004.py, tools/simulations/golden/comfort_period_*_2004.json | The period's `heat` / `cool` replace `comfort_heat` / `comfort_cool` from its start to its end, first in the list wins; away, vacation, asleep or unreadable = the saved comfort temperatures; a manual change keeps its grace |
| Away/Vacation, any C, from the resolved start of an arrival window to its end plus the grace (Issue #1981) | test_arrival_window_1981.py, test_arrival_window_live_1981.py, tests_ha/test_arrival_window_1981.py, tools/simulations/pending/arrival_window_*_1981.json | The home band; context `arrival`; an arrival ends the window; nobody came = Away / Vacation again with one notice |
| Home/Guest, any C, ahead of a wake-up (plain or from an awake schedule) or a comfort period with Start early on (Issues #2004, #2008, #2054) | test_early_start.py, test_start_early_live.py, test_start_early_plain_wake_2054.py, tests_ha/test_start_early_plain_wake_2054.py, tests_ha/test_start_early_2004.py, tools/simulations/golden/*_starts_early_*.json | From the resolved start to the set time the band's floor (heating) or ceiling (cooling) is the one of the set time; context `early_start`; off = no change |

---

## 19. Chart Activity Bar Invariants

The temperature forecast chart displays four activity bars fed by `ChartStateLog.append()` in `coordinator.py`. All five append call sites must use these helper methods — do not substitute raw thermostat state strings.

| Bar | Field name | Required source | Frontend color |
|---|---|---|---|
| HVAC | `hvac` | `chart.hvac_action()` | `"heating"` → red; `"cooling"` → blue; `"fan"` → green; others → no segment |
| Fan | `fan` | `fan.is_running()` | `true` → green |
| Windows Recommended | `windows_recommended` | `bool(self._current_classification.windows_recommended) if self._current_classification else False` | `true` → amber |
| Windows Open | `windows_open` | `openings.any_open()` | `true` → green |

**Critical invariants:**
- The `hvac` field MUST be the thermostat's `hvac_action` attribute string (`"heating"`, `"cooling"`, `"fan"`, `"idle"`, `"off"`) — never the `hvac_mode` state (`"heat"`, `"cool"`). Mode strings produce invisible segments.
- Use `chart.hvac_action()` at every append site. It records `hvac_action` as reported (owner decision 2026-11-13: the #109 fan→heating/cooling remap is gone; a fan is never a run).
- Use `fan.is_running()` for the `fan` field — never `fan_owner.active` directly. The helper includes ground-truth thermostat fallback for untracked fan runs.

**Five append sites in coordinator.py:**
1. Classification change event (event-driven)
2. 30-minute poll (periodic)
3. Manual override event (event-driven)
4. HVAC action transition event (event-driven)
5. Occupancy moment (`chart.add_occupancy_row()`, Issue #1425): `event=occupancy_change` when the occupancy changes (leaving, coming home, guest/vacation) and `event=occupancy_setback` when the away timer expires and the setback is applied or skipped. The band schedule is re-resolved first, so the row carries the new occupancy's band; the Away strip and the band then change at the real moment, not at the next poll.

The 30-minute poll site's `pred_indoor` selection is covered by real-code tests that
call `PredictionsLive.select_pred_indoor()` and the real chart-log append
(see §20 Test coverage); the remaining sites are covered by the other
`tests/test_coordinator_chart.py` classes.

---

## 20. Chart Log Write Guards

### Bug A — `indoor` is null on a tick where the sensor is unavailable (CORRECTED, Issue #1033)

If the thermostat is in `unknown` or `unavailable` state — as occurs during an HA
restart — `indoor_temp` is `None` for that 30-minute tick and the chart-log `indoor`
field is written as null, so a restart artifact never becomes a spike on the actual
indoor line.

**`pred_indoor` is NOT gated on `indoor_temp` (write-always, Issue #1039).** An earlier version of this section
claimed `pred_indoor` and `pred_outdoor` were only written when `indoor_temp` is
available. The code in `_async_update_data()` (the `chart_log append: event=30min_poll`
block) does not do that: when `indoor_temp is None` it emits only a `DEBUG` line
(`"chart log: indoor_temp unavailable — indoor logged as null; pred_indoor still written ..."`;
before Issue #1039 the wording said "skipping pred_indoor write", which was false), then
calls `PredictionsLive.select_pred_indoor(now_dt) -> (value, source)`, which
returns the first-write-wins prediction archive value (`_lookup_pred_archive`, source
`"archive"`), else, only during warm-up, `last_predicted_indoor[0]["temp"]` (source
`"ode-warmup"`), else `(None, "none")`. The 30-minute append and its later source-tag
DEBUG both use this one method. The value is written regardless of `indoor_temp`, so
during a sensor outage the chart log holds `indoor=null` with a real `pred_indoor`; this
is harmless because the archived prediction was made ~4 h earlier and does not depend on
the current reading (no consumer computes pred − actual, and chart buckets average
non-null values only). The earlier tests named `test_pred_indoor_not_written_when_indoor_temp_none`
/ `test_pred_indoor_written_when_indoor_temp_available` tested a local copy of a guard
production no longer had; they were removed in Issue #1039 and replaced by tests of the
real method.

### Bug B — plausible indoor temperature range filter

Indoor temperatures read from the thermostat or a dedicated sensor entity are
validated against a physical plausibility range defined by module-level
constants:

| Constant | Value | Meaning |
|---|---|---|
| `_MIN_PLAUSIBLE_INDOOR_F` | 40.0 °F | Below this the reading is treated as a sensor glitch |
| `_MAX_PLAUSIBLE_INDOOR_F` | 110.0 °F | Above this the reading is treated as a sensor glitch |

Values outside this range cause `readings.indoor_temp()` to return `None` rather
than propagating the bad reading into the chart log. Since Issue #1033 the per-call
log line is `DEBUG`; the outage is announced once per episode instead (see "Indoor
sensor failure reasons and announcements" below). The most common trigger is a thermostat that briefly echoes
its new setpoint into `current_temperature` during a setpoint-only transition;
if the 30-minute coordinator tick fires at that moment, the out-of-range value
would otherwise appear as a permanent spike on the actual indoor line.

The range check applies to both the `TEMP_SOURCE_SENSOR` /
`TEMP_SOURCE_INPUT_NUMBER` branch and the `TEMP_SOURCE_CLIMATE_FALLBACK`
branch of `readings.indoor_temp()`.

### Bug C — sleep-window bedroom sensor override (Issue #895)

An optional `sleep_indoor_temp_entity` config field lets the user point at a
second, bedroom-area sensor. While the sleep schedule window is active
(`_in_sleep_window(dt_util.now(), config)`) and somebody is home (below), `indoor_temp.py`'s
`resolve_indoor_temp_with_provenance()` tries that sensor first for the
*comfort-facing* reading — the value every comfort/display/control consumer
(chart, compliance tracking, automation setpoint decisions) receives via
`readings.indoor_temp()`/`_get_indoor_temp_f()`. Outside the window, or when the
field is unset, behavior is unchanged from Bug B above.

**Not while nobody is home (Issue #1826).** The sleep window is a clock rule, but the bedroom sensor stands in for the
room only while somebody sleeps there: `indoor_temp.sleep_sensor_counts(in_sleep_window, occupancy_mode)` is the window
AND occupancy `home`/`guest`. On `away`/`vacation` (the setback band, which `select_comfort_band()` already ranks above
sleep) the room's reading is the primary indoor sensor's (thermostat, finer or dedicated sensor), so the setback is judged against the thermostat and the Status card,
chart, briefing and `sleep_indoor_sensor_active` all show it (one reading, no second "judging" reading). The one
builder of the resolver's arguments is `indoor_temp.indoor_resolver_kwargs()`, used by the engine
(`_indoor_resolver_kwargs`) and the coordinator (`readings.indoor_reading`); the same predicate gates the
bedroom-sensor listener and its health episode, the plan's `_sleep_loop_edges` ignores away/vacation segments, and the
AI cross-validation judges the same reading against the same active band through the coordinator's own tolerance gate.
The thermostat-recalibration fallback (#1676) is unchanged: a thermostat reading falsely high is still a reason to read
the sleep sensor, away or not. The remote-sensor loop (#1194) keeps its context by the clock (`_get_indoor_reading`):
its gate (`DEFER_OCCUPANCY`) already closes it on away/vacation and keeps a stranded offset to clear on return, so
returning home mid-window reads the bedroom again before the loop's one fresh step. A switch caused by occupancy is an
`indoor_source_changed` row with reason `away or vacation: thermostat only` (and `sleep window started` on return);
`occupancy.apply_confirmed_change` refreshes the source at once. Comfort incidents carry `indoor_primary_f` (the primary source's reading:
thermostat, finer sensor or dedicated sensor) beside `indoor_f`. Tests: `tests/test_away_indoor_source_1826.py`,
`tests_ha/test_vacation_indoor_source_1826.py`, golden `tools/simulations/pending/issue_1826_*`.

**Fallback, not failure.** If the sleep sensor's state is missing, non-numeric,
non-finite, outside the same `[MIN_PLAUSIBLE_INDOOR_F, MAX_PLAUSIBLE_INDOOR_F]` band
as Bug B, or stale (below), resolution falls through to the primary source — the
function never returns an unavailable reading just because the sleep sensor failed.
Automation must never stall overnight because a bedroom sensor's battery died. The
resolver itself no longer logs a per-call `WARNING` and keeps no counter: the former
module-level `_sleep_sensor_miss_streaks` dict (an INFO-then-WARNING escalation on the
3rd consecutive miss, advanced by both the coordinator and the engine, so cadence-
dependent and shared across zones using one sensor) was **removed in Issue #1033**.
The failure is reported in `IndoorTempReading.sleep_reason` and announced once per
episode by `sensor_health.refresh()` (INFO log, `indoor_sensor_unavailable`
with `role=sleep`). The resolver's `"Using sleep indoor sensor" entity=<id> value=<X.X>°F` line is `DEBUG` on every call (Issue #1194 a:
the outer loop resolves every minute, which made the old per-call `INFO` ~600 lines a night); since Issue #1230 R1c the
resolver keeps no memory (the former log-only `_logged_indoor_source` is gone) and writes no INFO.

**Indoor source changes (Issue #1230 R1c).** The single owner of the "which sensor is the room read from" INFO line is
`sensor_health_live._note_indoor_source()`, called only by `sensor_health.refresh()` (event loop, zone context). It
compares `IndoorTempReading.source_entity` (the comfort-facing sensor: thermostat attribute, thermostat's finer
sensor, dedicated indoor sensor or sleep sensor) with the one last announced for the zone and, on a real change,
writes exactly one INFO line and emits one `indoor_source_changed` Activity event:
`Zone "<entry title>": room temperature now from "<new friendly name>" (<new id>, <role>, <value>°F) instead of "<old
friendly name>" (<old id>, <role>, <value>°F): <reason>`. Roles: `thermostat`, `thermostat's finer sensor`,
`dedicated indoor sensor`, `sleep sensor`. Friendly name is the HA state's `friendly_name`, falling back to the id; a
reading that cannot be read now shows `no reading`. Reasons: `finer sensor proven` / `finer sensor available again`,
`finer sensor unavailable|stopped updating|reading out of range|not found — using the thermostat`, `more than 1.0 °F
apart`, `two candidate sensors`, `setting off`, `sleep window started`, `sleep window ended`, `away or vacation: thermostat only`, `sleep sensor not usable
(<reason>)`, `sleep sensor reporting again`, `indoor sensor setting changed`. Rules: nothing while
`_startup_coalesce_active`; the first announcement after it (nothing announced yet) is a `... room temperature using
"<name>" (<id>, <role>, <value>°F)` line with no event; a moment with no usable reading changes nothing (the outage is
`indoor_sensor_unavailable`'s job, and the same sensor coming back is not a switch); a companion that flaps while out
of use is silent, while a return to a sensor after a switch is logged. The previous sensor's value is read at that
moment without refreshing any cache. Event payload: `zone, from_entity, from_name, from_role, from_value_f,
to_entity, to_name, to_role, to_value_f, reason`. Tests: `tests/test_indoor_source_log_1230.py` The gate and the line/event writer are `_source_changed()` / `_announce_source()`, shared since Issue #1455 with the three chart humidity roles (`humidity_source_changed`, [Chart Log Spec](chart-log-spec.md#humidity-source-changes-issue-1455)).

**Provenance, computed once.** `resolve_indoor_temp_with_provenance()` returns
an `IndoorTempReading(value, source_entity, primary_value, reason, sleep_reason)` — `value`/
`source_entity` are the (possibly swapped) comfort-facing result; `primary_value`
is *always* the unswapped primary-source reading, computed in the same call.
`reason` is why the primary source produced no reading (`None` = healthy);
`sleep_reason` is why the sleep sensor was not used, populated only while the sleep
window is active with a sleep sensor configured (`None` otherwise, and `None` when the
sleep value was used). The last two fields are trailing and defaulted, so 3-argument
constructions still work.
`readings.indoor_reading()` (readings_live.py) is the one place status
(`sleep_indoor_sensor_active`, surfaced on the Status card per this project's
Status Card Ontology rules) and thermal-learning sampling (see §22.x below)
read from — neither re-derives "was the sleep sensor used" independently.

The range check, unit conversion, and fallback-on-failure semantics are
identical to the primary-sensor path in Bug B — this feature extends the
resolver, it doesn't introduce a second set of rules.

### Bug D — thermostat companion sensor (Issue #1230 R1b)

**Occupant view:** many thermostats report `current_temperature` in whole degrees (69) while the same physical device also exposes a finer `sensor.*` with `device_class: temperature` (68.54, ~0.18 F steps). Comfort decisions (heat/cool edges, nat-vent, ODE ceiling guards, swing learning, the chart's `indoor`) then react to the real temperature instead of 1 F steps. A thermostat without such a sensor, or any doubt about the sensor, behaves exactly as before.

**Where:** `indoor_temp.resolve_indoor_temp_with_provenance(..., companion=CompanionSensors)` via `_resolve_companion_f()`. The coordinator owns one `CompanionSensors` (candidates from `discover_companion_temp_sensors`, which skips a sensor whose own name says outdoor / outside / exterior / floor, see the [Chart Log Spec](chart-log-spec.md#indoor-sensors-field-issue-1230-r0) and its 900 s refresh, plus the `proven` latch) and shares it with its `AutomationEngine` (`engine.indoor_companion`), so both resolve the same value. With no holder (headless harness, no registry, or the option set to `off`) resolution is byte-identical to Bug B/C.

**Rules.** Applies only to the `climate_fallback` source (`sensor` / `input_number` are explicit user choices and are never overridden). Per reading a candidate must pass, in order: parse, plausibility (40-110 F), the 12 h stale rule, then
1. *consistent* - `|companion_f - climate_f| <= COMPANION_CONSISTENCY_F` (1.0 F; the thermostat's value is the rounded companion, anything wider is a different sensor or room);
2. *finer, latched* (Issue #1775 reworked the proof; the latch is now persisted) - `companion.proven` gains the entity when a consistent companion (rule 1, checked on every reading) meets either: (a) a fractional value while the thermostat's own attribute is whole-degree (the original rule, evaluated in each reading's native unit); or (b) it is demonstrably finer than the attribute: each side's resolution is the smallest step between its distinct values seen (16 kept per side; at least 5 attribute values and 4 companion values needed), the companion's step is at most 0.8 of the attribute's (`COMPANION_PROOF_FINER_RATIO`), and the current reading sits off the attribute's grid. A companion that is as coarse as the thermostat, coarser (a whole-degree sensor beside a 0.1 C attribute), frozen (too few distinct values) or without enough history is never latched; it simply is not used. It is not used before it is latched (no flapping on a whole reading). Consistency (1.0 F) is checked on every reading, so a sensor in another room (more than 1 F away) cannot prove; a sensor that is close but not clearly finer is also not proven.
3. *persisted* - the proven set is saved in the per-entry state file as `companion_proven` (`{companion entity: thermostat entity it was proven against}`, additive key, absent = empty, restored in `async_restore_state` before the first resolution; restore only checks the thermostat entity matches). On save, a companion that the device discovery does not list is dropped, including when the discovery found nothing at all, but only once a discovery has really run (`CompanionSensors.discovered`; an empty answer while Home Assistant is still starting does not count, so a registry that is not ready cannot erase the latch). A restart, update or options reload therefore keeps using the finer sensor (it used to forget it and flip the room's sensor, splitting cycles into `cycle_sensor_swap`).
4. *hold-off* - a proven companion that is in use and then reads unavailable, stale or implausible is held at its last good value while that reading is no older than `COMPANION_HOLD_OFF_SECONDS` (300 s) and still within 1.0 F of the thermostat's current reading; then the reading falls back to the thermostat as before (with its `indoor_source_changed` entry). An inconsistent reading is never held, and the held state is cleared whenever the thermostat itself has no reading, so a value from hours ago is never served.

With several candidates, one is used only when exactly one passes; if more than one passes the result is `ambiguous` (thermostat reading kept, noted once at INFO). If the climate attribute itself is unreadable the companion is not consulted: the failure is exactly today's.

**Provenance.** `IndoorTempReading.companion_entity` (the sensor that supplied the primary reading, else None) and `companion_reason` (why a candidate was not used: `not_proven`, `inconsistent`, `unavailable`, `stale`, `implausible`, `entity_missing`, `non_numeric`, `non_finite`, `ambiguous`; None when used or no candidate). When used, `primary_value` is the companion value and `source_entity` names it (the thermal model's always-primary sample is therefore the finer value); the sleep-window sensor still takes priority over both for `value`, unchanged.

**Announcement.** `sensor_health.refresh()` -> `_note_companion()` tracks the sensor in use every call (it drives the Settings label) and notes ambiguity once at INFO; it writes no switch line. The one INFO line and the `indoor_source_changed` Activity entry per real change of the room's sensor (companion -> thermostat reading, or back) come from `_note_indoor_source()` (Issue #1230 R1c, see "Indoor source changes" under Bug C). A reason change while the companion stays out of use is silent; a flapping companion therefore produces one line per real change.

**Setting.** `thermostat_companion_sensor` = `auto` (default; also when the key is absent) / `off` (exact pre-0.9.2 behavior), in Options > Temperature Sources. Read at resolve time by both the coordinator and the engine.

**Status label.** Settings tab, `indoor_temp_source`: `Thermostat (finer sensor — sensor.x)` while in use ([REST API](rest-api.md)).

**State matrix** (`tests/test_thermostat_companion_1230.py`, 112 combinations, coordinator path and engine path asserted identical):

| Dimension | Values |
|---|---|
| Indoor source | `climate_fallback`, `sensor` |
| Companion | none; one consistent fine; one inconsistent (> 1 F); unavailable; stale; two both usable; two with one unavailable |
| Thermostat attribute | whole (69); fractional (68.5) |
| Setting | `auto`, `off` |
| Sleep window | off, on |

| Condition | `value` / `source_entity` | `primary_value` |
|---|---|---|
| `sensor` source (any companion) | dedicated sensor | dedicated sensor |
| `climate_fallback`, `off` | thermostat | thermostat |
| `auto`, no candidate | thermostat | thermostat |
| `auto`, fine companion, attribute whole | companion | companion |
| `auto`, fine companion, attribute fractional | thermostat (`not_proven`) | thermostat |
| `auto`, inconsistent / unavailable / stale | thermostat | thermostat |
| `auto`, two candidates both usable | thermostat (`ambiguous`) | thermostat |
| `auto`, two candidates, only one usable | that one | that one |
| any of the above with the sleep window on and a sleep sensor | sleep sensor | as in the row |

**Direct `current_temperature` readers left on the thermostat attribute** (reviewed Issue #1230 R1b): `coordinator._async_thermostat_changed` change check (an equality "did the thermostat report something new" trigger, and the override/echo comparison of the thermostat's own values; the resolved value used by the reactive checks it triggers is the resolver's); `ai_skills_context` display string and AI-context read (describe the thermostat entity, not a decision input); `indoor_temp.read_indoor_sensors_f` (chart-log `indoor_sensors` deliberately logs the thermostat's own attribute AND the companion as separate keys). Consequence: no new wake-up is registered for the companion, so a companion tick between thermostat events is picked up by the next event or cycle.

### Bug E — thermostat recalibration after a furnace high-limit trip (Issue #1676)

**Occupant view:** a few times a week the furnace overheats and its high-limit safety shuts it off while the room is still below the setpoint. In the same second the hallway Ecobee (both `climate.*` `current_temperature` and its finer companion sensor) jumps 6.7-7.4 °F, holds 2-4 min, steps down and decays back over 9-42 min, while a sensor elsewhere (the bedroom) does not move. Climate Advisor used to read a 75-76 °F room that was really 68-69 °F, flip between the thermostat and its finer sensor, feed the false readings to thermal learning, and the AI report called it an unexplained artifact.

**Evidence (owner's HA history Nov 13-21, 83 heating runs):** all 10 episodes (11 jumps of 3 °F or more; Thu 11-19 09:59 is a second jump inside the 09:55 episode) start 0-3 s after `hvac_action` heating -> idle, below the setpoint, after runs of 12.4-15.1 min with no blower purge; the 73 normal runs were 10.5 min or less and 71 ended with a purge. The jump comes at the shutdown itself, not after a later restart (the next heating run started 8 min to 21 h later). One trip (Fri 11-20 11:54) first reported 32 °F for 3 s, consistent with the thermostat rebooting. Normal finer-sensor steps are at most 0.36 °F, normal 5-min rises at most 1.44 °F.

**Detection** (`thermostat_recal.ThermostatRecal`, pure; one per zone owned by the `recalibration` part, shared with the engine as `engine.indoor_recal`): on the `climate_fallback` source only, a rise of `RECAL_JUMP_F` = 2.5 °F between two readings of the thermostat's side (`IndoorTempReading.primary_value`) at most `RECAL_JUMP_WINDOW_S` = 300 s apart, with `hvac_action` heating within `RECAL_HEATING_RECENT_S` = 600 s (the old state of the event counts). Settled: within `RECAL_SETTLE_MARGIN_F` = 1 °F of the reading before the jump for `RECAL_SETTLE_HOLD_S` = 300 s; `timed_out` after `RECAL_MAX_S` = 3600 s. A None reading (unavailable, implausible) changes nothing. Replayed over the 9 days the rules flag exactly the 10 episodes (also with the jump at 1.0 °F and no heating gate) and settle each 8.8-41.8 min after the jump. In memory only: a restart mid-episode forgets it. Fed by `recalibration.observe()`, first in `_async_thermostat_changed` (before evidence, swing, runtime, cycle and decisions read the new state) and first in `sensor_health.refresh()`.

**Fallback** (`indoor_temp.resolve_indoor_temp_with_provenance(recal=...)`): while active, the comfort-facing `value` / `source_entity` come from the first configured sensor not on the thermostat's device that reads now (sleep sensor, then a dedicated `indoor_temp_entity` left in the config; sleep-sensor read rules), named in `recal_entity`; the sleep-window swap still comes first. `primary_value` is unchanged. Coordinator and engine resolve the same value, so every consumer of the comfort reading (decisions, the #1679 comfort gate `comfort_score.control_tolerates`, P7, incidents, chart `indoor`) judges the same sensor. With no such sensor, `value` stays the thermostat's (warn only).

**Announcements:** start = one WARNING `Thermostat recalibration detected: zone=... thermostat=... reading=... before=... jump=...`, a `thermostat_recalibration_started` Activity event, and the zone's Repairs issue `thermostat_recalibration_<entry_id>` (persistent, fixable, severity warning, `data` `{entry_id}`; translation `thermostat_recalibration` or `thermostat_recalibration_no_alternate`; placeholders zone, thermostat, sensor, time). Refreshed at each episode; HA keeps an ignored issue ignored while trips continue; removed with the zone (`async_remove_entry`), never on a reload. Its lifecycle follows Home Assistant's Repairs pattern since Issue #1880 (see "Notice lifecycle" below). End = INFO (WARNING when `timed_out`) `Thermostat recalibration ended: ... how=... minutes=...` and `thermostat_recalibration_ended`. The source switch each way is the ordinary `indoor_source_changed` row with reason `thermostat recalibrating after the heating stopped` / `thermostat settled after recalibrating`. Status: `coordinator.data["thermostat_recalibration"]` = `{since, entity, name}` (API `status.thermostat_recalibration`), one line on the thermostat's card; `sleep_indoor_sensor_active` stays false for the fallback.

**Learning:** every learning read goes through `coordinator.learning_pause.indoor_f()` (None while active): v3 observation samples are skipped, a session starting meanwhile is not started (`indoor_unavailable`), swing on/off readings and coast feeds are None, and the cycle recorder sees no readings. At the start the open coast windows are dropped unrecorded and the cycle recorder gets a `gap("unavailable")` (an open cycle keeps its clean part). Chart rows written meanwhile carry `recal_false` (the climate entity and its device's sensors); `predictor_v4.samples_from_chart_log` skips those sensors, the primary node when it is one of them, and `indoor` when the row's `band_sensor` is one of them. Readings are still logged as received.

**Issue #1545 (1.0.9):** the same shape is now one resolver, `learning_pause.exclusion(now)` (`paused` / `learning_off` / `recal`), shared with the per-zone Thermal learning switch. Chart rows carry `learn_excl`; the v4 sample builder hard-breaks at a `paused` / `learning_off` row, and for a `recal`-only row keeps the non-thermostat sensors but no longer holds the thermostat's pre-recal value across the span (it used to hold the last good reading across a masked row for up to 2 h, which also affected the `recal_false` rows above). See [thermal-model-v3-spec.md](thermal-model-v3-spec.md) and [predictor-v4-spec.md](predictor-v4-spec.md).

**Setting:** `thermostat_recalibration_guard` (Options > Temperature Sources, default on; off = exactly the earlier behavior).

| Condition | `value` | learning | Repairs | log |
|---|---|---|---|---|
| guard off, or `sensor` / `input_number` source | unchanged | unchanged | none | none |
| jump while heating recent, sleep or dedicated sensor reads | that sensor | paused | `thermostat_recalibration` | WARNING + 2 events |
| same, no other sensor (or it is unreadable) | thermostat (false) | paused | `..._no_alternate` | WARNING |
| same, sleep window with the sleep sensor in use | sleep sensor (unchanged) | paused | yes | WARNING |
| jump without heating in the last 10 min | unchanged | unchanged | none | none |
| settled (within 1 °F for 5 min) | thermostat again | resumes | stays (see below) | INFO + `indoor_source_changed` back |
| 60 min without settling | thermostat again | resumes | stays | WARNING |

**Notice lifecycle (Issue #1880, Home Assistant's Repairs pattern).** *Occupant view:* the furnace tripped four times on 2026-12-10, but the occupant had ignored the notice once on 2026-11-24 and never heard about any trip again. Home Assistant brings a notice back only by deleting it when the problem is really gone and creating it again when the problem returns (an ignored issue "stays ignored ... until it is deleted and created again"). So:

- **Gone** = no trip for `RECAL_ISSUE_QUIET_DAYS` = 7 days. The last trip time is saved in the zone's state (additive key `thermostat_recal_notice`: `{last_trip, ignore_forever}`, `recal_notice.RecalNotice`); the 5-minute thermal tick (`recalibration.tick`) deletes the notice once the quiet spell is over (INFO `Thermostat recalibration Repairs notice removed`). The next trip raises a new notice, which shows even if the old one was ignored. A notice with no stored trip time (raised before #1880) starts its quiet spell at the first tick.
- **While trips continue** the notice is only refreshed, so an ignored one stays ignored.
- **Guard switched off** (`thermostat_recalibration_guard`): deleted at the next tick (nothing is detected any more); the forever flag is dropped.
- **Fix step** (`repairs.ThermostatRecalRepairFlow`, a menu, as Shelly, Z-Wave JS and Synology DSM do): "It's been fixed" deletes the notice now (the next trip shows a new one); "Ignore until it stops and comes back" = `ir.async_ignore_issue(..., True)`, the same as Home Assistant's own Ignore; "Ignore forever" also sets `ignore_forever`, so the quiet-spell delete skips it. The coordinator listens to `EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED`: when the occupant un-ignores the notice (or it is deleted) the flag is dropped. No timed snooze (owner decision 2026-12-10).

| Notice state | Trip while trips continue | Trip after a quiet week | Occupant action |
|---|---|---|---|
| never acted on | refreshed, shown | new notice (old one deleted after the quiet week) | — |
| ignored (HA Ignore or "until it comes back") | refreshed, stays hidden | new notice, shown | Unignore: shown now |
| "Ignore forever" | refreshed, stays hidden | refreshed, stays hidden | Unignore: shown now, flag dropped |
| "It's been fixed" | new notice, shown | new notice, shown | — |
| HA restart / zone reload | unchanged (trip time and flag saved; no delete on unload) | same | same |
| zone removed | deleted | — | — |
| guard switched off | deleted | — | — |
| downgrade | the flag is ignored; the notice behaves as before #1880 (ignored for good) | — | Unignore still works |

Tests: `tests/test_thermostat_recal_1676.py` (state machine, resolver, coordinator, v4, renderers), `tests/test_repairs_pattern_1880.py` (notice lifecycle, Fix step), `tests_ha/test_thermostat_recal_1676.py` (real HA: entry and exit with and without an alternate, Repairs ignore survives a second episode and a reload; on a virtual clock: ignored -> quiet week -> trip -> shown; "Ignore forever" -> quiet week -> trip -> still hidden -> restart -> Unignore -> shown; "It's been fixed" -> next trip shown; guard off deletes).

### Dew-point facts (Issue #1690)

**Occupant view:** a humid 76 °F and a dry 76 °F feel different mostly through moisture, which a dew point measures
(76 °F at 60 % is a 61 °F dew point, at 35 % a 46 °F one). Before any rule may act on it (the #1507 waves 2-3: humid
fan-start guard, window advice, humid overcool), Climate Advisor carries the house's and the outside air's dew point
in the decision facts. Since Issue #1691 the humid-air guard on fan starts reads them
([below](#humid-air-guard-on-fan-starts-issue-1691)), since Issue #1692 the window advice
([below](#humid-air-window-advice-issue-1692)), since Issue #1693 the `hvac_fan_restrict_mode` "cooled within
2 h" clause reads the indoor one
([`hvac_fan_restrict_mode`](#hvac_fan_restrict_mode--heatcoolboth-restriction-issue-835)), and since Issue #1694 humid
overcool ([below](#humid-overcool-issue-1694)); unknown always means today's behaviour.

- **One resolver, two outputs.** `humidity_sources.resolve_humidity_paired` picks the humidity source exactly as the
  chart does ([Chart Log Spec](chart-log-spec.md#humidity-and-feels-like-fields-issue-1414)) and also says through
  which entity's device it was found. The chart logs that raw value; `humidity_facts.read_dew_point` (pure) adds:
  - **Same-device pairing, one temperature per sensor.** A sensor found on the thermostat's device pairs with the
    thermostat's `current_temperature`; one found on the bedroom or outdoor sensor's device pairs with that sensor;
    the user's chosen humidity entity pairs with a temperature sensor on its own device; the climate
    `current_humidity` attribute with the climate's own temperature. Temperatures are read exactly as the temperature
    readers read them (the configured unit, `read_sensor_state_f` / `read_attribute_temp_f`), so the dew point never
    pairs with a different number from the one the decisions act on; only the weather entity is read in its own
    `temperature_unit` (as the forecast is). No same-device temperature -> `no_temperature` (indoor; outdoor see
    the weather fallback below).
  - **Unit.** A humidity sensor whose unit is not `%` (or has none) -> `wrong_unit`.
  - **Freshness** (`temperature.is_sensor_stale`, on the humidity and on its temperature): indoor
    `HUMIDITY_INDOOR_FRESHNESS_MINUTES` (= `REMOTE_OFFSET_FRESHNESS_MINUTES`, 120 min); outdoor
    `OUTDOOR_SENSOR_STALE_HOURS` (6 h), so outdoor temperature and humidity go stale together. Fails open without
    timestamps, as everywhere. The one exemption rule, `temperature.stale_check_applies` (an `input_number` helper,
    by domain or by its configured source), is shared with the indoor resolver and `readings.read_outdoor_sensor`.
  - **Recalibration (#1676).** While the thermostat recalibrates after a heating shutdown, a dew point paired with the
    thermostat or a sensor on its device is `recalibrating` (unknown). When the bedroom sensor took over the room
    reading, the dew point follows it.
  - **Glitch** (`paired_glitch`, shared with the outdoor temperature path): exactly 0 % RH with exactly 32.0 °F, or a
    first reading of exactly 32.0 °F after the sensor was `unavailable` / `unknown` (within
    `SENSOR_RECONNECT_SETTLE_S` = 30 s; `ReconnectWatch`, fed by the outdoor sensor's listener; the 5-minute sample
    also observes humidity entities, but only catches a reconnect a tick happens to straddle). The reader also counts
    a lone 0 % RH as a glitch (no real air is that dry), so a thermostat reconnect drops only that reading.
    Temperatures outside the indoor 40-110 °F (`indoor_temp.MIN/MAX_PLAUSIBLE_INDOOR_F`) / outdoor -60-150 °F
    bands -> `implausible`.
  - **Dew point:** `feels_like.dew_point_f` (Magnus, 17.62 / 243.12 °C), the one function; research scripts and
    simulations call it.
- **Which room.** Indoor: the room CA is reading (`indoor_role_for` on the comfort reading): in the sleep window the
  bedroom, falling back to the day room when the bedroom has none (dew point is house-wide: the bedroom reads 2-5 %
  RH higher only because it is cooler). Outdoor: the outdoor sensor's humidity, else the weather entity's `dew_point`
  (its own `temperature_unit`), else its `temperature` with its `humidity`.
- **Outdoor weather fallback (Issue #1709).** Occupant view: with a humidity-only outdoor sensor (no temperature on
  its device) the outdoor dew point used to be unknown, so the humid-night guard never acted. Now, for the OUTDOOR
  role only, a humidity sensor whose same-device temperature is missing (`no_temperature`), unreadable
  (`unavailable`, `entity_missing`, `non_numeric`, ...) or stale falls back to the weather entity through the same
  reader path used when no outdoor humidity sensor is configured (its `dew_point`, else its `temperature` +
  `humidity`; the stale, plausibility and glitch checks apply to the weather values). The fact's source then names
  the weather (`weather.x#humidity`, paired `weather.x#dew_point` / `#temperature`); `DewPoint.fallback_from` /
  `fallback_reason` keep the sensor and why. A stale humidity reading with a fresh, readable temperature, a wrong
  humidity unit or an implausible / glitching sensor temperature do NOT fall back (unknown as before). The
  temperature is checked first, so a sensor whose humidity is stale AND whose temperature is missing or unreadable
  (a dead device) does fall back to the weather; a weather entity that is unusable too leaves the sensor's reason. Indoor stays strict (same device only). Logged once per change by `note_outdoor_dew_point` (the
  5-minute sample, `_source_changed` / `_announce_source`): `Zone "<z>": outdoor dew point using weather service
  weather.x#dew_point (dew_point_f=68.00): outdoor humidity sensor <id> has no usable temperature (<reason>)`, and a
  `now from ... instead of ...` line when the sensor pair answers again; installs that never fall back log nothing.
  The chart keeps the sensor's raw humidity. Tests: `tests/test_outdoor_dp_weather_fallback_1709.py`.
- **Smoothing.** The coordinator's 5-minute tick (`outdoor_air.sample_humidity`, the only writer) stores one sample per
  signal in `DewPointHistory`; the fact is the median of the last `HUMIDITY_MEDIAN_WINDOW_MINUTES` (15 min) of samples
  plus the reading at the decision. The window belongs to one humidity source: a sample or reading from another
  source (the sleep-window edge, a sensor falling back) restarts it, so the median never mixes two rooms. A lasting
  unknown (no source, stale, unavailable, wrong unit, recalibrating) makes the fact unknown at once and forgets the
  samples; a glitch (including a lone 0 %) only drops that reading.
- **Facts.** `EngineFacts.indoor_dew_point_f`, `outdoor_dew_point_f` (None = unknown), the humidity source each came
  from (`indoor_dew_point_source`, `outdoor_dew_point_source`, for a later display next to the chart's source) and
  `humid_latches` (names of the humid latches that are on), built by `build_engine_facts` (which
  `StaticEngineInputs.build_facts` now also calls). Later rules read these fields only, never the raw resolver
  (pinned by `tests/test_chart_humidity_1414.py::test_humidity_reaches_only_the_dew_point_reader`). Latches step on
  the 5-minute tick through the one hysteresis helper `latch_above(value, on, off, was_on)` (on at `on`, stays on
  while above `off`, off at or below `off`, unknown releases); `humidity_facts.LATCH_SPECS` holds the H1 wetter
  latch and the H2 restrict latch `hvac_fan_restrict_humid` (indoor, 55 / 54 °F, Issue #1693), and
  `step_humid_latches` adds the configured ceiling latch (Issue #1691). The device lookups the readers use are cache-only, so building facts never reads the entity
  registry (safe on any thread).
- **Missing inputs (for the #1507 rules that will read these facts):**

| Indoor DP | Outdoor DP | H1 ceiling | H1 relative | H2 | H3 |
|---|---|---|---|---|---|
| known | known | yes | yes | yes | yes |
| unknown | known | yes | no | today's rule | off |
| known | unknown | no | no | yes | yes |
| unknown | unknown | no | no | today's rule | off |

The outdoor dew point is unknown only when the outdoor humidity source AND (since Issue #1709) the weather entity
are both unusable: a humidity-only outdoor sensor reads the weather's dew point instead.

**Outdoor temperature reconnect glitch (Issue #1689).** `coordinator.readings.read_outdoor_sensor` (the single reader of the
dedicated outdoor sensor) applies `paired_glitch` to every reading: the humidity on the outdoor sensor's own device
(cache-only lookup) at exactly 0 % with exactly 32.0 °F, or a first reading of exactly 32.0 °F within 30 s after the
sensor came back from `unavailable` / `unknown` (the listener notes it), is `implausible`. The weather service then
answers until the sensor's next reading or the 5-minute outdoor refresh, whichever comes first (the existing fallback,
logged and announced like any outdoor-sensor fallback: one `outdoor_sensor_fallback` "changed" row, then
`outdoor_sensor_recovered`). Any other first reading (52.9 °F, even with its humidity still at 0 %) is used at once.
A genuine 32.0 °F first reading is therefore held off for at most one refresh tick. Occupant view: after an 8-hour
outage the outdoor sensor reported 0 % / 32.0 °F for 3.6-4.6 s; a decision taken then (window advice, nat-vent,
heating plans) could have acted on a false freezing reading. Before, 32 °F passed the -60 °F plausibility floor.
The indoor path already rejects 32 °F (`MIN_PLAUSIBLE_INDOOR_F` = 40).

Tests: `tests/test_humidity_facts_1690.py`, `tests_ha/test_humidity_facts_realha_1690.py`.

### Humid-air guard predicate (Issue #1691)

**Occupant view:** on a muggy night the whole-house fan or open windows would pull wetter air into the house, and
short AC runs barely dry it again; on a dry night the same fan is free cooling. One pure predicate decides which,
so the fan starts and the window advice can never disagree.

- `humidity_facts.humid_air_verdict(indoor_dp_f, outdoor_dp_f, *, ceiling_f, latched)` (and the bool
  `humid_air_blocks`, and `humid_air_verdict_from_facts(facts, ceiling_f)` on an `EngineFacts`) blocks when:
  - **ceiling:** outdoor DP >= the ceiling (option `humid_air_guard_ceiling_f`, 55-70 °F, default 65 °F); released at
    or below the ceiling - 1 °F (latch `humid_air_ceiling`); or
  - **wetter than the house:** outdoor DP >= 55 °F AND outdoor DP >= indoor DP + 2 °F; released once outdoor DP
    <= 54 °F or the gap <= 1 °F (latch `humid_air_wetter`, one `latch_above` on the derived signal
    `outdoor_wetter_margin` = min(outdoor - 55, outdoor - indoor - 2), on at 0, off at -1).
  - Reason `ceiling` wins over `wetter_than_house` when both hold.
- **Latches live in the facts, the veto is stateless.** `step_humid_latches(dew_points, state, ceiling_f=...)` is
  the one step (`LATCH_SPECS` plus the configured ceiling spec from `humid_air_latch_specs`); the coordinator's
  5-minute tick keeps its result in `EngineFacts.humid_latches`, and each decision takes the same step from those
  latches with the decision's dew points, so a decision between ticks keeps the hysteresis.
- **Missing inputs** (the table above): the ceiling needs only the outdoor DP; the relative clause needs both;
  unknown never blocks (today's behaviour). Option `humid_air_guard_enabled` Off (`ceiling_f` None) never blocks.
- **Option** (`humid_air_ceiling_from_config`): On at 65 °F by default; a stored value outside 55-70 °F is clamped,
  a non-number falls back to 65 °F. The options form shows and takes it in the configured unit (°C: 12.8-21.1 in
  0.1 steps), stored as an absolute °F dew point; an untouched value never drifts.

Tests: `tests/test_humid_air_guard_1691.py`.

### Humid-air guard on fan starts (Issue #1691)

**Occupant view:** on a muggy night neither the whole-house fan nor the HVAC blower starts a ventilation session,
the economizer does not switch its fan on, a session whose fan cycled off does not get it back, and a whole-house
fan's min-runtime cycle waits; with the windows open HVAC stays paused for them (household rule 3). A house with no
fan is unaffected (no fan, no air pulled in: it keeps its economizer AC run). This lane does not withdraw window
advice ([Issue #1692](#humid-air-window-advice-issue-1692) does, through the same predicate). A dry night is unchanged; unknown humidity or the option Off is today's behaviour. A running
session is never ended by humidity (D4, start-only).

| Fan start | Where the guard sits | On humid air |
|---|---|---|
| Window open, idle-open re-entry, paused-by-door reactivation, grace-expiry re-check, routine re-check (all 5 live start profiles, full gate and the #540 soft start) | guard 3 of `nat_vent_gate.decide_nat_vent_start_veto` (`NatVentStartVetoInputs.indoor_dew_point_f` / `outdoor_dew_point_f` / `humid_latches` / `humid_ceiling_f`, defaulted = not asked), evaluated by the FSM only when a gate would start | veto `humid_air`: `INACTIVE` with `vetoed_state`; the window-open handler pauses (`PAUSE_START_VETOED`) |
| "Next Automation" prediction (`NAT_VENT_START_PREDICTION`, `humid_guard=False`) | not asked per future hour (no forecast humidity); the scan (`coordinator`, natural-ventilation candidate) is skipped while the live verdict blocks | no "Natural ventilation at HH:MM" promise while humid |
| Economizer (`window_cooling._check`, a MAINTAIN / COOL_DOWN start from `INACTIVE`, only when a fan exists: `fan_available_for_nat_vent`) | `fan_limits.humid_air_blocks_fan_start("economizer")` before `fan_owner.activate`; a running economizer's cool-down -> maintain change is not a start and keeps its fan; a fan-less house keeps its cool-down AC run | economizer stays `INACTIVE`, re-asked next tick |
| Mid-session cycling-on (`natural_vent.nat_vent_temperature_check`) | `fan_limits.humid_air_blocks_fan_start("nat_vent_cycling")` | fan stays off, session stays active |
| Min-runtime cycle, whole-house fan only (`fan_owner._cycle_on`) | `fan_limits.humid_air_blocks_fan_start("min_runtime")` | deferred (`fan_owner._defer_min_runtime_cycle`, shared with the sealed-house deferral), retry in `WHF_SEALED_CYCLE_RETRY_S` (300 s). Scope differs on purpose: the economizer and cycling-on guards run inside a window-ventilation session (air in through the window, whatever fan moves it); a blower install's min-runtime cycle runs with the windows shut and only recirculates indoor air, so it is left to the H2 HVAC-fan restrict |

- **Predicate:** `humidity_facts.humid_air_verdict` on `EngineFacts` (see the predicate section above); the engine
  reads it through `fan_limits.humid_air_verdict(now)` (pure).
- **Visibility:** one `nat_vent_humid_skip` Activity row per humid spell (payload `reason`, `outdoor_dew_point`,
  `indoor_dew_point`, `ceiling`, `starter`, `fan_device`) and one INFO log line `Fan start skipped: humid outdoor
  air (<at or above the ceiling|wetter than the house>) starter=<starter> outdoor_dew_point_f=<x> indoor_dew_point_f=<y>
  ceiling_f=<z> -- the fan is not started` (dew points through `humidity_facts.fmt_dp_log`), DEBUG on repeats.
  The spell ends on the coordinator's 5-minute dew-point tick when no H1 latch is on
  (`fan_limits.note_humid_spell_over`, the one reset site, so a humid night after a dry windows-shut day still
  writes its row). Status page: a line on the outdoor card, "Fan not started: humid
  outside (dew point X, ...)", only while the guard would refuse a start that could happen (a fan exists for
  ventilation, whatever the day type: `fan_limits.humid_air_status_verdict`; `humid_air_guard` in the status API,
  `api.humid_air_view`, catalog `status.humid_air.blocking_ceiling` / `_wetter`).
- **Hysteresis granularity:** the latches are kept only by the 5-minute tick; each decision re-steps them from the
  tick's state with its own dew points and does not write back (the veto is stateless by design). Two decisions in
  one tick at 65.0 then 64.9 °F therefore give block, then clear. Accepted: the guard never stops a running fan, so
  this cannot toggle a fan; do not add a second latch store.
- **Sim harness:** `nat_vent_humid_skip` maps to its own outcome (`tools/sim_harness/outcomes.py`, rule-8 note).
- **Two-zone installs:** each zone judges its own indoor dew point; a zone without indoor humidity gets the ceiling
  only (missing-input table).

Tests: `tests/test_humid_fan_guard_1691.py`; Tier-A scenarios `tools/simulations/golden/humid_air_1691_*.json`
(promoted after owner review, #1507). Each one pairs its outdoor humidity with a dedicated outdoor temperature sensor
(`outdoor_temp_source: sensor`), so every golden tier, real Home Assistant included, can run it.
### Humid-air window advice (Issue #1692)

**Occupant view:** on a muggy evening Climate Advisor no longer tells you to open the windows: muggy outdoor air makes
the house stickier, and short AC runs barely dry it again. With a window already open you get one push, "Humid outside
(dew point 67°F): close the windows and the AC will take over." A dry evening, the guard switched Off, or unknown
humidity (no sensor, stale, glitch) is the behaviour before #1692.

Every surface reads the ONE verdict the fan starts read, `coordinator.outdoor_air.humid_verdict()` =
`fan_limits.humid_air_verdict(now)` (#1691, with the coordinator's facts passed in; the one rule, `humid_air_verdict_from_facts` + `humid_air_ceiling_from_config`) (the latches of the 5-minute
tick, stepped with the decision's own dew points), so the fan and the advice can never disagree:

| Surface | Humid (guard blocks) | Code |
|---|---|---|
| Windows gate (`windows_recommended`) | cleared, after the temperature reasons (INFO `Window advice withdrawn: humid outside reason=... outdoor_dp=... indoor_dp=... ceiling=...`); only ever clears, the next classification (30-minute cycle) restores it once the latch releases | `window_advice.apply_outdoor_gate` |
| Planned window period | ends with the advice (`openings.check_planned_window_end`): a window left open then pauses HVAC through the existing pause-only reconcile (rule 3). Intended: a humid night is not a window night | `consume_planned_window_exit_edge` |
| Learning (window compliance) and the chart | the day's `DailyRecord` "windows recommended" flag and the chart row's `windows_recommended` read the gated flag: the record's flag latches "recommended at any point today", so a day the guard withdraws all day is not a window day (no compliance credit or miss), a day it withdraws for part of the day still is; the chart row is not green for advice while it blocks. Intended (owner plan #1507 H1) | `day_record.ensure`, chart rows |
| Live direction rule | `_outdoor_direction_ok` answers False (humid air never helps, whatever its temperature) | coordinator |
| Next Action card | no branch may invite opening: any card that advises opening (`timeline_surfaces.advises_opening`) becomes `keep_closed_humid` "Keep windows closed for now — it's humid outside (dew point X). I'll update the plan if it dries out." (the card follows the live verdict, so it invites opening again within one tick of the release); a window physically open gets `close_windows_humid` "Close the windows — it's humid outside (dew point X)." (after the occupancy / time-of-use guards) | `status.next_action` |
| Plan list / briefing window step | the running open step is held (`held.direction_veto.humid`, `CardLive.humid_dp_f`); an open window's close step says `timeline.card.close_humid`; `timeline_windows(...).vetoed == "humid"` | `timeline_surfaces.apply_direction_veto` |
| Night strategy | tonight's options that open windows (windows, fan) are withheld on the LIVE latch (`night_strategy.withhold_outdoor_air`, on every read: the timeline amend and the REST view); closed and the blower stay and the pick is re-made. Tonight's future hours have no humidity forecast: deferred with the other forecast layers | `TimelineLive._apply_night`, `TimelineLive.night_payload` |
| Briefing | written while the guard blocks: the day's plan is not a window plan (a copy of the classification with the window flags off), the Windows row says "Closed for now — humid outside (dew point X); I'll update the plan if it dries out". The SHOWN text regenerates when the guard engages or releases (`BriefingLive._humid_blocking`, saved in `briefing_state`; a state from before 0.9.76 reads as "not blocking"); the morning push itself is never re-sent. A briefing stored before 0.9.76 is restored with the new humidity slot empty (`briefing._FULL_SLOTS_ADDED`) | `briefing.generate_briefing_msg` |
| Status line | the ONE humid-air line of #1691, `humid_air_guard` (`api.humid_air_view`, live from `fan_limits.humid_air_verdict()`; element `#status-humid-air` on the dashboard). While the guard blocks it says the window advice is withheld; with a fan for ventilation it also says the fan was not started: "Fan not started, no open-window advice: humid outside (dew point X, at or above the ceiling Y)", fan-less "No open-window advice: humid outside (...)" (`status.humid_air.blocking_ceiling` / `_wetter`, `fan` select; payload `fan`) | `api.humid_air_view` |
| Operation timeline | `TimelineSnapshot.humid_air_blocks` (the live latch): no CA nat-vent start step is promised for a window period, and no predicted start; a running session's stop step stays (D4). The night strategy's fan / window advice is withheld with its options (`withhold_outdoor_air`), so with the CA start step gone it never tells the occupant to run the fan or open up instead (REVIEW-W2A-C N2) | `operation_timeline.build_timeline`, `TimelineLive._snapshot` |
| Close-the-windows notice | windows open past their delay while the guard blocks: one push (`door_window_pause` preference, no email) and one `humid_windows_close_notice` Activity row per episode. A new episode waits 60 min (`HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES`) after the last notice; one held back by that interval is sent when it runs out if the window is still open (one reminder an hour later). The spacing is in memory: a restart can send one more. Wording: "... close the windows and the AC will take over." only when the thermostat can cool and the mode it returns to (live, else the one the pause or the fan session interrupted, else the active edge of the comfort band the engine arms once the windows close: a blower session holds the thermostat Off with no recorded mode, and on a cooling day that band's ceiling is active) is cool / heat_cool (`ac_takes_over` in the row); otherwise "... close the windows to keep the moisture out." Not while away / vacation (`automation.close_windows_advice_deferred`, shared with the blower close-windows advice). Sent also while Climate Advisor's own fan / nat-vent session is still running (a running session is kept, #1691 D4): humid air is the reason to close, and closing stops the fan (sealed-house stop) and lets the thermostat resume. One close-the-windows push per ventilation session: this notice and the blower advice share `natural_vent.close_windows_advised`, whichever goes first stands for both | `WindowAdviceLive._tick_humid_notice` (5-minute tick, after the dew-point sample) |

Dew points are shown in the user's unit (`i18n.Temp`); the notice's payload uses #1691's field names (`outdoor_dew_point`, `indoor_dew_point`, `ceiling`, internal °F). Log lines format dew points with `humidity_facts.fmt_dp_log`.

Tests: `tests/test_humid_window_advice_1692.py` (coordinator-mode sessions: the planned period ends and resumes, the
card, the notice with its dedup and Celsius twin; the gate on both clauses and every missing-input row; the plan step,
the night strategy, the Status line in both units).

### Outdoor air not suitable (Issue #1867)

**Occupant view:** the household picks an on/off entity (a template binary sensor on an AQI or pollen sensor, or a
helper they flip on a smoky day) in the zone's Sensors settings. While it is on Climate Advisor does not tell them to
open the windows, does not start window cooling, the whole-house fan or the blower for outdoor air, and stops a fan or
window-cooling session it started. A fan they turned on themselves is left alone. Without the setting nothing changes.

| Rule | Where |
|---|---|
| The one read: only `on` blocks; unset, `off`, `unavailable`, `unknown` or a missing entity never block (entity health reports an unreadable one: optional, "treats the outdoor air as suitable") | `fan_limits.outdoor_air_blocked()`, `coordinator.outdoor_air.blocked()` |
| Fan starts: guard 0 of the start veto (before the humid-air guard; every nat-vent start profile incl. soft start), the economizer (with or without a fan: a running session is ended on the next check), the cycling-on and the whole-house-fan min-runtime cycle (deferred 5 min). A blower min-runtime cycle recirculates indoor air with the windows shut and is not affected (the humid-air guard's scope). The Next Automation scan promises no fan start while on. INFO `Fan start skipped: outdoor air not suitable starter=...` once per spell | `nat_vent_gate.decide_nat_vent_start_veto`, `fan_limits.outdoor_air_blocks_fan_start`, `window_cooling._check` |
| Running sessions: on the entity's state change (and the 5-minute tick as the backstop) Climate Advisor ends its own nat-vent session (`natural_vent.exit_nat_vent`: an open window then pauses HVAC), its economizer session, or its whole-house-fan min-runtime cycle; Activity reason "outdoor air not suitable: ventilation stopped". A fan the occupant started (override active) is never touched, and the fan reconcile neither adopts nor turns off a fan Climate Advisor did not start while the entity is on. The stop obeys the fan's 5-minute minimum between switching, so a fan started moments earlier stops when that ends. Not during the start-up window (the next tick does it) | `fan_limits.stop_fan_for_outdoor_air`, `coordinator.outdoor_air.async_update`, `fan_owner._reconcile_locked` |
| Window advice: the windows gate clears `windows_recommended` (the planned window period ends); the next classification after the entity turns off restores it. Next Action: an inviting card (or "isn't cooler yet") becomes "Keep windows closed for now — the outdoor air isn't suitable right now"; open windows get "Close the windows — ...". The plan's open step is held (`held.direction_veto.outdoor_air`), `windows_recommended` reason `outdoor_air`, the night strategy withholds its window options, the briefing Windows row says why (regenerated on a flip) | `window_advice.apply_outdoor_gate`, `status.next_action`, `timeline_surfaces`, `night_strategy.withhold_outdoor_air`, `briefing` |
| Status line `outdoor_air_block` (`api.outdoor_air_view`, `#status-outdoor-air`): "Fan not started, no open-window advice: outdoor air not suitable right now", fan-less "No open-window advice: ..." | `api.outdoor_air_view` |

Tests: `tests/test_outdoor_air_block_1867.py`, `tests_ha/test_outdoor_air_block_1867.py`.

### Moisture in the briefing and the AI context (Issue #1696)

**Occupant view:** the morning briefing says how moist the house and the outside air are, and names what the
humid-air guard changed today, so a closed-up muggy day is explained rather than silent.

- `coordinator.outdoor_air.humidity_display()` (display only, the 1414 pin lists it): per signal the decision dew point
  (`readings.dew_point_fact`, the smoothed fact `engine_facts` carries) with the relative humidity of the same reading, and the
  verdict. `humid_decisions_today()` counts today's `nat_vent_humid_skip` (fan / nat-vent starts held; emitted by the
  #1691 fan-start guard, so the briefing line appears once that lane ships) and `humid_windows_close_notice` events since local midnight (#1691 emits one `nat_vent_humid_skip` per humid spell, so
  the briefing says "humid spells"). The guard view also says whether the day's planned window period was withdrawn
  (`window_plan_withdrawn`: the classifier planned windows and the gate cleared them), and the AI line names the ended
  period only then.
- Briefing (`BriefingHumidity`, section `briefing.humidity` after the fresh-air section): "Indoors / Outdoors: dew
  point X (Y% relative humidity)", "The outdoor air is too humid to bring in right now (...), so I'm not suggesting
  open windows", "Since midnight the fan stayed off during N humid spells ...", "Since midnight I asked you to close the windows N
  times ...". No dew
  point known and nothing changed: no section.
- AI context (`CURRENT STATE`): `indoor_dew_point`, `outdoor_dew_point` (with RH), `humid_air_guard` (off / clear /
  blocking with what it withdrew) and `humid_decisions_today` (close-window notices, fan starts held), in the user's
  unit. The Activity row for the notice is `_render_humid_windows_close_notice`; the `nat_vent_humid_skip` renderer
  ships with #1691 (the dead-renderer guard refuses a renderer for a type nothing emits).

Tests: `tests/test_humid_window_advice_1692.py::TestBriefing`, `::TestAIContext`.

### Humid overcool (Issue #1694)

**Occupant view:** on a muggy day the AC's short runs cool the room but barely dry it (median run 5.5 min; later run
minutes dry 1.35-2.5x more than the first 10), so the house stays sticky. With the option on, a humid cooling run gets
the thermostat set a little below the comfort target so the AC runs about 25 minutes longer: the room ends about 1 °F
cooler and about 1 °F dew point drier, still inside the comfort band. A dry day is unchanged. On this house (May-Oct)
it would have acted on 12 of 677 runs on 8 days, about +6 h of AC (+6 %). Option `humid_overcool_enabled`, **Off by
default** (owner decision D3); never in the sleep window (D5).

**The rule** (pure: `humid_overcool.decide_overcool`; engine: `SetpointSteering.overcool_check`):

| Phase | Condition | Action | Thermostat told | Activity |
|---|---|---|---|---|
| idle | a cooling run is REPORTED (`hvac_action` cooling only, owner rule), the overcool latch is on, the gate is open, the gap rule leaves room | engage | target - 1 °F | `overcool_started` |
| idle | the same, but this humid spell's 60 lowered minutes are used | nothing until the latch releases and re-arms | target | none |
| idle, observe-only (automation off) | the same | once per run, the write path's own `[DRY RUN] Would set temperature to <target - 1> ... overcool=-1` line (nothing sent) | nothing | none |
| active | 30 min after engaging, still cooling, the decision dew point still >= 60 °F, room under the gap rule | step | target - 2 °F (max) | none (the write's own row) |
| active | the latch let go (dew point <= 58 °F, or unknown) | release now; the spell's budget is renewed only for a KNOWN dew point <= 58 °F (`OvercoolInputs.dew_point_f`; an unknown one, or one back at 58-60 °F after a dropout while the latch stays off, keeps the minutes used, reviews FINAL-A A-4 / FINAL-C N1) | target | `overcool_ended` `dried` |
| active | the humid spell's budget is used: 60 lowered minutes (active and coasting, `OVERCOOL_RUN_CAP_S`) since the latch last re-armed, across back-to-back runs | release now; no re-engage until the latch releases (dew point <= 58 °F) and re-arms | target | `overcool_ended` `cap` |
| active | not cooling for 5 min (`OVERCOOL_RUN_END_GRACE_S`; a shorter cooling -> fan / idle -> cooling blip is the same run) | run ended: HOLD the lowered value | unchanged | `overcool_ended` `run_ended` |
| coasting | the 45-min post-run coast (`CYCLE_POST_OFF_WINDOW_S`, the #1512 coast window) closed | restore | target | none |
| coasting | the next cooling run starts first | re-engage on the same lowered stretch while the spell has budget, else restore | target - 1 °F, or target | `overcool_started` when it engages |
| coasting | the spell's budget ran out during the coast | nothing early: the coast restores as usual (at its end or the next run) | unchanged | none |
| any lowering | the gate closed (an owner took the thermostat) | zero the term, no write of its own (the owner writes; the occupant's value is never restored over); no re-engage this run | the owner's | `overcool_ended` `gate:<why>` |
| any lowering | the gate closed for a window open past its debounce with no pause (no owner writes) | one plain-target write | target | `overcool_ended` `gate:window_open` |
| any | `FREEZE` (a door/window open inside its debounce) | hold everything (no step, cap, release) | unchanged | none |
| any lowering | automation is switched off (switch entity or dashboard: `coordinator.async_set_automation_enabled(False)`), or the zone is unloaded (removal, disable, reload: `async_shutdown` before its latch; not a Home Assistant stop, which refuses commands, the start-up plan then writes the plain target) | one plain-target write while automation is still on, then observe-only (review W3A-A A1, FINAL-B F1); during a TOU bank it takes the bank write's sanity-check skip (FINAL-B F3). The bedroom loop's offset is released the same way (the mirror had the same strand). The spell's budget starts afresh after an off/on toggle, as after a restart | target | `overcool_ended` `gate:automation_off` ("released when automation was turned off") |

- **Latch:** `humidity_facts.OVERCOOL_HUMID_LATCH` on the indoor dew point (60 °F on, 58 °F off), in `LATCH_SPECS`,
  stepped on the coordinator's 5-minute dew-point tick and re-stepped by each decision from `EngineFacts.humid_latches`
  (like H1). Unknown humidity = no overcool (today's behaviour); a lowering in force is released.
- **Constants** (`const.py`, the D3 defaults; not options): `OVERCOOL_TRIGGER_DP_F` 60, `OVERCOOL_RELEASE_DP_F` 58,
  `OVERCOOL_STEP_F` 1, `OVERCOOL_MAX_F` 2, `OVERCOOL_STEP_AFTER_S` 30 min, `OVERCOOL_RUN_CAP_S` 60 min,
  `OVERCOOL_RUN_END_GRACE_S` 5 min. The Ecobee goes cooling -> fan at 91 % of run ends and restarts within 5 min at 8 %;
  both endings (cooling -> fan, cooling -> idle) are covered.
- **One setpoint path, one clamp.** The lowering is a second signed command adjustment applied ONLY inside
  `_set_temperature_impl` (`command_adjustments`: `("remote", offset)` then `("overcool", -lowering)`), summed through
  ONE clamp, `remote_offset.combine_adjustments`: the remote-sensor offset keeps its own cap and band-edge rule
  unchanged, and overcool may only lower the commanded cool setpoint to `MIN_HEAT_COOL_GAP_F` (4 °F) above the floor of
  the comfort band in force, after the remote offset (a band of 4 °F or less never overcools; at this house's 74/68 band
  that caps it at 2 °F). Every writer (the 30-minute cycle, the reactive tick, the fan-off and WHF-release re-asserts,
  retries and nudges, the remote loop) keeps passing the comfort target, so none can undo or double it; a TOU bank write
  (`skip_setpoint_sanity_check`) and any heat write never carry it. `temperature` / `_pending_setpoint_target` stay the
  comfort target; `_pending_setpoint_single` is the commanded value, so the read-back verify, the echo memory and
  override detection see CA's own write (never an occupant change). With no overcool in force `command_adjustments`
  returns the remote offset alone, so bedroom-offset installs are byte-identical.
- **Gate** (`_overcool_gate_and_reason`): the remote offset's ONE gate, `_remote_offset_gate_and_reason` (occupant
  change pending or confirmed, away/vacation, override, door/window pause, nat-vent/WHF ownership, a window open past
  its debounce; FREEZE inside the debounce), plus the overcool vetoes: a manual override or ANY grace (so an overcool
  write can never reverse an occupant change: the household promise P4 has nothing to judge), CA's last write and the
  thermostat both in `cool` (CA writes a single cool setpoint, so a heat_cool thermostat only occurs under an
  occupant override), no TOU bank (`_tou_precondition_active`), no held pre-cool (`_pre_cool_band_in_force_now`), not
  the sleep window (D5). The write path asks the same gate, so a gate that closed since the last check zeroes the term
  before that write.
- **Checks:** `overcool_check` runs on the coordinator's 5-minute dew-point tick, after every thermostat event whose
  `hvac_action` changed (after the listener, so an occupant change in the same event closes the gate first;
  `_overcool_after_thermostat_event`), and on one deadline timer (`humid_overcool.next_deadline_s`: step, cap, run end,
  coast end). Option Off: no tick, no timer, no extra await. Silent during startup coalescing.
- **Not persisted:** `restore_state` resets it; the startup plan writes the plain target.
- **Occupant change:** the gate closes and zeroes the term; nothing is restored over the occupant's value. An
  Off -> Cool toggle brings the thermostat back at CA's lowered value: override adoption reads that value as the target
  (`overcool_adopt_setpoint`, both in `_override_matches_current_decision` and the override/grace FSM inputs), and if
  the change self-resolves with the thermostat still at the lowered value, the next check writes the target once (it
  is never held there by a grace, and not left for the next 30-minute cycle).
- **Cycle learning (#1512):** a setpoint change that is CA's own write changing ONLY the overcool term (same comfort
  target, same remote offset; `SetpointSteering.overcool_adjustment_echo`, within 15 min and 0.3 °F) does not close or
  split the cycle (`CycleRecordingLive.overcool_echo` in `CycleRecordingLive.thermostat_event`), so engaging, stepping and
  restoring never cut a run or its coast. Swing on-samples stay valid; the off-point of an overcooled run is dropped
  (setpoint moved mid-run, `swing.py`).
- **Chart (Chart Coverage rule):** `chart.comfort_target` returns the comfort target while overcool lowers the
  setpoint, exactly like the remote offset (chart_log `comfort_target`), so the Target line stays at the room's target and
  the commanded value is the `Thermostat set` series (`commanded_setpoint_history`); the Target Band
  (`compute_target_band_schedule`) is the band. The ODE prediction (`_build_predicted_indoor_future`) gets the commanded
  cool setpoint for the hours the overcool can still be in force (`overcool_commanded_window`, until the 60-min cap plus
  the coast; `chart_data.band_with_commanded_window`, a copy of the band for the ODE and its fallback only). A thermostat echo of a CA write that changed ONLY the
  humid-overcool term (same comfort target, mode and remote offset: engage, step, restore; `overcool_adjustment_echo`,
  the shared own-write rule and window) writes a chart_log row `event="setpoint_change"` (see the chart-log spec), so
  v4 learns each step against the setpoint the thermostat really held, read after the echo. Never with the option off:
  a bedroom-loop step or a band change writes no such row, so every other install's chart log is unchanged (review
  W3A-B B1; pinned by `test_option_off_bedroom_loop_chart_rows_and_logs_are_unchanged`). The echo memory is set
  BEFORE the service call, next to `_pending_setpoint_single`, so a thermostat that reports while the call is awaited
  is already recognised.
- **Accepted edge (review W3A-B B10):** after an occupant change closed an overcool, a live setpoint equal to CA's own
  lowered value (by the shared own-write rule) is read as CA's, also when the occupant chose exactly that value; once
  their change has ended, CA may write the target back. Same rule as every own-write echo ("same value = echo").
- **Judging:** comfort incidents, P7 (`remote_comfort_target_f`, now also the target while overcool holds a lowering),
  the Comfort Score and the ODE ceiling guard judge the normal band; the room stays inside it. P1 already skips a lowered
  cool setpoint (`invariant_watchdog`: `defending = setpoint >= edge - slack`).
- **Visibility:** INFO `Humid overcool <engage|step|release|run_ended|restore|zero>: reason=... lowering=... target=...
  indoor_dew_point_f=... gate=...`; the `Set temperature` line carries ` overcool=-X` while a lowering is sent. Status
  (both dashboards, through `remote_offset_view_for`, key `remote_offset.overcool`): "Humid overcool: thermostat set 74°F
  (2°F below 76°F) to dry the air, dew point 63.9°F", "... stays at 74°F ... until the AC run's coast ends", and, with
  the option on and the thermostat's "never reports heating/cooling" notice up, "Humid overcool is on but cannot act: the
  thermostat does not report when it is cooling" (the option is inert: no run is ever seen). The thermostat is expected
  at the commanded value, so the Status card never shows the overcool as a disagreement.
- **Briefing and AI context:** the briefing's Humidity section adds "Since midnight I let the AC run longer N times to
  dry the air (humid overcool)" (`briefing.humidity.overcooled`, from `humid_decisions_today()["overcool_runs"]`,
  counted from today's `overcool_started` rows), and the AI CURRENT STATE `humid_decisions_today` line adds
  `overcooled runs=N`.
- **Suggestion while the option is off (Issue #1695):** the learning card "Turn on Humid Overcool" (advice only, #1652)
  appears when the last 14 daily records (vacation days excluded) hold at least 240 minutes of REPORTED cooling with this latch on
  (`DailyRecord.hvac_cool_humid_runtime_minutes`, credited by `day_record.flush_runtime("cool")` through
  `overcool_humid_from_facts`, the reader this decision uses; the 5-minute tick flushes a running cool session before
  taking its sample). Never while the option is on. Detection, the counter and
  the what-if behind 240: [Learning engine](05-LEARNING-ENGINE-DESIGN.md#pattern-humid-cooling-with-humid-overcool-off-issue-1695).
- **Sim harness:** `overcool_started` / `overcool_ended` are registered unmapped in `tools/sim_harness/outcomes.py`
  (rule-8 note: a mapped row would shadow the run's real decision); scenarios assert the effect through
  `setpoint_writes` / `commanded_setpoint_at` and `event_emitted`.

Tests: `tests/test_humid_overcool_1694.py`; Tier-A scenarios `tools/simulations/golden/humid_overcool_1694_*.json`
(coordinator mode; promoted after owner review, #1507). The house reads 77.6 °F while a scenario's AC cools and 73.0 °F
once a run ends, so the real-HA tier's simulated thermostat (cool start at setpoint + 1.5 °F, stop at setpoint - 1.5 °F)
really runs and stops; the dew points are as written.

### Indoor sensor failure reasons and announcements (Issue #1033)

Mirror of the outdoor-sensor fallback (Issue #1032) for the indoor side. There is no
weather-style fallback for indoor: a failed primary reading is `None` and indoor-
dependent decisions (nat-vent start, heat/cool family switching, ODE ceiling
guards, TOU pre-conditioning, thermal sampling) pause. #1033 changes visibility, and
for a frozen sensor also the value (now `None`).

**Reason set** (`IndoorTempReading.reason` / `.sleep_reason`):
`not_configured` (source needs an entity, none set), `entity_missing` (not in the state
machine), `unavailable` (`unavailable`/`unknown`, including a climate entity in that
state), `no_reading` (climate entity has no `current_temperature`), `non_numeric`,
`non_finite` (`nan`/`inf`), `implausible` (outside 40–110°F after conversion), `stale`.
Parsing is done only by `temperature.read_sensor_state_f` (sensor / input_number / sleep
sensor states) and `temperature.read_attribute_temp_f` (climate attribute); the three
hand-rolled parses in `indoor_temp.py` are gone.

**Stale rule.** A `sensor`-source primary reading, and the sleep sensor (unless it is an
`input_number.*`), is treated as failed when `temperature.is_sensor_stale()` says no
report for more than `INDOOR_SENSOR_STALE_HOURS` = 12 h (age from `last_reported`, falling
back to `last_updated`; fails open to "fresh" if neither is a real `datetime`).
`input_number` primary sources are exempt (a helper legitimately stays unchanged for days).
The 12 h figure is an **uncalibrated assumption** (longer than outdoor's 6 h because a
false trigger pauses control rather than switching weather source); the only dedicated
indoor-type sensor on the reference install showed a max 2 h gap between value-change
records, which does not contradict it. Behavior change: a frozen sensor that HA never marks
unavailable used to be trusted forever; it is now treated as unavailable (user decision).

**Single announcement funnel.** The resolver is stateless and read-only. It never logs
above DEBUG and never emits. Exactly one event-loop method,
`SensorHealthLive.refresh()`, announces, because:
(a) `get_chart_data` reaches `readings.indoor_temp()` from an **executor thread**
(`api.py` → `coordinator.py`), where emitting an event would be thread-unsafe; and
(b) `_emit_event()` itself calls `readings.indoor_temp()` to enrich the payload with
`indoor_f`, so emitting from inside the read path would recurse. The funnel is fed from
the 30-min update, the 5-min thermal tick, the indoor-entity listener, the sleep-entity
listener (after its sleep-window check) and `_async_thermostat_changed` (so
`climate_fallback` zones, which have no indoor listener, see recovery within seconds).
Never call it from the resolver, `readings.indoor_temp()`, the engine or `get_chart_data`.

The funnel feeds `reason` (role `primary`) and, only while `_in_sleep_window`,
`sleep_reason` (role `sleep`) to the pure `temperature.next_fallback_episode(reason,
announced, since, now)` (shared with the outdoor tracker), which returns
`none | fallback | changed | recovered` plus `minutes_down`. Episode state is three plain
fields per role on the zone's **`sensor_health` part** (`_primary`,
`_sleep`), so each zone announces independently. Announcements are
suppressed while `_startup_coalesce_active` (tracked, announced afterwards if still
failing; a restart during an outage re-announces once). Leaving the sleep window clears
the sleep episode silently. Log format: outcome phrase then `key=value`:
`Indoor sensor unavailable: role=… reason=… entity=… using=…` (WARNING for `primary`,
INFO for `sleep`) and `Indoor sensor recovered: role=… entity=… previous_reason=…
minutes_down=…` (INFO). Activity Log events: `indoor_sensor_unavailable`
`{role, reason, entity, using, value_f}` and `indoor_sensor_recovered`
`{role, entity, value_f, previous_reason, minutes_down}`. A switch between healthy sensors
(not a failure) is a separate event, `indoor_source_changed`, from `_note_indoor_source()` in the same funnel (see
"Indoor source changes" under Bug C).

| Condition (`reason`) | Value used | Log | Activity Log | Settings → Indoor Temperature Source |
|---|---|---|---|---|
| Source needs an entity, none set (`not_configured`) | None (decisions pause) | WARNING once | `indoor_sensor_unavailable` | `Dedicated sensor — none selected (indoor decisions paused)` |
| Entity not in state machine (`entity_missing`) | None | WARNING once | unavailable event | `Dedicated sensor — sensor.x (sensor entity not found — indoor decisions paused)` |
| `unavailable` / `unknown` | None | WARNING once | unavailable event | `(sensor unavailable — indoor decisions paused)` |
| Other text (`non_numeric`) / `nan`, `inf` (`non_finite`) / out of 40–110°F (`implausible`) | None | WARNING once | unavailable event | `(<reason label> — indoor decisions paused)` |
| `sensor` source, no report for > 12 h (`stale`) | None (was: last value forever) | WARNING once | unavailable event, reason `stale` | `(sensor stopped updating — indoor decisions paused)` |
| `input_number` source unchanged for hours | value used (exempt) | none | none | unchanged |
| `climate_fallback`: thermostat missing / `unavailable` (state unavailable or unknown AND no temperature attribute — a state of `unknown` that still publishes `current_temperature` keeps working) / `no_reading` / non-numeric / implausible | None | WARNING once | unavailable event | `Thermostat's built-in sensor (<reason label> — indoor decisions paused)` |
| Primary recovers | sensor value | INFO once (minutes down) | `indoor_sensor_recovered` | suffix removed |
| Sleep sensor fails inside sleep window | primary value | INFO once | unavailable event, `role=sleep` | n/a |
| Sleep sensor recovers | sleep value | INFO once | recovered event, `role=sleep` | n/a |
| Sleep window ends while sleep sensor failed | primary value | none (DEBUG) | none (episode cleared silently) | n/a |
| Failure inside startup-coalesce window | None | gated; announced after the window if still failing | gated | live suffix still shown |
| Wrong-unit but plausible reading | used | unchanged (one-time unit warning) | none | unchanged |
| Two zones share one sensor | per zone | per zone | per zone | per zone |

The per-read non-numeric / unavailable / out-of-range diagnostics are now `DEBUG`
(`Indoor temp entity ... unusable: reason=...`, `Indoor temp from climate entity ... unusable: reason=...`,
`Sleep indoor sensor ... unusable: reason=...`, `Indoor temp ... outside plausible range`), and the
sleep-sensor streak lines (`Sleep sensor unavailable (n/2)`, `... available again after N misses`) were removed. `entity_health` is unchanged and still
owns the push notification for a missing/unavailable primary sensor; the Activity Log owns
the timeline, reason and recovery (see `docs/entity-health-brief.md`).

### Remote-sensor outer loop on the thermostat setpoint (Issue #1194, increment a)

**Occupant outcome.** The hallway thermostat only sees its own sensor. On a sleep-sensor night the bedroom can sit
below the sleep floor (measured: 64.0 F against a 66 F floor, 624 of 640 minutes below it) while the hallway reads at
its setpoint and the furnace never starts. While CA is using a REMOTE sensor reading for a context, it therefore acts
as an outer loop on that sensor: it nudges the setpoint it writes in small steps so the thermostat, on its own sensor
and its own hysteresis, produces the target at the remote sensor, and steps the nudge back down as soon as the
remote room is warm enough. The thermostat is never asked to do anything it does not already do (no on/off cycling
by CA), and the occupant gets the sleep temperature in the bedroom.

**Scope and keying (generic).** Keyed on `indoor_temp` provenance, not on "sleep": `IndoorTempReading.remote_context`
is set (today `"sleep"`, `REMOTE_CONTEXT_SLEEP`) exactly when the comfort-facing `value` came from a remote sensor
instead of `primary_value`. A future remote-sensor context sets it in `indoor_temp.py` and adds its configured-entity
test to `SetpointSteering._remote_sensor_configured()`; nothing else changes. No separate toggle: on whenever the
sleep sensor is configured, for that sensor's context. Installs without one run none of this.

**A remote main sensor: the loop all day (Issue #1838, #1353 step 1).** Climate Advisor used to assume the zone's main
indoor sensor is the thermostat's own, so the thermostat holding the comfort target brings the room there. A thermostat
by the kitchen with the main sensor (an averaging helper) at the cold end of the room stops heating at its own 68 F while
the main sensor stays below 68. The per-thermostat setting `main_sensor_location` (`thermostat`, the default and the
reading of every entry saved before it existed, or `remote`; one stored key per heat/cool source,
`const.MAIN_SENSOR_LOCATION_KEYS`, so a second source (#1546) adds its own) says which. It takes effect only when the
indoor source is a dedicated sensor or helper with an entity picked (`indoor_temp.main_sensor_remote`); with the
thermostat's built-in source the main sensor IS the thermostat.

* **The sensor that steers vs the reading comfort is judged by.** `indoor_temp.steering_sensor(reading, main_remote=)`
  names the steering sensor; `IndoorTempReading.value` stays the comfort reading for every comfort decision (unchanged:
  with a remote main sensor it already was the main sensor). Order: a remote context the resolver names (the sleep-window
  bedroom sensor, `sleep`) steers; otherwise, with `main_sensor_location: remote`, the main sensor steers
  (`REMOTE_CONTEXT_MAIN` = `main`, context key `main:<entity>`), for heating and cooling, all day. Nothing else is new:
  the same step, caps, swing, startup wait, freshness, gates (manual change / override, away / vacation, door / window,
  natural ventilation, whole-house fan, observe-only silent), Status line ("Room 68°F target - thermostat set 72°F ..."),
  chart series, AI and diagnostic fields. `SetpointSteering._remote_context()` reads only the steering sensor.
* **One steering thermostat.** `SetpointSteering.steering_thermostat()` names the thermostat the loop steers (the
  zone's one thermostat; with a second thermostat, #1546, the source in use for the job: the selected one or the capable
  fallback, see "Steering with two thermostats" below). What is guaranteed:
  * every write the loop itself makes (a step, the exit's plain target, the window-open re-sync) and the release write
    when automation is switched off go through `_send_steering_setpoint(target, thermostat=, mode=, reason=)`, which
    names that thermostat and then uses the single setpoint path; a thermostat the zone does not command is refused and
    nothing is sent;
  * band writers (wake, bedtime, time-of-use banks, restores, retries) do NOT go through it: they use the single setpoint
    path directly, and the remote offset is added there only to a write that targets `steering_thermostat()`
    (`command_adjustments(thermostat=)`); a write to any other device carries none;
  * the loop reads the thermostat's live mode (the "never switch the mode" guard), setpoint (`_remote_live_matches`) and
    `hvac_action` (the hold while running, `_live_hvac_action(entity)`) from `steering_thermostat()`, and so does the
    release write. Humid overcool and the other readers still read the zone's thermostat.
* **Steering with two thermostats (Issue #1546).** `steering_thermostats(mode)` are the sources in use for the job,
  lead first (`_planned_sources`); one thermostat: itself. Each source reads its own setting
  (`MAIN_SENSOR_LOCATION_KEYS`: `main_sensor_location`, `second_main_sensor_location`; `_steering_source_key`; the
  second's counts only while a second thermostat is saved), and the coordinator runs the loop on main-sensor reports
  when either is remote. The loop state that belongs to one thermostat (`_REMOTE_SLOT_FIELDS`: offset, applied value,
  context, step and exit clocks, startup latency, back-off) is kept per source: the plain attributes hold the lead's,
  and `steering_slot(entity)` swaps another source's in for a block (the comfort target and the sensor's learnt
  reading step stay shared). A handover (`sync_steering_handover`, run by every heat/cool write, the 1-minute check and
  the release) starts the new lead from its own state in Both or from nothing (offset 0, held value unknown) and logs
  the offset dropped; a source no longer in use keeps no state; a heat/cool change clears every source's. With Both,
  `remote_offset_check` checks each running source on its own state (skipping one in a manual-change grace); a lead step
  goes to the lead alone (`_STEER_LEAD_ONLY`, a context variable, so a concurrent write never sees it), another
  source's step is a routed write of the target plus that source's adjustments (`_send_source_steering_setpoint`); a
  band write's copy to another source carries that source's own adjustments (`_fanout_setpoint`, for the write
  `_set_temperature_impl` is sending); the release on automation-off plains every source that holds an offset. A rejoin
  or re-route during a time-of-use bank is a bank write (no sanity check, no humid overcool). Status and the v4
  forecast describe the lead (main node) only.
* **A fireplace with two thermostats (Issue #1545 x #1546, owner rulings 2026-11-13).** The fire hold caps heating at
  the Away floor on every source in use: `_set_temperature_impl` holds any heating target above
  `_fireplace_heat_cap_f()` (so a Both copy, a rejoin and a failover carry-over follow it), a steering write to another
  source and the rejoin's copy of the lead's setpoint are held too, and the `fireplace` gate reason closes the offset
  loop on every source. Cooling stays locked (a rejoin in a mode the zone may not use is refused, as on the lead) and
  Climate Advisor's fans stay refused. The blower circulation always commands the forced-air thermostat
  (`fireplace_forced_air_thermostat`: the main one when `heating_system` is forced air, else the second when
  `second_heating_system` is), sent to it alone whichever source is selected; the blower read, the pending blower-off
  and the coordinator's "circulation possible" use the same thermostat. The whole-house-fan `STOP_FIREPLACE` rule is
  zone-wide and unchanged.
* **A mode change starts from the plain target.** An offset belongs to the mode it was earned in: a heat offset is a
  raise, a cool offset a lowering. When a write's mode differs from the previous write's (`_set_temperature_impl`
  captures the previous mode before it stamps the new one), the offset and its step clocks are reset first, so the write
  is the plain band and the loop steps again from there. Without this a +4 F morning heat offset became a 71 F cool
  setpoint on a 75 F ceiling (shoulder season), and the reverse in the evening.
* **Time-of-use banks are not rewritten for a held offset.** The 5-minute bank check (`tou._holds_bank`,
  #1395) asks whether the thermostat holds the bank; with an offset riding the bank it holds bank + offset (heat) or
  bank - offset (cool), so it compares the live setpoint with both the bank target and
  `SetpointSteering.commanded_setpoint_for(target, mode)` (the bank target plus the offset actually applied, minus a humid
  overcool lowering). A bank written while the day band is still armed but aimed at the sleep edge (inside that band)
  carries an offset; before, it was rewritten every five minutes.
* **Off -> Heat/Cool adoption.** An occupant's Off -> Heat (or Cool) toggle brings the thermostat back at CA's last
  command, target + offset, more than the adoption tolerance from the band edge. `remote_adopt_setpoint` (the twin of
  `overcool_adopt_setpoint`) reads that value as the target when it matches CA's last executed write that carried an
  offset in that mode (`_remote_offset_commanded`), so the toggle is adopted rather than held as an override. Any other
  value, and a setpoint-only change, is the occupant's.
* **Forecast and plan.** The plan simulates the main sensor's room (it is seeded from `IndoorTempReading.primary_value`,
  which is the main sensor) and holds it at the band edges, which is what all-day steering does, so it needs no change.
  The v4 display forecast emulates the loop (`RemoteLoopEmulator`) on the main sensor's node all day when the main sensor
  is remote and is a node of the model other than its primary (`coordinator.v4._main_node`, `predictor_v4.predict(
  ca_main_node=, ca_main_rest_window=)`); the rest window is the sleep window when a sleep sensor is configured (that
  sensor steers there), and a handover step starts the emulated loop from 0. A primary node is the room the emulated
  thermostat already holds, and the stitched `_ca` and emitter models have no room node, so those forecasts stay plain.
  The bedroom night strategy is unchanged (it plans the sleep sensor's night).
* **Checks.** The main sensor's own state listener runs a check on every report (as the bedroom sensor's does), and the
  1-minute floor is registered when either a sleep sensor or a remote main sensor is configured.
* **Handover at bedtime and wake-up.** With a sleep sensor: at bedtime the context hands over `main:` -> `sleep:`; at
  wake-up `sleep:` -> `main:`. A handover is an exit
  plus an entry (`_sync_remote_context`, #1194 c): the main offset is cleared before the bedtime band is composed, the
  bedtime band is written plain (offset 0, stamped in the new context), and the bedroom sensor's first decision follows
  it, at most one step per check; at wake-up the same in reverse (the morning band plain, then the main sensor steps).
  So no offset is ever stacked on the next band (never doubled) and every step after the handover is decided on the
  steering sensor of the new context (none carried over from a sensor that no longer steers). Without a sleep sensor the
  context stays `main:` through the night: the held offset carries over to the bedtime and morning bands (it reflects
  where the thermostat sits, not the band), is re-clamped for each new target (cap and opposite band edge), and the main
  sensor keeps stepping it; a band change is never a step of its own.
* **A silent sensor.** The loop needs a FRESH reading: reported within `REMOTE_OFFSET_FRESHNESS_MINUTES` (120 min) for a
  `sensor` entity; an `input_number` helper only changes when it is set, so it is always fresh. A stale steering
  sensor suspends its context: the offset is cleared and the plain target written, and nothing steers until it reports
  again. The resolver is a separate, slower rule: it stops using a sensor only when it is unavailable, non-numeric,
  implausible or silent for `INDOOR_SENSOR_STALE_HOURS` (12 h). So in the sleep window, a bedroom sensor silent for
  between 120 minutes and 12 hours still supplies the room reading, the `sleep:` context is suspended, and the main
  sensor does NOT steer (the thermostat holds the plain sleep band); past 12 hours, or when the bedroom sensor is
  unavailable or implausible, the resolver falls back to the main sensor and `main:` steers. A main sensor silent for
  120 minutes to 12 hours likewise leaves the plain target; past 12 hours it gives no reading at all.
* **Restart mid-offset.** As for the bedroom sensor (edge-case table below): the thermostat may hold target + up to
  4 F for the 300 s startup-coalescing window, the startup classification writes the plain target, and the loop climbs
  again one step at a time after the startup wait. Nothing is persisted, so stored data is unchanged.
* **Off = exactly before.** With `main_sensor_location` absent or `thermostat` the steering sensor is the bedroom sensor
  in the sleep window or nothing, as before (the 181 golden scenarios are unchanged).

**The single setpoint path.** `AutomationEngine._set_temperature_impl()` is the ONE place the offset is applied (since
Issue #1694 as the first of the signed command adjustments, `command_adjustments`, with humid overcool the second, all
through one clamp, `remote_offset.combine_adjustments`; the offset's own caps are unchanged).
Every CA setpoint writer reaches it (`_apply_comfort_band`, `_set_temperature_for_mode`, wake-up, bedtime, pre-cool,
TOU pre-conditioning, restores, the post-fan verify repair, the setpoint retry, and the outer loop itself), so no
caller carries a copy. `temperature` stays the comfort TARGET for everything that judges comfort (sanity check,
retry, re-asserts); the thermostat is told `target + offset` (heat) / `target - offset` (cool).
`_pending_setpoint_single` is the COMMANDED value (what the read-back verify compares and diagnostics quote; the verify
waits out the #1232 echo window for a write a slow cloud thermostat has not answered yet, so a late echo of a loop step is
never a rejection, retry or nudge -- **Setpoint read-back and a late echo (Issue #1194 e F1)**, detailed in
`docs/grace-periods-spec.md` "Setpoint echo recognition by value");
`_pending_setpoint_target` is the target a re-asserting writer passes back in, so the offset is never applied twice.

**The rule (heat; cool mirrors).** `swing` = the MEASURED learned swing read from the engine's thermal model
(`swing.measured_swing_f`: `swing_heat_raw_f` / `swing_cool_raw_f`, the unrounded median, else `swing_*_f` when no
samples are retained, else `THERMAL_SWING_DEFAULT_F` = 1.5 F; owner decision on PR #1482 / Issue #1477: the loop acts
on comfort, so it is not given the half-degree-up value the comfort detectors use; read-only; learning of the swing is
#1234). `gap` = `target - remote` (heat) or `remote - target` (cool).

| Remote vs target | Equipment | Since last raise | Action | New offset |
|---|---|---|---|---|
| `gap > swing` | idle | never, or at least the startup wait | RAISE one step | `min(offset + step, cap)` |
| `gap > swing` | idle | less than the startup wait | hold (`awaiting_startup`) | unchanged |
| `gap > swing` | running (heating/cooling) | any | hold (`equipment_running`: the step worked) | unchanged |
| `gap > swing` | any | any, offset already at cap | hold (`at_cap`) | unchanged |
| `-swing <= gap <= swing` | any | any | hold (`in_band`) | unchanged |
| `gap < -swing`, offset > 0 | any | any (not delayed by the wait) | STEP DOWN one step | `max(offset - step, 0)` |
| `gap < -swing`, offset = 0 | any | any | hold (`nothing_to_lower`) | 0 |

At most one step per check; a write is made only when the commanded value changes. `step` = 2 F / 1 C (1.8 F
internal), applied as a delta (`remote_offset.step_f(unit)`); the cap below is likewise a delta.

**Caps (the tighter wins).** At most +4 F / +2 C (3.6 F internal) beyond the target in the gap direction, and never past
the OPPOSITE comfort-band edge: heating never above the resolved band's ceiling, cooling never below its floor
(`remote_offset.max_magnitude_f()`, band from `_resolved_comfort_band()`, flat `comfort_heat`/`comfort_cool` when there
is no classification yet). A target already past the opposite edge (TOU banking) gets no offset. The cap is evaluated
for the target of EACH write, so a writer with a different target is clamped on its own. Because CA writes a single
setpoint in heat or cool mode (Issue #301), a heat_cool/auto dead-band is never in play; there is no minimum-dead-band
constant in the integration to enforce.

**Startup wait and actuation feedback.** After a raise CA waits for the thermostat to start before raising again:
`startup_wait_s(latency)` = the thermostat's MEASURED raise-to-start latency plus 60 s, never below 120 s and never above
the 300 s default used where nothing has been measured. The coordinator's equipment-activity hook
(`day_record.note_equipment_activity` -> `SetpointSteering.note_remote_offset_actuation()`) records the first heating/cooling
`hvac_action` after a raise and feeds an EWMA of the latency (measured on the reference thermostat: 2-5 s); it only
refines the wait. The hold comes from the live `hvac_action`: no raise while the equipment is running. Owner decision
2026-11-02 ("fired -> hold", as built): once that cycle ends, a remote reading still below target - swing allows the next
raise after the startup wait; the offset is not frozen at the step that fired. Restart: in-memory only, clean slate.

**Comfort detectors (Issue #1678).** The loop's trigger reading is up to one sensor step past the measured swing and stays until the sensor's next report, so the comfort gate treats the loop's own band (measured swing + one learned sensor step) and its in-progress correction (offset raised below its cap, equipment starting inside the startup wait or running, at most 45 min) as tolerated: no incident, no violation minute, no stall clock. Read-only view: `SetpointSteering.remote_loop_comfort_view()` (fresh context, gate `PROCEED` only); rule `remote_offset.loop_tolerates_deviation`. See [Incident Classes](incident-classes.md#remote-loop-and-wake-step-tolerance-issue-1678).

**Freshness.** The remote reading is used only if `last_reported` (falling back to `last_updated`, via
`temperature.is_sensor_stale`) is within `REMOTE_OFFSET_FRESHNESS_MINUTES` = 120 min (`indoor_temp.remote_reading_fresh()`);
`input_number` helpers are exempt. Older -> the offset is dropped and the next check rewrites the plain setpoint
(today's behaviour). This is separate from, and much tighter than, the 12 h `INDOOR_SENSOR_STALE_HOURS` fallback above.
The measured sensor reports on change in ~0.18 F steps and idled up to 105 min, which is why `last_reported` is used.

**Checks.** `SetpointSteering.remote_offset_check()` runs on every remote-sensor update (the `#964`
`_on_sleep_indoor_temp_changed` listener, inside the sleep window, after the reactive checks) and from a 1-minute
`async_track_time_interval` floor (`REMOTE_OFFSET_CHECK_INTERVAL_S`, registered next to that listener). Re-entrancy
guarded; a no-op in dry-run, after shutdown, with no setpoint written yet, or when the thermostat is not in the
target's mode (the loop never changes the mode). **Automation switched off (Issue #1694, the mirror of the humid-overcool fix):** since observe-only sends
nothing, an offset on the thermostat used to stay there for as long as automation was off. Switching automation off now
first writes the plain target once (`SetpointSteering.release_command_adjustments`, called through
`coordinator._release_command_adjustments` from `async_set_automation_enabled(False)` while automation is still on, so P3
observe-only silence holds, and from `async_shutdown` when the zone is removed, disabled or reloaded), unless
the occupant's change is protected or the thermostat is not in the target's mode; the loop then starts from offset 0
when automation is switched back on.

**Gates (Issue #1194 b; both fan modes).** ONE predicate, `SetpointSteering._remote_offset_gate()`, asked by the write
path (`_remote_offset_for_write`) and by the check (`_remote_offset_check_locked`); neither carries a gate of its own.
It returns `PROCEED`, `FREEZE` or `CLOSED` from the pure rule `remote_offset.decide_remote_offset_gate` over existing
predicates: an owner -- `_manual_change_protected()` (confirmed override or a change still inside its confirmation window)
or the shared `desired_state.decide_scheduled_band_gate` (away/vacation, override, door/window pause, nat-vent or WHF
ownership) -- is `CLOSED`; otherwise `_any_monitored_sensor_holding_open()` is `FREEZE` while `_sensor_debounce_pending`
and `CLOSED` once the debounce is over (see the debounce rows).

* `CLOSED`: the loop adds no offset, and the next check or CA write forgets the offset (the thermostat's held value
  becomes "unknown"); the gate's owner commands the thermostat (Off, the setback, the occupant's value) and the loop never
  overwrites it, so with an owner the loop writes nothing. The one case with NO owner is a window open past its debounce
  with no pause started (gate reason `window_open`: a dashboard resume into an open window, a sensor that went dark after
  reading open): nobody else would take the offset off, so the check compares the LIVE setpoint with the plain target
  (`_remote_live_matches`, desired 0) and, if they differ, writes the plain target ONCE per `CLOSED` episode through the
  single setpoint path (`_remote_closed_resync_done`; re-armed when the gate leaves `CLOSED`), in the thermostat's
  current mode only (it lowers the heat / raises the cool setpoint and never changes the mode, so owner rule 3 holds).
  Before this (a #1194 b gap) the hallway stayed at the sleep target + up to 4 F with the window open. On the first check after it reopens, the LIVE setpoint is compared with what CA
  would command now and re-written once unless it already matches (within half a step), so no offset outlives the episode
  that closed the gate (a stranded +4 F) and none is applied twice. A gate that opens and closes again with no check and no
  CA write in between (shorter than the 1-minute floor, e.g. a phantom whole-house-fan press that the sealed-house safety
  stands down within seconds) leaves the loop's state untouched: the restore writes back the setpoint the thermostat held
  before (up to the cap, never above it), and the loop continues from there.
* `FREEZE` (owner decision D1): the offset is HELD exactly as it is -- the check neither raises nor steps down nor resets
  (the startup-wait clock included) and writes nothing; any other writer (the #489 refresh -> `apply_classification` ->
  band apply, TOU, ...) re-applies the held offset through the single path.

| Gate | Who owns the thermostat | Predicate it closes on | `whole_house_fan` | `hvac_fan` | Exit |
|---|---|---|---|---|---|
| Occupant changed the setpoint (pending) | the person | `_override_confirm_pending` via `_manual_change_protected()` | same | same | confirmed -> next row; self-resolved or cancelled -> plain target / one fresh step |
| Occupant override (confirmed) | the person | `_manual_override_active` (`decide_scheduled_band_gate` and `_manual_change_protected()`) | same | same | grace expiry or Cancel Override -> plain target / one fresh step |
| Door/window open, inside the debounce (`FREEZE`) | nobody yet: the offset is held as is | `_any_monitored_sensor_holding_open()` and `_sensor_debounce_pending` | same | same | closes inside the debounce -> nothing happened, the offset continues; outlasts it -> the pause (next row) |
| Door/window open past the debounce with no pause (e.g. a dashboard resume into an open window) | CA, but no extra degrees into a settled-open window | `_any_monitored_sensor_holding_open()`, debounce over | same | same | at once: the loop writes the plain target once if the thermostat still holds an offset (no owner writes it); close -> plain target / one fresh step |
| Door/window pause | CA's pause (HVAC Off) | `_paused_by_door` | same | same | close -> comfort restore writes the plain target, then a fresh step |
| Natural ventilation | the fan session | `natural_vent.active` | the WHF runs and owns the HVAC | the thermostat blower ventilates, the thermostat is held Off (#1142 D7) | window closes -> restore writes the plain target, then a fresh step |
| Whole-house-fan ownership (occupant press, phantom RF press) | the fan | `fan_owner.owns_hvac()` | HVAC suppressed for the fan | not applicable: the thermostat blower is not a whole-house fan (`fan_owner._is_whf_press`) | fan off -> restore writes the plain target, then a fresh step; a gate shorter than one check (a phantom press stood down within seconds) -> the restore writes back the setpoint held before, up to the cap |
| Away / vacation | the setback | `_occupancy_mode` away/vacation | same | same | home -> comfort restore writes the plain target, then a fresh step |
| Startup coalescing (300 s) | nobody; occupant changes are unsupported there (#1235) | `_startup_coalesce_active`, checked at the coordinator entry (`_async_remote_offset_tick`), not in the engine | same | same | the window ends -> the loop resumes |

"Plain target / one fresh step" = the thermostat holds the comfort target when the remote sensor is inside the band, or the
target plus ONE step when it is still off target, never the old cap and never target + 2 x offset. Heat and cool are
mirror images (the offset lowers the cool setpoint); every row holds for both.

*Choices made in (b), with the reasoning.*

* **Debounce: FREEZE (owner decision D1, 2026-11-02).** A monitored door/window that is open but inside its debounce
  freezes the loop: no raise, no step down, no reset, no loop write, and every other writer re-applies the held offset.
  Owner rule 3 is about heat or cool into a window PAST its debounce, which the door/window pause (HVAC Off, `CLOSED`)
  already guarantees. An earlier build closed the gate on the raw open instead; on a busy door (open 20 s every 3 min)
  that flapped the setpoint 66 <-> 68 F about 40 times an hour (60 at 10 s every 2 min) and re-raised at once after every
  close; with the freeze it is 0. The sensor read is `_any_monitored_sensor_holding_open()` (it also counts a sensor that
  went dark after reading open, #1181, the same read that keeps a pause alive). One limit, accepted: with two sensors, one
  settled open without a pause and another inside its debounce, the result is `FREEZE`; the held offset is then the one the
  settled-open sensor already forced to 0 at the first check after it settled.
* **Grace only is NOT a gate.** A grace (CA's own 5-minute resume grace, a fan-off hold, a blower-press grace, the manual
  grace of a dashboard resume, or an override-protecting grace whose override already cleared) is a timer for an owner, not
  an owner. `_manual_change_protected()` is the one "the occupant's change is protected" predicate and is already in the
  gate; no band writer defers on a bare grace; bedtime / wake-up / occupancy clear the override and leave the grace running
  by design and then write their band through the same path; and a protecting grace with nothing behind it is the orphan
  the watchdog heals (#508). Gating on it would leave the bedroom cold after every window close.
* **Blower sessions on an `hvac_fan` home.** Natural ventilation holds the gate through `natural_vent.active` (the thermostat
  is Off, the window open). CA's own circulation / minimum-runtime blower session and the occupant's blower press run WITH
  heat (the blower does not fight the compressor, `fan_owner._is_whf_press`), so they do not gate; the loop keeps stepping and never
  doubles the offset.
* **Startup coalescing.** The loop has no target after a restart (the target is learned from CA's first setpoint write) and
  CA writes nothing in the window, so it is inert there by construction; the coordinator entry additionally skips the check
  while `_startup_coalesce_active` so another writer's write inside the window can never be followed by loop steps.
  Occupant changes in the window stay unsupported (#1235).
* **Occupant change with an offset applied.** The occupant's value wins and CA does not step it: the change is judged by the
  ordinary guards (a value CA did not write, or the same value after 180 s, is the occupant; CA's own write echoing back is
  not, #1232), confirmed after the confirmation window, and the loop stays silent through the pending and confirmed phases.

**Failed loop write: roll back and back off.** When the loop's own write is not `EXECUTED` (failed, rejected,
blocked, superseded, unconfirmed) the offset goes back to the value the thermostat holds (no silent climb to the cap)
and the startup-wait clock is not started. The loop then waits until the LATER of `SETPOINT_RETRY_DELAY_S` (900 s,
the same interval as the read-back verify's setpoint retry) and the next remote-sensor report after the failure (only
the interval when the remote sensor is no longer in use), so a refusing thermostat sees about 4 attempts an hour instead
of 60, and the first write after recovery is one step. Any executed setpoint write, from any writer, ends the back-off.

**Context entry and exit (Issue #1194 c).** A remote context is "the resolver names a remote sensor for the indoor
reading" (`IndoorTempReading.remote_context`, key `"<context>:<entity>"`). Today that is the sleep window; the handling
below carries no context name, so any future context (and a direct handover K1 -> K2) gets it unchanged.

*Occupant outcome.* Going to bed, the bedroom offset is never stacked on the evening number: the night starts on the
plain sleep band and the loop's first decision follows it. In the morning the thermostat comes back to the plain MORNING
target: never the morning target plus the bedroom's extra degrees, and the wake routine and the loop never write two
competing values in the same minute. If no wake write comes (the wake routine skipped, the sensor removed or gone
dark), the loop's fallback writes the plain SLEEP target once after the exit grace, and the day band follows at the next
classification cycle.

Everything goes through ONE function, `SetpointSteering._sync_remote_context(ctx)`. It is called first by the single
setpoint path (`_remote_offset_for_write`, so every band writer sees the new state before it composes a value) and by
the check (`_remote_offset_check_locked`).

| Transition | Where | What it does |
|---|---|---|
| **Entry** (none -> K; a stale reading that is fresh again counts as entry) | `_enter_remote_context` | offset 0, no pending step, no startup-wait clock or actuation feedback carried over (the measured thermostat latency is a property of the thermostat and is kept); the thermostat's applied value stays what CA last wrote (0 after a plain write) or, if unknown (restart, a gate), is resolved from the LIVE setpoint on the first decision by `_remote_live_matches`, the same helper that clears a stranded offset (#1194 a) |
| First decision after entry | `_remote_awaiting_context_band` | the loop does NOT decide until a setpoint has been written INSIDE this context (`_remote_target_context == ctx.key`, stamped by every write), or the startup wait has passed (nothing wrote: decide on the target in force rather than stay silent all night). So a loop check that lands before the bedtime band can never raise the EVENING target; the band lands plain (offset 0) and the first decision follows it. Band first, then at most one fresh step: never two conflicting writes. A check that lands while another writer's setpoint is still in flight (`_temp_command_pending`, e.g. the bedtime band awaiting a cloud thermostat) does nothing; the next check decides on what that write landed |
| **Exit** (K -> none, or K -> stale) | `_exit_remote_context` | the offset, step and clock are cleared right here, BEFORE any next band is applied, so the next band's writer computes target + 0. `ended` (the resolver names no remote context at all: the window closed, the sensor was unconfigured or went unavailable) also starts the exit grace |
| Exit with no band write coming | `_remote_offset_check_locked` | if nothing else wrote the plain target, the loop writes it once, through the same single setpoint path (no new writer), after `REMOTE_OFFSET_EXIT_GRACE_S` (= the 120 s minimum startup wait, no new number). The grace is what lets a same-minute wake routine land first, so the wake band and the loop never race. A stale reading is a suspension, not an end: no grace, the plain target at once (#1194 a) |
| Sensor removed from the configuration while an offset is in force | check prelude | `remote_offset_check` no longer returns early while a context or an offset is outstanding, so the exit above runs (before, the offset stayed on the thermostat until the next 30-minute cycle) |
| Exit while a gate holds the thermostat | `_forget_remote_offset` | `CLOSED` (occupant, pause, fan, away): the owner keeps the thermostat, the offset is FORGOTTEN (applied value 0, no live-setpoint re-check later), nothing is written now or when the owner lets go (a stale sleep target must never overwrite the owner's value or the morning band). `FREEZE`: no loop write inside the debounce; the freeze ends in either outcome above |

Edge cases (heat and cool, both fan modes):

| Situation | What the occupant experiences |
|---|---|
| HA restarts inside the context | the thermostat may still hold target + 4 F with no memory of it, and CA writes nothing for the 300 s startup-coalescing window (the startup classification runs at its END, and the loop has no target before it). At about t+300 s the startup classification writes the plain sleep target (offset 0, a fresh entry stamped inside the context), and the loop's next check may raise one step right after it; it climbs to the cap again after the startup wait. So: about 5 minutes at the stale target + 4 F, a brief drop to the plain sleep target, then the bedroom is warmed again |
| HA restarts exactly at the entry minute | the startup classification writes the plain sleep band; same as a normal entry |
| HA restarts at / just before the exit minute | the startup (or wake) write is the plain morning/sleep target; the thermostat is never left at target + 4 F and never written target + offset |
| The context ends while the occupant holds an override / the window is paused / the fan owns it / away | their value stays; the loop writes nothing that morning or later; their own restore writes the morning band |
| The context ends inside a door/window debounce | no loop write in the debounce; the wake band is the plain morning target; a blip changes nothing |
| The wake time is moved while inside the context | a changed time only takes effect after a reload (the options notice), i.e. a restart in the middle of the context, handled above. A live change of the configured time still works: the window ends, the loop clears the offset once (after the grace) and the wake routine writes the morning band at its own time |
| The context ends while the loop is backing off after a refused write | if the wake write goes through it ends the back-off and the morning target is plain. If nothing else writes, the loop waits out the back-off (15 min after the failure; only the interval, since no remote report exists any more), then writes the plain target once: the thermostat is refusing writes, so CA does not hammer it |
| The bedroom sensor goes unavailable mid-night | an exit: after the grace the plain sleep target is written once; when the sensor is back, a new entry starts from zero (the loop waits for a setpoint written inside the new context, or the startup wait) |

Not covered by a code path, deliberately: moving the wake time LATER while a stale wake trigger is still pending cannot
happen (the trigger is registered from the same configuration, so it is re-registered with the reload that applies the
change).

**Status, chart and diagnostics (Issue #1194 d).** On an offset night the hallway thermostat is deliberately above the
bedroom's sleep target. The person in the bedroom used to see `70F (CA: 66F)` on the HVAC card (the #402 divergence
check comparing the thermostat with the band edge), which reads like a disagreement, and the chart drew the commanded
70 F as if the sleep band had moved. There is now ONE description of the loop and every surface reads it.

* **One source of truth.** `SetpointSteering.remote_offset_state()` returns a `remote_offset.RemoteOffsetState`
  (internal F). It is a pure read: the gate is asked (`_remote_offset_gate_and_reason()`, the same composition
  `_remote_offset_gate()` returns the first element of), freshness comes from `_remote_context()`, and the decision
  is the reason the loop STORED when it decided (`_remote_last_reason`: a `RemoteOffsetDecision.reason`, or `stale`;
  cleared by `_reset_remote_offset`). Nothing is re-decided in the display layer.
  `remote_offset.classify_loop_state()` names the state; `remote_offset_view()` converts to the display unit and
  builds the sentence; `remote_offset_view_for(engine, unit)` is the tolerant entry point the consumers call.
* **Loop states** (`RemoteLoopState`, first match wins): `clearing` (out of any context, no owner holds the thermostat,
  and it still holds the offset CA wrote: the 120 s exit grace (`detail` `exit_grace`, read from `_remote_exit_at` +
  `REMOTE_OFFSET_EXIT_GRACE_S`) or the failed-write back-off (`backing_off`), #1194 c), `inactive` (primary sensor in
  use: no loop), `stale`
  (remote reading older than 120 min), `gated` (an owner: `occupant_change`, `override`, `away`,
  `door_window_pause`, `fan`, `window_open`, `fireplace` (#1545: the fire hold)), `frozen` (door/window open inside its debounce, `debounce`), `waiting` (the
  context just began and the loop holds its first decision until the context's own band is written,
  `_remote_awaiting_context_band`, `detail` `context_band`, #1194 c),
  `clamped` (last stored reason `at_cap`; `ClampLimit.CAP` = the +4 F / +2 C cap, `ClampLimit.BAND_EDGE` = the
  opposite band edge, named by `binding_limit()`, the same comparison `max_magnitude_f()` makes), `active`
  (an offset in force and the last reason is `raised`, `awaiting_startup`, `equipment_running` or `stepped_down`),
  `holding` (anything else, including no offset).
* **Status payload** (`/api/climate_advisor/status`, key `remote_offset`, `null` when no remote sensor is configured
  and no context or offset is outstanding, `_remote_offset_in_play()`, the same test the check's prelude uses, so a
  sensor removed mid-night still shows `clearing` until the offset is off):
  `state`, `detail`, `context`, `context_label`, `mode`, `comfort_target`, `commanded`, `offset_applied` (signed, display
  unit delta) and `offset_applied_f` (signed, internal F), `offset_active`, `expected_setpoint`, `clamp_limit`,
  `gate_reason`, `last_decision_reason`, `remote_reading`, `remote_reading_age_s`, `unit`, `text`. Absolute temperatures
  use `display_temp`, the offset and cap use `display_delta` (a delta never takes the +32).
* **#402 comparison.** The page compares the thermostat's setpoint with `remote_offset.expected_setpoint` (the
  commanded value) while an offset is held, so a deliberate offset is never a "(CA: 66F)" disagreement; a thermostat
  that reports something other than the commanded value still shows `(CA: <commanded>)`. `expected_setpoint` is set
  only while CA intends the offset (`active`, `holding`, `clamped`, `frozen`) and the page uses it only while the
  thermostat is in the offset's mode (`remote_offset.mode === hvac_mode`); with no offset, or while `gated` / `stale`
  (CA no longer intends it, though the thermostat may still hold it until the next write goes through), it is `null`
  and the band-edge comparison applies, so a stranded offset shows as `(CA: <band edge>)`. The offset gets its own line (`text`).
* **Chart.** `chart_log.append(comfort_target=...)` records the room's target on rows where an offset is in force
  (`SetpointSteering.remote_offset_state()` via `chart.comfort_target()`; absent otherwise). The `Target`
  line (`effective_target_history`) uses `comfort_target` when present, so it never moves; the commanded value is its
  own series, `commanded_setpoint_history`, drawn as the dashed `Thermostat set` line (only on offset rows; it follows
  the Target toggle). It has its own legend item, shown only while the series is in the range
  (`#legend-thermostat-set`), and a hover value (`_commandedHoverItem`: the last commanded row at or before the cursor,
  nothing across a gap or while the line is toggled off). Hourly/daily buckets (7d/30d/1y) carry `comfort_target` too
  (`chart_log._bucket_comfort_target()`): when any row in a bucket has one, the bucket averages each row's comfort
  target, or its `setpoint` when it has none (the extractor's own preference), so a long range never shows an offset
  night as a band change; buckets without an offset row are unchanged.
* **AI context and diagnostics.** The same view is the `remote_sensor_offset` block of the AI `HVAC ENTITY` section and
  the `remote_offset` key of `build_diagnostic_snapshot()` (not repeated in the investigator's text footer, which
  already follows the AI sections).

**Status text, before / after** (heat, sleep window, target 66 F, hallway thermostat commanded to 70 F):

| State | Before | After |
|---|---|---|
| clamped at the +4 F cap | `70°F (CA: 66°F)` | `Bedroom 66°F target - thermostat set 70°F (+4°F, clamped at the +4°F cap)` |
| clamped at the opposite band edge (ceiling 67) | `67°F (CA: 66°F)` or nothing | `Bedroom 66°F target - thermostat set 67°F (+1°F, clamped at the comfort band ceiling)` |
| raising | `68°F (CA: 66°F)` or nothing | `Bedroom 66°F target - thermostat set 68°F (+2°F, raising)` |
| waiting for the thermostat to start | same | `... (+2°F, waiting for the thermostat to start)` |
| holding the offset, bedroom in band | same | `... (+2°F, holding)` |
| door/window inside its debounce | same | `... (+4°F, held, window or door just opened)` |
| gated (e.g. window pause) | `66°F` | `Bedroom offset off: paused for an open window or door` |
| bedtime, before the sleep band lands (`waiting`) | `66°F` | `Bedroom offset starting: waiting for the bedtime setting` |
| the night ended, exit grace (`clearing`) | `70°F (CA: 68°F)` | `Bedroom offset ending - thermostat still set 70°F (+4°F, clearing)` (the `(CA: X)` note stays: CA no longer intends the offset) |
| the night ended during a write back-off (`clearing`) | same | `... (+4°F, clearing, retrying after a refused write)` |
| remote reading stale | `66°F` | `Bedroom sensor not reporting - offset not in use` |
| no offset in force | `66°F` | `66°F` (no extra line) |
| thermostat reports 74 F while 70 F was commanded | `74°F (CA: 66°F)` | `74°F (CA: 70°F)` |

*Issue #1399 wording (supersedes the strings above):* the offset and the cap are gaps, so `remote_offset_text()` writes
them as unsigned plain degrees with the side of the target (`_gap_text()` / `_delta_text()` in `remote_offset.py`):
`Bedroom 66°F target - thermostat set 70°F (4° above the target, clamped at the 4° cap)`; in Celsius the gap is scaled
only (3.6 F -> `2°`, never -32). The thermostat line on both Status pages is one sentence, e.g. `Heating to 68°F · idle
now`, and the #402 disagreement reads `(Climate Advisor wants 70°F)` instead of `(CA: 70°F)`.

**Simulation coverage (Issue #1194, increment e).** *Occupant outcome:* the claim "the bedroom reaches the sleep
temperature through a hallway thermostat that cannot see it" is proven in simulation, in both fan modes, heat and
cool, before it is trusted overnight. The harness bedroom (`tools/sim_harness/world.py` `BedroomNode`, optional and
off by default; spec in `docs/sim-harness-spec.md` "Remote Bedroom Node and the #1194 Scenarios") lags behind the
hallway, is cooled by outdoors, puts a register plume on its SENSOR while the furnace runs, and reports on change so
`last_reported` can idle for an hour. The hallway thermostat cycles on its own asymmetric deadband (#1234).

* **Tier A:** 17 pending scenarios (`tools/simulations/pending/remote_offset_1194e_*.json`) run the real coordinator
  and engine: heat and cool nights, both +/-4 F caps, both opposite-band-edge caps, stale fallback, FREEZE inside the
  debounce, pause past it with a clean exit, override, away, whole-house fan, natural ventilation, sleep-window
  entry/exit, a 90 s late context-free thermostat echo (#1232) and two whole closed-loop nights. Each fails when the
  offset is deleted; the finer mutations each scenario also fails on are recorded in its own `notes`.
* **Tier B (real HA):** `tests_ha/test_remote_offset_sim_1194e.py`: the 1-minute timer, the 120-minute stale drop by
  the timer alone, the loop's own steps echoing back 45 and 110 s late, an occupant's change in flight, and a restart
  mid-night.
* **Night comparison against POC v2** (the real engine through the harness bedroom, a synthetic 20:30-06:30 night with
  the POC's measured hallway and plume parameters, 54 -> 45 F outdoors; not the recorded 2026-10-31 trace). Loop
  writes exclude the entry (66 F) and wake (68 F) writes, as the POC's count did:

| Learned swing H | Loop writes (POC v2) | Furnace starts (POC v2) | Max starts / hour (POC v2) | Shortest off time (POC v2) | Room minimum | F-min under 66 F |
|---|---|---|---|---|---|---|
| 0.59 | 22 (16) | 6 (4) | 2 (2) | 50 min (44-49) | 65.3 F | 211 |
| 1.0 | 16 (12) | 4 (3) | 1 (2) | 58 min (43) | 65.0 F | 303 |
| 1.5 | 10 (6) | 3 (2) | 1 (1) | 74 min (194) | 64.4 F | 415 |
| loop deleted | 0 | 0 overnight (one at 06:30, the wake write) | 0 | n/a | 63.1 F | 560 |

  The same shape as the POC: fewer writes and furnace starts as H grows, every cycle 5-9 minutes and cut by the plume
  (about 4 loop writes per start, as in the POC), never more than 2 starts in an hour (the daytime rate is
  0.7/h). The synthetic bedroom relaxes between cycles, so the counts run 1.3-1.7x the POC's; a coarser bedroom that
  holds its heat longer cycles less. Reproduce: `python -m tools.sim_harness.remote_night 0.59 1.0 1.5`.

**Before / after (heat, sleep window, bedroom 64.0 F, target 66 F, hallway at setpoint).**

| Situation | Before | After |
|---|---|---|
| Bedroom below target - swing | setpoint 66 F, furnace idle all night | 68 F, then 70 F (cap) if the thermostat has not started within the wait |
| Furnace started, bedroom rises above target + swing | n/a | offset steps down one step per check; cycle ends on the thermostat's own hysteresis |
| Bedroom inside the band | setpoint 66 F | setpoint 66 F (offset unchanged, no write) |
| Remote sensor silent for > 120 min | setpoint 66 F | setpoint 66 F (offset dropped) |
| Occupant changes the setpoint / window opens / WHF runs | CA stands down | CA stands down, offset forgotten |
| Sleep window ends | wake band written | wake band written with no offset (the indoor reading is primary again) |

### Test coverage

| Test | File |
|---|---|
| `TestSelectPredIndoor` (archive wins, warm-up fallback, none, archived 0.0 still archive) | `tests/test_pred_archive.py` |
| `test_pred_indoor_warmup_fallback_uses_real_select_pred_indoor` | `tests/test_coordinator_chart.py` |
| `TestChartLogAppendIndoorNone` (`pred_indoor` written with null indoor, accurate DEBUG text, written with indoor present) | `tests/test_temperature_sensors.py` |
| Issue #1035 thermal outage: `_current_sample` None, HVAC start skipped + `indoor_unavailable` rejection, learning-health and AI-context registries, event-driven skip | `tests/test_thermal_sample_outage.py` |
| Issue #1036 snapshots: `HomeDecision.indoor_temp_f`, `OdeCeilingGuardDecision.indoor/outdoor`, no crash when indoor vanishes | `tests/test_indoor_snapshot_decisions.py` |
| Issue #1038 engine event indoor: Celsius conversion, sensor source, implausible readings | `tests/test_engine_event_indoor_unit.py` |
| Issue #1037 blind-fan safety: detection, once-per-episode alert, 30-min stop through the real `natural_vent.exit_nat_vent`, cycling-off stop, override/economizer alert-only, min-runtime ignored, rate-limited retry, stale-episode gap, recovery before/after stop, backstop wiring + failure isolation, coordinator recovery hook, Fan-card suffix | `tests/test_indoor_blind_fan_stop.py` |
| Issue #1037 blind-fan renderers + fan-release ownership mirror | `tests/test_activity_renderers.py` (`TestFanBlindRenderers`) |
| `test_indoor_temp_range_check_rejects_extreme_low` | `tests/test_coordinator_chart.py` |
| `test_indoor_temp_range_check_rejects_extreme_high` | `tests/test_coordinator_chart.py` |
| `test_indoor_temp_range_check_accepts_normal` | `tests/test_coordinator_chart.py` |
| `TestSleepSensorOverrideDirect` (9 cases: valid override, missing/non-numeric/implausible fallback, double-failure, window-inactive, entity-unset, Celsius) | `tests/test_indoor_temp_helper.py` |
| `TestSleepSensorOverrideBothCallPaths` | `tests/test_indoor_temp_helper.py` |
| Indoor sensor failure: resolver reasons, `next_fallback_episode`, funnel announcements, Settings suffix (Issue #1033) | `tests/test_indoor_temp_helper.py`, `tests/test_indoor_sensor_fallback.py`, `tests/test_fallback_episode.py`, `tests/test_api.py`, `tests/test_activity_renderers.py` (written by the implementing agents; names not verified at doc time) |
| `issue_895_sleep_indoor_sensor_swap` (pending scenario) | `tools/simulations/pending/` |
| Remote-sensor outer loop offset core (Issue #1194 a): pure decision, units, provenance, heat/cool, caps, swing source, freshness, startup wait, single-path callers, gates, coordinator wiring | `tests/test_remote_offset_1194a.py` |
| Remote-sensor outer loop context entry and exit (Issue #1194 c): entry hold and plain band, exit clear, exit grace and the one fallback write, exit during every gate, restart at the boundaries, a moved wake time, the failed-write back-off, a second hypothetical context | `tests/test_remote_offset_context_1194c.py`, `tests_ha/test_remote_offset_context_1194c.py` (real HA: a whole night entry to exit, the sensor dropping out overnight; both fan modes) |
| Remote-sensor outer loop Status / chart / diagnostics (Issue #1194 d): every loop state and its text, both clamp limits (heat and cool), the #402 comparison data, Celsius, chart series, diagnostics and AI fields | `tests/test_remote_offset_status_1194d.py`, `tests_ha/test_remote_offset_status_1194d.py` (real HA: Status payload and chart on an offset night, both fan modes), `tests/ui/remote-offset-status.spec.js` (Playwright; not run here) |
| Remote-sensor outer loop gates (Issue #1194 b): every gate through the real coordinator and engine in both fan modes, heat and cool, enter / during / exit, the composed predicate's truth table, the startup-coalescing window | `tests/test_remote_offset_gates_1194b.py`, `tests_ha/test_remote_offset_gates_1194b.py` (real HA: door/window and manual override, both fan modes) |
| Remote-sensor outer loop simulation (Issue #1194 e): the harness bedroom node (coupling, lag, plume, sensor), byte-identical plans, the new harness hooks and assertions, the closed-loop night with and without the loop | `tests/test_remote_sim_1194e.py` |
| Remote-sensor outer loop Tier A scenarios (Issue #1194 e): 17 pending scenarios through the real coordinator, each failing when its behaviour is removed | `tools/simulations/pending/remote_offset_1194e_*.json`, run by `tests/test_production_harness.py` |
| Remote-sensor outer loop real-HA tier (Issue #1194 e): 1-minute timer, stale drop, late echo, restart | `tests_ha/test_remote_offset_sim_1194e.py` |
| Remote main sensor (Issue #1838): the setting and its default, the steering sensor vs the comfort reading, the one steering write naming the thermostat, heat and cool all day, caps, every stand-down, setting off, bedtime / wake handover with and without a sleep sensor, restart mid-offset, two zones, the coordinator's listener and 1-minute floor; the loop's own gate and context through each stand-down and handover window; a mode change starting from the plain target (shoulder-season day); one time-of-use bank write per window with an offset held; the steering thermostat as the one place reads and writes go through; Off -> Heat adoption at target + offset; the v4 forecast steering the main node all day | `tests/test_remote_main_sensor_1838.py`, `tools/simulations/pending/remote_main_1838_*.json` (run by `tests/test_remote_main_sensor_1838.py`), `tests_ha/test_remote_main_sensor_1838.py` (real HA) |

---

## 21. Thermal Learning Health

### 21.1 Overview

The thermal learning engine uses OLS regression and quality gates to ensure only reliable observations update the model. Prior to Issue #124, rejections were logged as warnings with no persistent audit trail, making it impossible to distinguish "correctly rejecting noise" from "not learning anything" without SSH access. Issue #124 adds structured rejection events and a `learning_health` surface so the model's decision process is auditable without log access.

No OLS math, automation behavior, or thermal thresholds changed in Issue #124. The only behavioral difference is that `abandon()` now logs at `INFO` level (downgraded from `WARNING`) because rejections are expected steady-state behavior, not anomalies.

### 21.2 Rejection Reason Codes

Seven `REJECT_*` constants in `const.py` identify every point where an observation can be discarded. Each constant is also stored as the `reason_code` field in the `ThermalRejectionEvent` emitted at that point.

| Constant | Value | When fired |
|---|---|---|
| `REJECT_TOO_FEW_SAMPLES` | `"too_few_samples"` | Sample count < required minimum before OLS runs |
| `REJECT_SMALL_DELTA` | `"small_delta"` | Total indoor ΔT below `THERMAL_ROLLING_MIN_DELTA_T_F` (0.2°F) |
| `REJECT_OLS_BAD_FIT` | `"ols_bad_fit"` | OLS R² < `THERMAL_MIN_R_SQUARED` (0.2) |
| `REJECT_OLS_WRONG_SIGN` | `"ols_wrong_sign"` | OLS produced a positive k_passive (physics violation) |
| `REJECT_OLS_BOUNDS` | `"ols_bounds"` | k_passive outside `[THERMAL_K_PASSIVE_MIN, THERMAL_K_PASSIVE_MAX]` = `[-0.5, -0.001]` hr⁻¹ |
| `REJECT_ABANDONED` | `"abandoned"` | Observation abandoned before OLS could run (e.g., HVAC mode change, wall-clock timeout) |
| `REJECT_STRETCH_ENDED` | `"stretch_ended"` | A passive or ventilation stretch ended normally (HVAC started, a window or the fan changed, the window cap, equilibrium) after its chart-log fit already ran over it (Issue #1775). Not a rejection: the Analysis card and the Debug tab call it "ended", the AI context counts it as a normal end, and a vent stretch re-opened at the rolling-window cap (still going, no fit yet) leaves no event at all. Older versions stored these ends as `abandoned` with no `reason` key; for the passive and ventilation types the display reads such an entry as an end (not claiming a fit). A new `abandoned` event (it has a `reason`, e.g. HVAC started before the stretch had enough readings and no fit ran) is a real skip |
| `REJECT_INDOOR_UNAVAILABLE` | `"indoor_unavailable"` | An HVAC observation could not start because the indoor sensor was unreadable at session start (Issue #1035). Operational interruption, not a signal-quality failure; recorded via `add_rejection()`, no OLS ran |

### 21.3 `ThermalRejectionEvent` Fields

`ThermalRejectionEvent` is a `TypedDict` defined in `learning.py`. An instance is emitted at every rejection point and appended to the per-obs-type rejection log.

| Field | Type | Description |
|---|---|---|
| `obs_type` | `str` | Observation type that was rejected (e.g., `"passive_decay"`) |
| `reason_code` | `str` | One of the `REJECT_*` constants |
| `n_samples` | `int` | Sample count at rejection time |
| `n_required` | `int` | Minimum required for this observation type |
| `r_squared` | `float \| None` | R² achieved; `None` when OLS never ran (e.g., `too_few_samples`, `abandoned`) |
| `r_squared_required` | `float \| None` | R² floor (`THERMAL_MIN_R_SQUARED = 0.2`); `None` when OLS never ran |
| `delta_t_f` | `float \| None` | Observed indoor ΔT in °F at rejection time |
| `delta_t_required` | `float \| None` | Required ΔT floor (`THERMAL_ROLLING_MIN_DELTA_T_F = 0.2°F`) |
| `elapsed_minutes` | `int \| None` | Wall-clock duration of the observation in minutes |
| `timestamp` | `str` | ISO 8601 datetime of the rejection |
| `reason` | `str` | Issue #1775, additive: the free-text reason the event was recorded with (for example `hvac_started`, `sensor_opened`). Events stored before 0.9.106 have no such key; readers fall back to `reason_code` |

### 21.4 `compute_k_passive()` 3-Tuple Return

`compute_k_passive()` in `learning.py` previously returned a 2-tuple `(k_passive, r_squared)` — returning `(None, 0.0)` for five distinct failure modes with no way for the caller to distinguish them. Issue #124 extends the return to a 3-tuple `(k_passive, r_squared, reason_code)`:

| Failure path | k_passive | r_squared | reason_code |
|---|---|---|---|
| Too few samples (< min + 1) | `None` | `0.0` | `REJECT_TOO_FEW_SAMPLES` |
| Too few valid rate/delta pairs | `None` | `0.0` | `REJECT_TOO_FEW_SAMPLES` |
| No variation (sum_d2 == 0) | `None` | `0.0` | `REJECT_SMALL_DELTA` |
| k_passive outside bounds | `None` | `0.0` | `REJECT_OLS_BOUNDS` |
| R² < minimum | `None` | r_squared | `REJECT_OLS_BAD_FIT` |
| Success | k_passive | r_squared | `None` |

All callers in `observations_live.py` unpack the 3-tuple and use the `reason_code` to populate the `ThermalRejectionEvent` before calling `abandon()`.

### 21.5 `THERMAL_MIN_DECAY_SAMPLES` Alignment Contract

`THERMAL_MIN_DECAY_SAMPLES = 4` is the single source of truth for OLS sample-pair floors on rolling decay observations.

The coordinator pre-gates on `THERMAL_MIN_DECAY_SAMPLES + 1 = 5` pairs before calling OLS. This guarantees that at least 4 pairs are available for rate-pair construction inside `compute_k_passive()`. The inner function's own floor check (`_min_s = THERMAL_MIN_DECAY_SAMPLES`) is therefore never reached unless the outer gate logic is bypassed.

`THERMAL_MIN_POST_HEAT_SAMPLES` (4) is only `compute_k_passive`'s default floor now; heating/cooling runs no longer have a post-heat phase (Issue #1512). Do not change `THERMAL_MIN_DECAY_SAMPLES` independently — the `+1` offset between the outer gate and the inner floor is intentional and must be preserved.

### 21.6 `learning_health` Dict in `get_thermal_model()`

`get_thermal_model()` returns a `learning_health` key containing per-obs-type health summaries aggregated from the `observations` part's `_rejection_log`:

```
learning_health: {
    obs_type: {
        "attempts":   int,          # total observation starts (committed + all rejections)
        "committed":  int,          # successful commits to LearningState
        "rejections": {
            "too_few_samples": int,
            "small_delta":     int,
            "ols_bad_fit":     int,
            "ols_wrong_sign":  int,
            "ols_bounds":      int,
            "abandoned":       int,
        },
        "last_rejection": ThermalRejectionEvent | None,
    }
    for obs_type in [
        "hvac_heat", "hvac_cool", "passive_decay",
        "vent_window_decay", "vent_fan_decay", "solar_gain"
    ]
}
```

The coordinator builds this dict from `self._rejection_log` and passes it to `get_thermal_model()`, which includes it verbatim in the returned dict.

### 21.7 Persistence

- `self._rejection_log: dict[str, list[dict]]` is stored on the coordinator instance, keyed by obs_type.
- Each per-obs-type list is capped at **100 entries** (oldest evicted first when the cap is reached).
- Maximum total stored: **600 entries** across 6 obs types.
- Persisted across HA restarts via `LearningState.rejection_log`. The cap is enforced on load to guard against file corruption.

### 21.8 Sensor Attribute Exposure

`ClimateAdvisorComplianceSensor.extra_state_attributes` exposes a `thermal_learning_health` key. In compliance with the security rule against exposing raw behavior data in attributes, only summary counts and the last rejection reason code are exposed — not the full `ThermalRejectionEvent` dicts:

```
thermal_learning_health: {
    obs_type: {
        "attempts":              int,
        "committed":             int,
        "rejections":            {reason_code: int, ...},
        "last_rejection_reason": str | None,
    }
}
```

### 21.9 `tools/thermal_health.py` Usage

Standalone CLI tool. Requires `HA_URL` and `HA_TOKEN` environment variables (same pattern as `tools/validate.py`). Prints two sections.

**Section 1 — Historical Aggregates** (existing): reads `thermal_learning_health` from the compliance sensor attribute via HA REST API. Shows per-obs-type rejection counts and last rejection reason.

```
Thermal Learning Health Report
═══════════════════════════════
obs_type            attempts  committed  rejections  last rejection
─────────────────────────────────────────────────────────────────
passive_decay       12        3          9           too_few_samples (n=3/5)
hvac_heat           8         5          3           ols_bad_fit (R²=0.08/0.20)
hvac_cool           6         4          2           abandoned
vent_window_decay   2         0          2           too_few_samples (n=2/5)
vent_fan_decay      0         0          0           —
solar_gain          1         0          1           small_delta (ΔT=0.1°F/0.2°F)
```

**Section 2 — Current Observations** (added in Issue #125): reads `thermal_pipeline` from `GET /api/climate_advisor/automation_state`. Shows a live table of every observation currently accumulating samples. Fields are sourced from `pipeline_summary()` in `observations_live.py`.

```
Current Observations
--------------------
obs_type            status      elapsed   samples  last_smp  indoor           outdoor   delta
vent_window_decay    monitoring  164.3 min 6        2.1 min   71.8-72.1°F      69.0°F    0.3°F

(Rejection log entries: vent_window_decay=5)
```

If the debug-state endpoint is unreachable or returns no `thermal_pipeline` key, the tool prints a warning and skips Section 2 — it does not abort.

No new secrets or external dependencies. Run from the project root after setting env vars.

### 21.10 Test Coverage

| Test | File |
|---|---|
| `compute_k_passive()` 3-tuple reason codes (all 5 failure paths + success) | `tests/test_thermal_rejection.py` |
| Rejection log accumulation on abandon | `tests/test_thermal_rejection.py` |
| Rejection log per-type cap at 100 entries | `tests/test_thermal_rejection.py` |
| Rejection log persisted in `LearningState` and reloaded on startup | `tests/test_thermal_rejection.py` |
| `learning_health` present in `get_thermal_model()` with correct counts | `tests/test_thermal_rejection.py` |
| `last_rejection` populated after a rejection event | `tests/test_thermal_rejection.py` |
| `thermal_learning_health` in compliance sensor attributes | `tests/test_thermal_rejection.py` |
| Sensor attribute exposes counts/summary only (not raw events) | `tests/test_thermal_rejection.py` |

### 21.11 Log Taxonomy (Issue #125)

Issue #125 adds structured log lines at key points in the observation lifecycle. The following table documents every new log line, its level, source method, and field semantics.

| Log line format | Level | Source method | What it means |
|---|---|---|---|
| `Thermal rolling window: obs_type=<T> n=<N> elapsed=<E>min indoor=[<lo>..<hi>] (ΔT=<dt>°F) outdoor=<out>` | INFO | `_commit_rolling_window()` | Fires immediately before every rolling-window commit attempt, including ones that will be rejected. `n` = sample count; `ΔT` = max−min indoor temp across samples; `outdoor` = last sample's outdoor temp or `?` if unavailable. |
| `Thermal pipeline: <N> pending observations active` | INFO | `_async_update_data()` | Emitted once per coordinator update cycle when at least one pending observation exists. Confirms the pipeline is alive without requiring full debug-state output. |
| `Thermal event commit failed (<T>): k_passive rejected (R²=<r2>, n=<N>, indoor_ΔT=<dt>°F) code=<code>` | INFO | `_commit_event_from_dict()` | Rejection of a decay observation after OLS. `indoor_ΔT` is the max−min span across all sample indoor temps. `code` is one of the `REJECT_*` constants. |
| `Thermal obs abandoned [type=<T> reason=<code> n=<N>/<req> dt=<dt>°F/? elapsed=<E>m]` | INFO | `abandon()` | Fires whenever an observation is discarded before commit. `elapsed` is now always populated from `obs["start_time"]` — the `?` value that appeared in Issue #124 logs no longer occurs. |
| `compute_k_passive: wrong sign k_p=<v> (must be < 0) n=<N>` | DEBUG | `compute_k_passive()` | OLS returned a positive k_passive — a physics violation. The observation is rejected with `REJECT_OLS_WRONG_SIGN`. |
| `compute_k_passive: out of bounds k_p=<v> (must be in [<min>, <max>]) n=<N>` | DEBUG | `compute_k_passive()` | OLS result is outside the `[THERMAL_K_PASSIVE_MIN, THERMAL_K_PASSIVE_MAX]` interval. Rejected with `REJECT_OLS_BOUNDS`. |

**Reading the rolling-window line during a flat-temperature episode:**

When indoor temperature is stable (HVAC holding setpoint, mild outdoor conditions), a sequence like this is normal and expected:

```
Thermal rolling window: obs_type=vent_window_decay n=6 elapsed=5.0min indoor=[72.0..72.0] (ΔT=0.00°F) outdoor=69.0
Thermal event commit failed (vent_window_decay): k_passive rejected (R²=0.000, n=6, indoor_ΔT=0.00°F) code=ols_bad_fit
Thermal obs abandoned [type=vent_window_decay reason=ols_bad_fit n=6/4 dt=0.00°F/? elapsed=35m]
```

`R²=0.000` with `indoor_ΔT=0.00°F` means the indoor temperature was effectively flat — there was no temperature excursion for OLS to fit. This is **not a bug**. The learning engine correctly refuses to extract a thermal decay rate from flat data; fitting a slope to a flat line would produce a meaningless or unstable k_passive. This condition occurs whenever indoor and outdoor temperatures are within 2–3°F of each other, or when HVAC is actively cycling to maintain a stable setpoint. Resolution: wait for a natural temperature excursion — a warm afternoon, a morning pre-heat, or an overnight cooldown — to provide the ≥ 0.2°F indoor ΔT the quality gate requires.

### 21.12 `thermal_pipeline` Key in `/api/climate_advisor/automation_state`

Issue #125 adds a `thermal_pipeline` key to the debug-state API response. This key is built on every call by `pipeline_summary()` in `observations_live.py` and reflects the live state of all pending observations at the moment of the request.

**Response shape:**

```json
{
  "thermal_pipeline": {
    "pending": [
      {
        "obs_type": "vent_window_decay",
        "status": "monitoring",
        "elapsed_minutes": 164.3,
        "sample_count": 6,
        "last_sample_age_minutes": 2.1,
        "indoor_range_f": [71.8, 72.1],
        "indoor_delta_f": 0.3,
        "outdoor_f": 69.0
      }
    ],
    "rejection_log_counts": {
      "vent_window_decay": 5
    }
  }
}
```

**Field semantics:**

| Field | Type | Description |
|---|---|---|
| `pending` | `list` | One entry per obs_type currently in `_pending`. Empty list when no observations are active. |
| `pending[].obs_type` | `str` | Observation type key (e.g., `"passive_decay"`, `"vent_window_decay"`) |
| `pending[].status` | `str` | Raw `status` field from the pending observation dict (e.g., `"monitoring"`) |
| `pending[].elapsed_minutes` | `float \| null` | Minutes since observation started; `null` if `start_time` is absent or unparseable |
| `pending[].sample_count` | `int` | Number of samples accumulated so far |
| `pending[].last_sample_age_minutes` | `float \| null` | Minutes since the most recent sample; `null` if `last_sample_time` is absent |
| `pending[].indoor_range_f` | `[float, float] \| null` | `[min, max]` of indoor temps across all samples; `null` if no samples have `indoor_temp_f` |
| `pending[].indoor_delta_f` | `float \| null` | `max − min` indoor temp; `null` if no samples |
| `pending[].outdoor_f` | `float \| null` | Outdoor temp from the last sample; falls back to coordinator's `_last_outdoor_temp`; `null` if neither is available |
| `rejection_log_counts` | `dict[str, int]` | Per-obs-type count of entries in `_rejection_log`. Mirrors the same data visible in `learning_health` but scoped to raw counts only, for quick triage without parsing `ThermalRejectionEvent` dicts. |

---

_Last Updated: 2026-06-12_


## Two thermostats: the planning source (Issue #1546, part 2)

Per mode, `source_learning.choose_planning(active, mode, rates, both)`:

* One source in use for the mode (`router.plan(selection, views, mode).active`): that source (`basis` `in_use`).
* Both, either rate not learned: the unlearned source (`slower`; planning waits for it).
* Both, rates `r_main`, `r_second` (F/h): the slower source, `r_slow = min(r_main, r_second)`.
* Both, and both-running learned (`runs >= 5`, `hours >= 5`, each overlap `>= 1800 s`): `combined = clamp(rate_both, max(r_main, r_second), r_main + r_second)`, `scale = combined / r_slow` (`basis` `combined`).

`q` per overlap = `(T_end - T_start) / h - k_passive * mean(T_in - T_out)` (`k_passive` negative, from the decisions' model), `rate_both` = the duration-weighted mean of `q` (heat) or `-q` (cool), None unless positive; rows another learning reason masks are skipped, and each overlap counts toward `runs` / `hours` even when its rate cannot be measured.

The decisions read `overlay_rates(base, mode, source_rates, scale)`: the mode's rate keys from `rates_from_house` of the shared house (the primary's house terms with the planning source's `q_h` / `q_c`), times `scale`; `None` (not learned) blanks them to the defaults. The house stepper takes `house[q_h|q_c] * scale` and, for heat, the source's `tau_e` (0 for a forced-air second source); a mode its planning source has not learned gets gain 0 (`stepper_lead_minutes` returns None, the formula applies to that mode only).

Early turn-down after a source change: kept while `emitter_stop_early_minutes(new stepper, indoor now, day floor, minutes_to_drop = minutes left) >= minutes left`, else ended. After-heat: `after_heat_s = clamp(3 * tau_e, 1 h, 12 h)` for radiators / underfloor (prior `tau_e` 1 h / 3 h), 0 otherwise.

## Two thermostats: the backup takeover wait (Issue #1983)

When the thermostat in use (**U**) stops responding (`unavailable`, `unknown` or no state), the other one (**O**) may stand in for it only after U has been unresponsive for the zone's whole `backup_takeover_delay_seconds` (default 120 s, 60-3600 s). The wait is strict: no exception below any temperature (owner decision), also after a restart. While it runs O is held in the router (`SourceHold(O, "takeover", stands_in_for=U)`), so every plan keeps U as the lead and commands land on U, which drops them while offline.

| Situation | What happens | Tests |
|---|---|---|
| U (selected first, leading, Main or Second) stops responding; O off | O held at once, before any handler of the change runs; the wait starts | `tests/test_backup_takeover_1983.py::test_a_command_during_the_wait_lands_on_the_silent_thermostat` |
| A command (cycle, setpoint) during the wait | Sent to U; nothing reaches O | same |
| U back within the wait | Hold and wait end; nothing sent to O, no notice | `test_back_within_the_wait_sends_nothing_to_the_backup` |
| Wait over, U still out | Hold released, re-route: O takes the job at the carried target; `notify.heat_source_takeover` once per outage | `test_after_the_wait_the_backup_takes_over_and_the_user_is_told_once` |
| U back after the takeover | O keeps the job for the wait before switching back, then U takes it back and O is turned off once ([below](#switching-back-the-wait-and-the-notice)) | `tests/test_source_switch_back_1983.py::test_the_boiler_keeps_heating_until_the_daikin_has_answered_for_ten_minutes` |
| U unavailable or missing at setup, O off or unavailable | Held from setup; O takes over only if U is still out when the wait ends | `test_a_restart_with_the_thermostat_offline_waits_too` |
| U unavailable at setup, O already in a mode other than Off | Not held: O keeps running | `test_a_backup_already_running_at_start_is_not_held` |
| Heat source switched to O, or to Both, during the wait | O runs at once (the hold counts only while O stands in for U) | `test_choosing_the_backup_explicitly_runs_it_at_once` |
| Both | No hold; unchanged (the source still responding keeps running) | `test_both_has_no_hold` |
| Job the missing source cannot do (by the modes it last reported), e.g. cooling with a heat-only boiler out | No hold: the other source does that job anyway | `tests/test_source_holds_1983.py::test_a_takeover_hold_counts_only_for_a_job_the_missing_source_can_do` |
| U flaps (back, then out again) | Each new outage restarts the wait | `test_each_new_outage_restarts_the_wait` |
| Delay changed during a wait | Re-armed for the new delay minus the time already waited (at least 0) | `test_a_delay_change_mid_wait_re_arms_for_the_time_left` |
| Observe-only (Automation off) | Holds and waits run; nothing is sent to a thermostat | `test_observe_only_sends_nothing` |

### After the wait: the Backup takeover choice

`backup_takeover` (`immediate` Right away, default / `if_needed` Only if too cold or hot / `never` Never, just notify) decides what the end of the wait does; `backup_takeover_margin_f` (default 4 °F, 1-10 °F) is the Only if too cold or hot margin. The policies apply only after the wait (the wait stays strict). While O is held after the wait, `sources.async_hold_check` (on every state change of either thermostat, every indoor reading through `_async_run_temp_reactive_checks`, and every update) lets it run once the room passes its release limit (`source_router.RELEASE_LIMITS`, one row per hold reason; a reason with no row of its own uses the safety limits) and no allowed source is available and able to do the job:

| Job | Only if too cold or hot releases when | Never releases when |
|---|---|---|
| heat | room < max(heat threshold in force - margin, lowest safe temperature in force) | room < lowest safe temperature in force |
| cool | room > min(cool threshold in force + margin, highest safe temperature in force) | room > highest safe temperature in force |
| off / fan only / dry | never | never |

The threshold in force is `active_thresholds_for` (the Heat / Cool Threshold sensors' numbers: sleep, away, vacation, time-of-use and the fire hold included). The safe temperatures in force are `safety_limits` (blank: the Vacation temperatures in force, owner decision). The room temperature is the zone's indoor reading, else an available thermostat's `current_temperature`; with neither, O stays held and Status says the room cannot be read. A release is latched: O keeps the job until U is back.

| Situation | What happens | Tests |
|---|---|---|
| Right away, wait over | O takes over (`notify.heat_source_takeover`); Activity `heat_source_hold` released (`wait_over`) | `tests/test_backup_takeover_policies_1983.py::test_right_away_also_says_when_the_daikin_has_its_job_back` |
| Right away, during the wait | Status: "U not responding — O takes over at {time}"; Next Automation: "O takes over heating and cooling" at the wait's deadline | `tests/test_backup_takeover_policies_1983.py::test_right_away_shows_when_the_boiler_takes_over` |
| Only if too cold or hot / Never, wait over | O stays held; `notify.heat_source_held` once ("stays off unless the room goes below X"); Activity held; Status `heat_source_held` | `tests/test_backup_takeover_policies_1983.py::test_only_if_too_cold_holds_the_boiler_until_the_room_passes_the_margin_then_latches` |
| Only if too cold or hot, room past the margin | O takes over at the carried target; `notify.heat_source_takeover_limit` with the room temperature; Activity released (`room_low` / `room_high`) | same; `tests/test_backup_takeover_policies_1983.py::test_the_margin_follows_the_setting` |
| Never, room past the safe temperature (set, or the Vacation fallback) | O takes over; Activity released (`safety_low` / `safety_high`) | `tests/test_backup_takeover_policies_1983.py::test_never_with_a_lowest_safe_temperature`, `tests/test_backup_takeover_policies_1983.py::test_never_starts_the_boiler_only_below_the_vacation_temperature_when_no_safe_temperature_is_set` |
| Room past the safe temperature during the wait | Nothing until the wait is over (strict), then O takes over at once | `tests/test_backup_takeover_policies_1983.py::test_the_wait_stays_strict_below_the_safety_limit` |
| Room recovers after a release | O keeps the job until U is back | `tests/test_backup_takeover_policies_1983.py::test_only_if_too_cold_holds_the_boiler_until_the_room_passes_the_margin_then_latches` |
| U back, O never took over | U takes the job back at once; Activity back; `notify.heat_source_back` | `tests/test_source_switch_back_1983.py::test_no_wait_when_the_boiler_never_took_over` |
| Job Off (door/window pause, whole-house fan, Off day) | No release, whatever the room | `tests/test_backup_takeover_policies_1983.py::test_an_off_job_never_starts_the_boiler` |
| Room cannot be read | O stays held; Status `heat_source_held_blind` | `tests/test_backup_takeover_policies_1983.py::test_a_room_that_cannot_be_read_keeps_the_boiler_off_and_status_says_so` |
| Choice changed to Right away after the wait | O takes over at once (`setting`) | `tests/test_backup_takeover_policies_1983.py::test_changing_never_to_right_away_after_the_wait_lets_the_boiler_take_over_now` |
| Stricter choice after a takeover | O keeps the job | `tests/test_backup_takeover_policies_1983.py::test_a_stricter_choice_never_stops_a_boiler_that_took_over` |
| Outage shorter than the wait | Log line only: no notice, no Activity row | `tests/test_backup_takeover_policies_1983.py::test_a_blip_leaves_no_activity_row_and_no_notice` |
| Another hold reason (#1985's later) past a safety limit | The source is lifted (runs despite its hold) until a missing allowed source is back; Activity lifted | `tests/test_backup_takeover_policies_1983.py::test_another_hold_reason_is_lifted_past_the_safety_limit_until_the_missing_source_is_back` |

### Switching back: the wait and the notice

`switch_back_delay_seconds` (default 600 s, 0-3600 s; `source_switch_back.SwitchBack`): once O has taken over, U must respond without a break that long before it gets the job back. While it waits, U is held in the router (`SourceHold(U, "switch_back", modes=O's hvac_modes)`), set in the same synchronous step as U's return. A wait starts only when O leads, U comes first in the selection, the selection is not Both, O may still run and U would lead without the hold.

| Situation | What happens | Tests |
|---|---|---|
| U back, O has the job | O keeps it; commands go to O; after the wait U takes the job, O is turned off once, `notify.heat_source_back` once and Activity back, whatever the Backup takeover choice | `tests/test_source_switch_back_1983.py::test_the_boiler_keeps_heating_until_the_daikin_has_answered_for_ten_minutes` |
| U comes back already running | U turned off once while O has the job | `tests/test_source_switch_back_1983.py::test_a_daikin_that_comes_back_heating_is_turned_off_while_the_boiler_has_the_job` |
| U drops during the wait | The wait ends, O keeps the job, no new notice; the next return starts a whole wait | `tests/test_source_switch_back_1983.py::test_a_drop_during_the_wait_starts_it_over_and_is_still_one_outage` |
| Setting 0 | U takes the job back at once, with the notice | `tests/test_source_switch_back_1983.py::test_zero_switches_back_at_once_with_the_notice` |
| O drops during the wait | U takes the job at once, with the notice | `tests/test_source_switch_back_1983.py::test_the_boiler_dropping_out_during_the_wait_hands_the_job_over_at_once` |
| Heat source changed during the wait | The choice applies at once; the notice only when U is part of it | `tests/test_source_switch_back_1983.py::test_picking_a_heat_source_ends_the_wait` |
| Both | No wait: U joins O | `tests/test_source_switch_back_1983.py::test_with_both_the_returned_daikin_joins_at_once` |
| A job O cannot do | U takes it at once | `tests/test_source_switch_back_1983.py::test_a_job_the_boiler_cannot_do_goes_to_the_returned_daikin_at_once` |
| U set to Off while nobody is home when the wait ends | O keeps the job, no notice | `tests/test_source_switch_back_1983.py::test_a_daikin_set_to_off_while_nobody_is_home_gets_no_job_and_no_notice` |
| Wait changed while it runs | Re-armed for the new wait minus the time already waited | `tests/test_source_switch_back_1983.py::test_a_changed_wait_counts_the_time_already_waited` |
| Next Automation during the wait | "U takes over heating and cooling" at the wait's end; Status is the normal line | `tests/test_source_switch_back_1983.py::test_next_automation_says_when_it_switches_back` |
| Restart or reload during the wait | The wait is not saved: the startup re-route gives U the job, no notice | `tests_ha/test_heat_sources_1546.py::test_a_restart_during_the_switch_back_wait_gives_the_boiler_its_job_back` |

## Fireplace (Issue #1545)

One `FireplaceSession` per zone (`fireplace.py`, pure; the live side is the zone part `fireplace_live.FireplaceLive`, `coordinator.fireplace`, its step `_step()`), driven by the user's signal (`fireplace_entity`: `switch` / `input_boolean` / `binary_sensor`; `signal_reading()` maps `on` / `off`, anything else is unreadable). Persisted under the additive state key `fireplace` (an older file without it reads as no fire); restored before setup and pushed to the engine (`set_fireplace_state(lock, circulating)`), then the live signal is read 1 s after setup and on every signal / room-sensor change and the 5-minute thermal tick. Climate Advisor never turns a fireplace on and never regulates it.

**Lockout (`active`).** On while the signal reads on. An unreadable signal keeps the last answer (the lockout stays on); after `SIGNAL_LOST_NOTIFY_S` (300 s) the household is notified once.

**Hold (a per-zone option since Issue #1892, default off).** `AutomationEngine.fireplace_burning_with_someone_home()` = lockout and occupancy not away/vacation; `fireplace_hold_active()` = that and `fireplace_heat_hold_enabled()` (the zone's `fireplace_heat_hold`, read live from the shared config; only a stored `True` is on, so every zone from before the option, which has no key, is off). `_fireplace_band(band, c)` replaces the band at both the decision band (`_resolved_comfort_band`) and the single write choke point (`_apply_comfort_band`) whenever the fire burns with someone home. Option on (the #1545 hold): floor = min(Away floor, band floor), ceiling = max(Away ceiling, band ceiling), active edge `floor`, context `away`, reason `reason_fireplace_hold`. Option off: the band's own floor, active edge, reason and context, ceiling = max(Away ceiling, band ceiling) (cooling waits; the band is returned unchanged when its ceiling is already at or above the Away ceiling). The Away band is `resolve_active_band(c, config, occupancy_mode=away)` (`setback_heat` / `setback_cool` with no classification). Written through the normal thermostat command path. The heating cap (`_fireplace_heat_cap_f`, every source, #1546) and the takeover target (`_fireplace_hold_target_f`) read `fireplace_hold_active()`, so they apply only with the option on. Time-of-use banks are not run while the fire burns, whatever the option (`_zone_bank_allowed` False: the fire is warming the house, so a pre-heat bank is not spent on it). Away/vacation: the band and the hold end and the setback applies; the cooling and fan lockouts stay.

**The heat-hold option (Issue #1892).** `fireplace_heat_hold` is in `LIVE_SETTING_KEYS`: a save of only this key raises no reload notice, and the entry's update listener calls `coordinator.fireplace.apply_heat_hold`, which updates `config` and, while a fire burns, re-plans at once (`FireplaceLive._reapply`, the same band write as the fire starting or ending) and refreshes the surfaces; with no fire nothing is written until the next fire. Owner decision 2026-12-11: default off, existing zones included.

| Fire | Occupancy | Option | Heating floor | Cooling | Whole-house fan / CA fans | Hold shown (Status, Next Action, briefing, chart, `current_hold_payload`, AI, ceiling notice) | Remote-offset gate | Test |
|---|---|---|---|---|---|---|---|---|
| burning | home / guest | off (default) | normal comfort floor | waits (ceiling widened, cool family locked) | off / refused | no | not closed by the fire | `test_option_off_mid_fire_*` (tests/test_fireplace_heat_hold_option_1892.py), real HA `tests_ha/test_fireplace_heat_hold_option_1892.py` |
| burning | home / guest | on | Away floor (or a lower band floor) | waits | off / refused | yes | closed (`fireplace`) | `test_option_on_mid_fire_*`, tests/test_fireplace_1545.py |
| burning | away / vacation | either | Away / vacation band (no fire band) | locked | off / refused | no ("nobody home") | as for away | `test_nobody_home_the_away_band_applies_either_way` |
| out | any | either | normal | normal | normal | no | normal | `test_switching_it_with_no_fire_writes_nothing_now` |
| burning, switched | home | off -> on / on -> off | re-planned at once (Away floor / comfort floor) | waits | off / refused | follows | follows | `test_switching_it_on_mid_fire_*`, `test_switching_it_off_mid_fire_*`, real HA |

**Remote-sensor loop (#1838 / #1194).** The fire hold (option on, Issue #1892) closes the remote-offset gate (`_remote_offset_gate_and_reason` reason `fireplace`, checked right after the occupant's own change): no offset is added to the held setpoint, so a remote main sensor (or the bedroom sensor) never lifts the hold above the Away temperature. The fire is why the house reads as it does, and the hold is a ceiling. With the option off the fire does not close the gate: heating follows the comfort range, so the house's comfort reading (a remote main sensor or the bedroom sensor) drives it as usual (decision recorded in #1892).

**Cooling.** The zone capability resolver gets `fireplace_cool_locked`: the cool family is unavailable with reason `fireplace`, policy-locked, **no safety release**. `service_from` keeps a fireplace-locked family *served* (plans, briefings and promises still count on it: a fire is temporary) and excused from judging.

**Fans.** `fan_owner.activate` refuses every Climate Advisor fan start while the lockout is on (`fan_owner.fan_start_runtime_refusal` = `fireplace on`). When the fire is lit, a Climate Advisor fan session (nat-vent, economizer, fan cycle) is ended (`fan_owner.stop_for_fireplace`).

**The whole-house fan is always off while a fire burns** (owner ruling 2026-11-13; a safety rule with no setting). The WHF safety enforcer has a rule ahead of the sealed-house rule: `decide_whf_safety` with `fireplace_on` returns `STOP_FIREPLACE` for a running whole-house fan (after the same 10 s settle as rule 1), whoever started it. It is asked when the fire is lit (`fan_owner.stop_for_fireplace`), on every occupant WHF press during the fire (`fan_owner.handle_fan_manual_override`), and on the 15 s tick. The stop ends the occupant's override and its grace (no manual grace is held), notifies on every distinct stop (`notify.whf_stopped_fireplace`; a verify retry of the same stop is not a new one), and gives the thermostat back through the gated release once the fan reads off (the occupant's press had suppressed the hold's heating). Observe-only sends nothing. The occupant's own thermostat blower is not affected.

**Blower circulation** (needs `fireplace_blower_circulation` on (default), `fireplace_room_sensor` and `heating_system` = forced air; any fan mode, never the whole-house fan; no room sensor, no circulation). Gap = fire room − main sensor (the always-primary reading). On at gap ≥ `CIRC_START_GAP_F` (3.0 °F), off at gap ≤ `CIRC_STOP_GAP_F` (1.0 °F), at least `CIRC_MIN_DWELL_S` (600 s) between changes; an unknown gap keeps the blower as it is (a dropout or a restart). Sent as `climate.set_fan_mode` (`resolve_fan_mode_command` on / off, stamped as Climate Advisor's own command); refused when the thermostat offers no on and off value or in observe-only (retried every 30 min). If the live blower differs from Climate Advisor's state 4 minutes (`ECHO_S`) or more after its last command, and the blower was read running since a start (a cloud thermostat shows the change late), the occupant has taken it: `blower_declined` until the fire ends (an unavailable thermostat is not a change). Off with the fire. Every off is owed (`blower_off_pending`, stored) until it has settled, by the rules shared with blower balancing (`blower_handoff.py`, [rooms-spec](rooms-spec.md)): looked at on every step, on the tick and when the thermostat's state changes; sent when it could not be sent yet (the thermostat not loaded, no usable fan mode, observe-only), and sent again up to 3 times while the fan still reads on; then given up with a WARNING and `fireplace_circulation_stopped` (`why` `off_unconfirmed`). Removing the signal in Settings while circulating keeps that pending off (`FireplaceLive._reset`).

**The blower option (Issue #1882).** `fireplace_blower_circulation` (default on; an entry without it circulates) gates only the circulation: `FireplaceLive._circulation_possible()` is False while it is off, so `_blower_step` never starts the blower and stops Climate Advisor's own (`blower_on`) on the next step; a blower that is not Climate Advisor's (`blower_on` False, e.g. `blower_declined`) gets no command. The lockout, `STOP_FIREPLACE`, the hold (and its own option, #1892), the fan refusal, the heat notices and the learning mask do not read it. It is in `LIVE_SETTING_KEYS`: a save of only this key raises no reload notice, and the entry's update listener calls `coordinator.fireplace.apply_blower_circulation`, which updates `config` and runs a fireplace step at once while a fire burns or a blower is Climate Advisor's (switched on mid-fire, circulation can start then, the 600 s dwell from the last change still applies; otherwise the 5-minute tick). A restore with the option off and a stored `blower_on` releases it: `blower_on` False and `blower_off_pending` True, so the engine never shows `running (fireplace)` and the off is sent by the first step. `coordinator.fireplace.status()` carries `blower_option`; the Settings tab shows the row only with a room sensor and a forced-air thermostat (`settings_row_applies`).

| Fire | Option | Room sensor + forced air | Blower | Whole-house fan | Test |
|---|---|---|---|---|---|
| burning | on (default) | yes | on at gap >= 3 °F, off at <= 1 °F, 600 s dwell | off / turned off | `test_the_blower_spreads_the_fires_heat_with_hysteresis` |
| burning | off | yes | never started by Climate Advisor | off / turned off | `test_option_off_*` (tests/test_fireplace_blower_option_1882.py) |
| burning | either | no | not run | off / turned off | `test_no_circulation_without_a_room_sensor_or_forced_air` |
| burning | off -> on | yes | may start at once or by the next tick (gap >= 3 °F, dwell) | off | `test_switching_it_on_mid_fire_*`, `test_switching_it_back_on_respects_the_blower_dwell` |
| burning | on -> off | yes | Climate Advisor's blower stopped; the occupant's left alone | off | `test_switching_it_off_mid_fire_*`; real HA `tests_ha/test_fireplace_blower_option_1882.py` |
| out | either | either | normal rules | normal rules | `test_switching_it_with_no_fire_changes_nothing_now` |
| restart mid-fire, option off | -- | yes | restored `blower_on` released, off sent | off | `test_restart_mid_fire_with_the_option_off_releases_the_restored_blower` |

Thresholds from the two-node simulation (`tools/sim_harness/fire_night.py`: the toy house plus the fire room as a second thermal node, coupling `k_couple` 0.42 /h, blower `k_blower` 3.0 /h, room volume ratio 0.35, a typical fire 5 °F/h; `python -m tools.sim_harness.fire_night sweep`). In the closed-loop evening against the real coordinator, an open-plan fire room closes the gap to 1 °F while the fire still burns: the blower stops and starts again when the gap reopens (pending scenario `fireplace_1545_evening_open_plan_blower_cycles`). In the plant-only sweep, with 3.0 / 1.0 / 600 s a typical, big or closed-room fire gives one blower start per evening and moves close to the most heat of any pair tried (typical fire: +1.64 °F in the hall); a small fire gives one 20-minute run; an open-plan room two runs (shortest on 15 min, off 103 min). A stop at 1.5 or 2.0 °F cycles more and moves less heat; a start at 2.0 °F cycles on small and open-plan fires; a start at 4.0 °F never runs the blower for a small fire.

**Comfort promise.** Readings carry `fireplace_hold` (`fireplace_hold_active()`, so only with the option on); P7 (comfort kept) excuses the hold the way it excuses Away. Option off: the floor is judged as usual (heating runs normally) and the ceiling side is excused because the cool family is fireplace-locked (`serves_cool` False).

**Learning mask.** `learning_pause.exclusion()` adds reason `fireplace` (not fit-blocking, like `recal`) while the fire burns and during its tail: with a room sensor until the room is within `TAIL_CONVERGED_F` (1.0 °F) of the main sensor (cap `TAIL_MAX_S`, 6 h); without one, `TAIL_FIXED_S` (4 h). The fixed tail is the simulated time for the fire room to come back within 1 °F with no blower: after a 4 h fire, small 1.8 h, typical 3.2 h, big 4.0 h, closed room 3.9 h, open plan 0.7 h; a 2 h typical fire 2.8 h, a 6 h big fire 4.1 h (`fire_night tail`). Learning windows open when the fire is lit are closed (`_learning_close_windows`) and a marked chart row is written.

**Heat notices** (type `fireplace_heat`, Issue #1897; sent only while the `fireplace` switches are on too, `NOTIFICATION_PARENTS`; sent in observe-only too). Reading: the fire room sensor, else the main sensor. Ceiling: the zone's own band without the fire (`resolve_active_band` at the real occupancy). Notices: at the ceiling; at ceiling + `ALERT_MARGIN_F` (3 °F; °C zones 1.5 °C) — a jump straight past it is one notice; then at most every `RISE_NOTIFY_INTERVAL_S` (1 h) while it is `RISE_STEP_F` (0.5 °F) above the last notice; a reading 1 °F below the ceiling starts the sequence over, but the ceiling notice waits 1 h after any room notice and the margin notice 1 h after the last margin one, so a room hovering at the ceiling is not announced at every crossing (#1897). From the extreme threshold on, only the extreme alert speaks. The ceiling notice adds "Heating stays at the Away temperature while the fire burns" only while the hold is in force (`hold` = `fireplace_hold_active()`, Issue #1892); the signal-lost notice names the Away temperature only with the option on (`locked` `yes`; option off `burning`). Extreme: `EXTREME_F` 85 °F (°C zones 29.5 °C), once per fire, then again only when the reading is `EXTREME_STEP_F` (5 °F; °C zones 3 °C) above the one last said and `EXTREME_REPEAT_S` (30 min) has passed. A dip does not start it over (before #1897, a 1 °F dip did, and a stove's wobbling reading sent up to 107 alerts in a five-hour fire). A signal off for less than `NEW_FIRE_GAP_S` (1 h) is the same fire: what was said still counts.

**A room sensor on the stove (Issue #1897).** A fire room sensor that reads `STOVE_SENSOR_F` (120 °F, 49 °C) is on the stove or its pipe, not in the room. `FireplaceSession.stove_sensor` keeps its entity id (across fires and restarts) and the occupant is told once (`notify.fireplace_stove_sensor`, type `fireplace`). The heat notices then read the fireplace room's own sensor (Rooms) when it has another one below 120 °F, else the main sensor, and start over. Everything else keeps using the sensor: the blower runs while it is `CIRC_START_GAP_F` above the main sensor. It is forgotten when another sensor is chosen, or after a fire of at least `STOVE_SENSOR_CLEAR_S` (1 h) whose readings all stayed below 120 °F. `FireplaceLive._heat_notice_room()` is the one rule for which sensor the heat notices read; `coordinator.fireplace.status()` uses it too, for `room_sensor_on_stove`, `heat_alerts_read` (`room` / `main`) and `room`, which is never the stove's reading (Issue #2072). With no fire burning nothing is remembered, but a sensor that reads 120 °F or more at that moment counts as on the stove too.

**Turning it off** (HA-BOUNDARY-EXCEPTIONS; zones that share one signal send one turn-off and one notice, `fireplace_live._TURN_OFF_KEY`, 10 min): an `input_boolean` signal on for `MANUAL_AUTO_OFF_S` (6 h) is turned off once per fire; when everyone leaves (the confirmed occupancy change to away/vacation) a `switch` / `input_boolean` that reads on is turned off when `fireplace_off_when_away` is on (default). Each is notified; observe-only sends nothing and says the fireplace is still on. The signal-lost notice is shared the same way (one notice per lost signal, `FireplaceLive._claim_shared`). Every elapsed time here (the 6 h rule, the blower dwell, signal lost, the learning tail, the notice spacing) is real time across a DST change (`time_utils.seconds_since`, Issue #1244). In observe-only a pending blower-off logs its "[DRY RUN]" line once, not on every retry.

**Surfaces** (all read `fireplace_hold_active()`, so none shows a hold with the option off, Issue #1892). `CurrentHold.fireplace`; `hold_sentence_msg` gives the one sentence (`status.hold.fireplace`) used by Status (`fireplace_hold`), Next Action, the briefing and the thresholds quote; `current_hold_payload` kind `fireplace`; the chart draws the current hour as the hold (`FireplaceLive.chart_band`); the fan status `running (fireplace)`; `/status` `fireplace` (`coordinator.fireplace.status()`; `held` and `room` in the display unit named by `unit`; `heat_hold_option` and `home`, #1892); the AI configuration context line (option off with someone home: "heating follows the comfort range"); Activity events (`fireplace_on` carries `home`: someone home with no hold reads "heating follows your comfort range"; an older event without it reads as before) `fireplace_on` / `fireplace_off` / `fireplace_turned_off` / `fireplace_circulation_started` / `_stopped` / `_released`.

## Next Action and Next Automation read the operation timeline (Issue #1230 R3b)

**Next Action:** the window advice is the timeline's window step for today (`timeline_surfaces.card_user_step` / `window_card_text`); the occupancy, direction-rule (#1276), windows-physically-open, cold/hot-day guards are applied on top with the live reading, and no branch may invite a window the timeline does not hold. The live direction veto is a property of the plan step (`apply_direction_veto`: the running period's open step becomes `held`, worded as the card, on every surface; the briefing row reads `Closed for now - ...`), and with outdoor air that would help a house above its ceiling but no window step the card says "Opening windows would help now - ... Climate Advisor didn't plan a window period today, so this one is your call." **Next Automation:** the card is the earliest automation-executed timeline step ahead (`next_automation_candidates`): briefing send, wake/bedtime band, pre-cool / TOU, the ceiling-guard AC start (`ceiling_guard`, from the nat-vent plan's `ceiling_breach_time`) and the nat-vent start prediction (`window_advice.predict_nat_vent_start`, the extracted #528/#1142 scan, carried into the timeline as `natvent_start.predicted`). Window steps never appear (CA has no window actuator, #849); the ontology test scans `NEXT_AUTOMATION_LABELS`. An empty house gets no wake/bedtime candidates (the engine does not write them). Not timeline steps but candidates too: the end of a time-of-use bank (#1404), a thermostat takeover (#1983) and the end of the Delay After Leaving (#2119, `AwayOffLive.coming()`). Full table, decisions D1-D4 and the degraded path: [Operation Timeline Spec](operation-timeline-spec.md#authoritative-surfaces-r3b).
