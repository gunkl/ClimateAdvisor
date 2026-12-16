<!-- Nav: ← [Architecture Reference](02-ARCHITECTURE-REFERENCE.md) | → api.py | ↔ [AI Integration](ai-integration.md) -->

# REST API — Architecture Brief (Tier 2)

## Anchors

| Question | Short answer | → Full answer |
|---|---|---|
| What does api.py own and what does it explicitly not own? | It owns the HTTP view layer — routing, auth enforcement, input validation, and response serialisation. It does NOT own business logic; every action delegates to the coordinator or automation engine. | [Scope](#scope) |
| How does authentication work and are there any unauthenticated endpoints? | All 27 views (25 in `api.py` `API_VIEWS`, including `ai_limits` since Issue #1336, `zones` in `api.py` `ZONELESS_VIEWS`, plus `settings_extra` in `dashboard_api.py` `DASHBOARD_VIEWS`) set `requires_auth = True`. A HA long-lived access token is required for every endpoint; no unauthenticated endpoints exist. | [Authentication](#authentication) |
| Which config values are ever redacted and why? | One field is redacted: `notify_service` (hard-coded name check); it returns `"configured"` or `"not set"` — never the raw value. The `"sensitive": True` metadata flag is still honoured, but no field carries it since `ai_api_key` was removed (0.9.101). (`github_token` is not in `CONFIG_METADATA`, so it never appears in this view at all; diagnostics redacts it separately, Issue #1062.) | [Sensitive Field Redaction](#sensitive-field-redaction) |
| What HTTP status codes does the API return and when? | 400 bad input, 403 feature disabled, 429 rate limit, 500 investigation failure, 503 coordinator/AI unavailable. Out-of-range numerics are silently clamped, not rejected. | [Error Handling](#error-handling) |
| What does `GET /api/climate_advisor/ai_limits` return, and when is it called (Issue #1336)? | The chosen AI provider's readable limits against the requirements: `{entity_id, integration, readable, checks: [{kind, setting, value, required, ok}], ok}`. `ok` is false only when a readable check fails; unreadable = `readable: false`, `checks: []`. The dashboard calls it before every investigation and warns (never blocks). | [GET ai_limits](#get-apiclimate_advisorai_limits-issue-1336) |
| What did Issue #1336 add to the `ai_investigate` stream? | `key` (+ `params`) on every status event, `error_code` on error events, `cut_short` / `cut_short_code` on the done event; the non-streaming JSON result gets the same three. The protocol is otherwise unchanged. | [AI investigate stream fields](#ai-investigate-stream-fields-issue-1336) |
| Why does every zone show the same `ai_status`? | AI settings are install-wide and one client serves every zone (Issue #1336), so `ai_status?zone=<any>` returns the same shared status: counters, circuit breaker and recent requests across all zones. Expected, not a zone-scoping bug. | [Endpoints](#get-endpoints) |
| How does api.py read coordinator state and why does it sometimes bypass the coordinator cache? | Primary reads use `coordinator.data.get(...)` with safe defaults. Live HVAC state is read via `hass.states.get(climate_entity_id)` to guarantee freshness past the 30-minute update cycle. | [Coordinator Access Pattern](#coordinator-access-pattern) |
| What security guardrails prevent sensitive data from leaking through the config or AI status endpoints? | `ClimateAdvisorConfigView` applies the two-case redaction rule. `ClimateAdvisorAIStatusView` returns only the client's status counters (the client holds no key). Suggestion accept writes no config at all (Issue #1652); unknown keys are rejected. | [Security Notes](#security-notes) |
| How does a caller know an `event_log`/`activity_record` response doesn't cover the full requested window? | Both endpoints return `is_truncated` (bool) and `oldest_available` (ISO timestamp or null) alongside their normal payload, computed by comparing the oldest stored event against the requested window's cutoff. | [Event Log Truncation Signal](#event-log-truncation-signal) |
| What is `hvac_control_issues` in the status response? | A list of `{issue, detail}` entries (same shape as `invariant_violations`) present only while the thermostat is not following Climate Advisor: `mode_not_obeyed` (requested mode vs live mode, minutes), `command_failing` (last attempted mode, minutes; since Issue #1121 shown only once the failure episode is at least `HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN` = 5 min old, and hidden — like `mode_not_obeyed` — while the user owns the thermostat (manual override or its pending confirmation) or the thermostat already reports the failed mode) or, since Issue #1050, `output_stall` (house outside the comfort band for hours with no heating/cooling running; diagnostic text in the user's unit; hidden while a `mode_not_obeyed` entry is open). Empty list when fine; Status-tab only (Issues #1049, #1050). | [Endpoints](#endpoints) |
| What does `GET /api/climate_advisor/prediction_accuracy` return and where does its data come from? | Prediction engine v4's archived predictions scored against what the room then read, beside v3 and a "no change" baseline, for the "Prediction accuracy (preview)" page. Live v4 archive first, the published backtest file for older history; the DP-8 "How each model has scored" rows are computed live over the last 30 days (Issue #1492); read-only, information only (the rows switch nothing), no decision reads it. | [Prediction accuracy endpoint](#get-apiclimate_advisorprediction_accuracy-issue-1230-r1) |
| How does a request choose a zone, and what happens without one? | Every view takes `?zone=<entry_id>` (`?entry_id=` is the same thing; both naming different zones -> 400). With several zones and none given: `status` returns the zone list, POST actions and `prediction_accuracy`/`timeline`/`night_strategy`/`rooms` refuse with 400, other GETs answer for the first zone and raise the "Ambiguous zone selection" Repairs card (Issue #1418; an ignored card stays ignored until a week passes without such a request, Issue #1880). `GET /zones` lists the zones and names none by design: it never raises the card, and it is what the dashboards ask (Issue #1454). | [Choosing a zone](#choosing-a-zone-zone) |
| What does `chart_data.capabilities` say, and where does each flag come from (Issue #1459)? | Always present: seven booleans (`v4_running`, `outdoor_sensor`, `fan`, `door_sensors`, `occupancy`, `humidity_indoor`, `humidity_outdoor`) from the same config keys / helpers production uses; the chart key locks a control only when its flag is false; a failed check reads true. Display only. | [Chart capabilities](#chart-capabilities-issue-1459) |
| Where does the v4 model show up for debugging? | `GET /api/climate_advisor/engines` carries a `v4` key and `get_debug_state()` (`automation_state` endpoint) a `v4_model` key: confidence, fit time, span, training MAE, last fit/cycle, archive slot counts. | [Engines and debug keys](#engines-and-debug-keys-for-v4) |
| How do status text and error messages reach a viewer in their own language (Issue #1341)? | Every prose field keeps its name and is rendered in the backend language (`hass.config.language`); a sibling `<field>_msg` is the same message as `{key, params}` (catalog `status` / `errors`, typed params: temperatures as internal °F + unit, times as ISO, durations in seconds) for the dashboard to render in the viewer's language. `automation_status` also carries `status_code`; `next_action`, `next_automation_action`, the three fan fields and `contact_status` carry `<field>_code`. Prose errors gain `error_code` + `error_msg`; code-valued errors keep `error` as the code and gain `error_code`, `error_msg`, `error_text`. | [Message siblings and codes](#message-siblings-and-codes-issue-1341) |

## Scope

**Owns:**
- HTTP view registration for the 25 `API_VIEWS` Climate Advisor REST endpoints (`ai_limits` added by Issue #1336) (`__init__.py` registers `(*API_VIEWS, *DASHBOARD_VIEWS, *ZONELESS_VIEWS)` once, domain-wide; `dashboard_api.py` adds the 26th, `settings_extra`; `ZONELESS_VIEWS` the 27th, `zones`, Issue #1454)
- Auth enforcement (`requires_auth = True` on every view)
- Input validation and HTTP error responses (400, 403, 429, 500, 503)
- Response serialisation: field selection, display transforms, sensitive-field redaction
- Routing of POST actions to the correct coordinator method or automation engine call

**Explicitly does NOT own:**
- Business logic — all actions delegate to `coordinator.py` or `automation.py`
- Thermal model, learning, classification — owned by `learning.py`, `classifier.py`
- AI execution — delegated to `coordinator.ai_skills.async_execute(...)` (`ai_skills.py`)
- Chart data computation — delegated to `coordinator.get_chart_data()` (`coordinator.py`)
- Debug state assembly — delegated to `coordinator.get_debug_state()` (`coordinator.py`)

## Authentication

All 27 view classes set `requires_auth = True`. HA handles token validation before the view handler is invoked. No endpoint is reachable without a valid HA long-lived access token. There is no per-endpoint permission model beyond HA authentication.

## Choosing a zone (`zone`)

Each view answers for one zone (one config entry). Name it with the query parameter **`zone=<entry_id>`**. `entry_id=<entry_id>` is accepted as a synonym on every view; this is what the dashboards send. `GET /api/climate_advisor/zones` lists the loaded zones (`{zones: [{entry_id, title}], zone_count, version}`, config-entry order; `[]` while no zone is loaded, i.e. Climate Advisor is still starting). It names no zone by design, reads nothing of any zone and **never raises the Repairs card** (Issue #1454); it is the only such view (`ZONELESS_VIEWS`). `GET /api/climate_advisor/status` with no zone also lists the zones (`{zone_selection_required: true, zones: [{entry_id, title}], zone_count}`) when there are several, but raises the card. All parameter handling goes through `api._zone_param()` and `_resolve_request_zone()` → `zone_registry.resolve_zone()`.

| Request | One zone loaded | Several zones loaded |
|---|---|---|
| `zone` (or `entry_id`) names a loaded zone | that zone | that zone |
| names a zone that is not loaded | 503 `{"error": "Climate Advisor not loaded"}` | same (the dashboards then re-read `/zones`: an unlisted zone is re-picked from the list and retried at once, a listed one, or an empty list, is retried with the same zone after 2 s, 5 s, 10 s; Issue #1454) |
| `zone` and `entry_id` both given, different | 400 (refused, nothing done) | 400 (refused, nothing done) |
| no zone, `GET /status` | the zone's status | the zone list (no guess); Repairs card raised |
| no zone, POST action | the only zone | 400 `{message, zone_selection_required: true, zones, zone_count}`, nothing changed; Repairs card raised |
| no zone, `prediction_accuracy` / `timeline` / `night_strategy` / `rooms` | the only zone | 400, same body; Repairs card raised |
| no zone, any other GET | the only zone | **the first zone's data** (config-entry order), a WARNING naming the request and the zone used, and the `zone_resolution_ambiguous` Repairs card |

The Repairs card ("Ambiguous zone selection") names the request (method and path; the caller's address is not logged or shown, Issue #1772) and whether it was answered with a named zone's data or refused. It tells the owner to add `?zone=<entry_id>`. It is raised on **every** request that names no zone, on every endpoint (`status` included) and from every caller: dashboards, tools, scripts and agents. Each raise updates the card to the latest such request. That is the owner's rule; only the WARNING log line is throttled, to once per distinct request, to protect the AI Investigator's log buffer. Since Issue #1880 (Home Assistant's Repairs pattern) a card the owner ignored stays ignored while such requests keep coming (it is still refreshed); it is deleted once no request has named no zone for 7 days (`ZONE_AMBIGUOUS_QUIET_DAYS`) or the install is down to one zone, and the next such request shows a new card. A restart or a reload no longer clears it. **The dashboard never sends an unscoped request (Issue #1454).** Before, a first visit (no stored zone) raised the card with its `status` bootstrap, and a status 503 while Home Assistant restarted was retried with no zone, so an open dashboard raised it after every restart (seen live on 0.9.10, "GET /api/climate_advisor/status ... answered with the list of zones only" four minutes after a restart). Now the dashboard (`nd_core.js` `request()`/`ND.scopedPath()`, every `nd_*.js` and `chart_v2.js` call goes through it) and `prediction_accuracy.html` get the zone list from `GET /zones`, pick the stored zone if listed, else the first (a single-zone install names its only zone too), and send nothing while no zone is loaded. A failed status call (503, 404 before the views are registered, network error) re-reads `/zones` and retries the same zone after 2 s, 5 s and 10 s, then shows "Climate Advisor is starting"; the minute poll keeps trying and the first success reloads the rest of the page. Tests: `tests/ui/scoped-requests-1454.spec.js`, `tests/test_api_zones_1454.py`, `tests_ha/test_zones_1454.py`. **Before Issue #1418** the 18 views behind `_get_coordinator()` read only `entry_id`, so `chart_data?zone=<id>` silently answered for the first zone. The repo tools (`thermal_health.py`, `learning_db.py`'s live section, `simulation_loop.py`, `build_historical_scenario.py`) also sent no zone. They now take `--entry-id`, send it as `zone`, and stop with the zone list when several zones are loaded and none is given.

## Endpoints

### GET Endpoints

| URL | Purpose | Key response fields |
|---|---|---|
| `/api/climate_advisor/zones` | The loaded zones (Issue #1454, read-only, names no zone and never raises the Repairs card) | `zones` `[{entry_id, title}]` (config-entry order), `zone_count`, `version`; `[]` while no zone is loaded |
| `/api/climate_advisor/status` | Current system snapshot | `day_type`, `trend_direction`, `trend_magnitude`, `hvac_mode`, `hvac_action`, `indoor_temp`, `outdoor_temp`, `unit`, `automation_status`, `occupancy_mode`, `fan_status`, `contact_status`, `manual_override_active`, `next_action`, `compliance_score`, `invariant_violations`, `hvac_control_issues`, `current_hold` (Issue #1404: the time-of-use bank holding the house now, `null` otherwise: `kind` `tou_bank`, `mode`, `target`, `ends` ISO, `heat`/`cool` of the hold (= `ca_target_heat`/`ca_target_cool`), `schedule_heat`/`schedule_cool`, `after_heat`/`after_cool`, `text` the sentence every surface quotes, `after_text`; display unit), `remote_offset` (Issue #1194 d: the remote-sensor outer loop's state, comfort target vs commanded setpoint, signed offset and the Status sentence; `null` without a remote sensor; fields in [08 Computation Reference](08-COMPUTATION-REFERENCE.md#remote-sensor-outer-loop-on-the-thermostat-setpoint-issue-1194-increment-a)), `indoor_sensors_now` / `indoor_sensors_meta` / `indoor_sensors_now_at` / `weather_service_now` (Issue #1870: each indoor sensor's reading now, `{entity_id: temp or null}` in the display unit under the chart rows' rules; the sensors as the chart names them `[{id, name, role, role_code, role_msg, primary}]`; the read time, ISO; the weather service's forecast for this hour, display unit or `null`. The Status cards show these and fall back to the chart's last point only for a sensor that reads `null`), `blower_test` (Issue #1587 step 4: `{until}` ISO while a blower balancing test runs the blower, else `null`), `blower_balancing` (Issue #1587 step 5: `{since, until}` ISO while a blower balancing run runs the blower at home, else `null`) |
| `/api/climate_advisor/briefing` | Today's daily briefing text | `briefing`, `briefing_msg`, `briefing_sent_today`, `verbosity`. `?verbosity=tldr_only` returns the short briefing (the push-notification text); `normal` (default) and `verbose` return the full one (#1577) |
| `/api/climate_advisor/chart_data` | Temperature forecast chart data | Delegated to `coordinator.get_chart_data()`. `before_ts` (ms) that is `nan`, infinite, negative or beyond year 3000 is 400 `{error_code: invalid_before_ts}` (Issue #1772; text that is not a number at all is still ignored). Response includes `target_band` time-series array, `historical_setpoint`, and `predicted_setpoint` arrays (Issue #151, #160). `predicted_activity[]` (`ts`, `hvac_mode`, `fan_active`, `windows_recommended`): since Issue #1436 `windows_recommended`/`fan_active` are the operation timeline's window periods / nat-vent sessions at each hour (the regime walk only without a timeline) and no chart strip is drawn from it; the faded strips read `timeline.strips`. Issue #1414 (additive, chart display only): `state_log` rows may carry `humidity` / `outdoor_humidity` (%) and `feelslike` / `outdoor_feelslike` (display unit); live views may carry `outdoor_humidity_forecast` / `outdoor_feelslike_forecast` (`[{ts, value}]`, future only, present only when the weather provider's hourly forecast has humidity), see [Chart Log Spec](chart-log-spec.md#humidity-and-feels-like-fields-issue-1414). |
| `/api/climate_advisor/automation_state` | Full automation engine debug state | Delegated to `coordinator.get_debug_state()` |
| `/api/climate_advisor/learning` | Learning engine summary | `today_record`, `yesterday_record`, `tomorrow_plan`, `suggestions`, `compliance`, `comfort_range_low`, `comfort_range_high`, `unit` **Language (Issue #1341):** each `suggestions` item is `{key, text, text_msg}`; `text` is rendered in Home Assistant's language (`i18n.hass_language(hass)`, `generate_suggestions(lang=...)`), `text_msg` is the `Msg.to_wire()` form (`{key, params}`) the dashboard re-renders in the viewer's language. `key` and `text` are unchanged. **Units (Issue #1049):** `tomorrow_plan.expected_high` / `expected_low` are converted at this boundary into the configured `unit` (via `temperature.display_temp()`, on a copy; `coordinator.tomorrow_plan` stays internal °F), matching `comfort_range_*`; the frontend appends the unit symbol and does no conversion. |
| `/api/climate_advisor/config` | Integration configuration | `settings` list of `{key, value, label, description, category[, unit][, time_unit][, effective]}` (`effective`, only on `primary_engine` / `shadow_engine`: the engine actually in force, from `prediction_engines.primary_id` / `shadow_id`, e.g. `v4` / `none` when the stored choice is unavailable for the heating system or equals the primary; `value` stays as stored) — sensitive values redacted; temperature settings carry `unit` (always the temperature symbol) and are converted to the user's unit (see [Config Display Transforms](#config-display-transforms)). Issue #1341: a time setting carries `time_unit` (`min` or `s`; the value is already in that unit) and never `unit`, so a client that appends `unit` to a value shows what it always did; each row also carries `label_msg` / `description_msg` and, for a value that is words, `value_msg` (the value as `Msg.to_wire()`): `configured` / `not set` / `N configured`, and the temperature-source rows (`indoor_temp_source`, `outdoor_temp_source`), whose message is `settings.temp_source.*` (label, entity and failure reason as typed `Code` / string params). An enum-like value (`primary_engine`, `fan_mode`, `temp_unit`, ...) stays its stored code in `value`; the dashboard words it from the catalog key `settings.enum.<key>.<value>` |
| `/api/climate_advisor/ai_status` | AI client health. **The same shared status in every zone** since Issue #1336 (one client per install): counters, circuit breaker and recent requests cover all zones | `status` (status, counters, circuit breaker, `ai_task_entity`, investigator limit), `recent_requests` (last 10: timestamp, skill, latency, success, error; no tokens or cost) |
| `/api/climate_advisor/ai_limits` | The chosen AI provider's limits against the requirements, for the pre-run warning (Issue #1336, read-only) | `entity_id`, `integration`, `readable`, `checks`, `ok` - see [below](#get-apiclimate_advisorai_limits-issue-1336) |
| `/api/climate_advisor/investigation_reports` | AI investigator report history | Direct return from `coordinator.get_investigation_report_history()` |
| `/api/climate_advisor/event_log` | Internal event log | `events`, `total`, `hours` — `hours` param silently clamped if out of range. `is_truncated`, `oldest_available` (Issue #432) — see [Event Log Truncation Signal](#event-log-truncation-signal) |
| `/api/climate_advisor/engines` | Prediction engine status | `get_engine_status()` of the learning engine plus `unit` and (Issue #1230 R1) `v4` - see [Engines and debug keys](#engines-and-debug-keys-for-v4) |
| `/api/climate_advisor/timeline` | The operation timeline: ordered steps (CA and occupant), predicted path, detail (Issue #1230 R3b, read-only) | contract dict + `unit` + `detail` + `current_hold` (Issue #1404, same shape as the status field; the plan list's "Now" row) + `strips` (Issue #1436: the chart's faded activity strips, `[{row, start, end, kind, step_id, step_ts, actor, text, text_short, confidence}]`, run bars add `run, window_start, window_end, minutes, placed`; `detail.runs[]` add `bursts` `[[iso, minutes], ...]`, see [Chart activity strips](operation-timeline-spec.md#chart-activity-strips-issue-1436)); `zone` required with several zones (400 otherwise) - see [Operation Timeline Spec](operation-timeline-spec.md) |
| `/api/climate_advisor/night_strategy` | Tonight's bedroom strategy for the "Tonight in the bedroom" card: ranked options with actions, headline, trade-offs (Issue #1230 R6, read-only, advice only) | `NightStrategy.to_dict()` with temperatures in the display unit (keys keep `_f`), `unit`, `headline`, `tradeoffs`, `source_model` ("v4") and `source_note` (the card is labelled "from v4"). `show_numbers` is false and every predicted figure `null` (path empty) only while the bedroom model is below medium confidence; there is no accuracy gate. `zone` required with several zones (400 otherwise); 503 `{error: night_strategy_not_ready, reason}` before a night is in view and planned (`no_night_in_view`, `no_model`, `no_forecast`, `cannot_plan`, `v4_off` when v4 is neither the prediction nor the comparison engine) - see [Night Strategy Spec](night-strategy-spec.md) |
| `/api/climate_advisor/rooms` | The dashboard's Rooms panel: each room's numbers and register advice (Issue #1353, read-only, advice only) | `{unit, window_days (7), min_hours (6), limit (1.5 °F or 0.8 °C, in `unit`), trend_start, trend_step_minutes (180), zone_hvac_action, heating_system (`forced_air` / `radiators` / `underfloor`, the zone's own setting: the panel words heating advice for a valve in the last two), rooms: [{id, name, state (`heat_needed` / `cool_needed` / `satisfied` / `unavailable`, the live room sensor, against the room's own target), temperature, target, in_use, minutes_outside_target, heating, cooling, trend, settings}]}`. Since 1.0.42 (Issue #1587 step 2): `target` is the room's own range `{low, high}` in `unit` (`null` while away or on vacation, or with no reading), `in_use` whether its In use signal says it is in use (`null` then too) and `minutes_outside_target` its minutes outside its own target today (`null` with no reading). `settings` (Issue #1587, read-only) is the room's stored Release 5 settings: `{target_offset (in `unit`, a difference), priority (`high` / `normal` / `low`), in_use_entity (or `null`: always in use), balance (bool), balance_entity (or `null`)}`. `blower_balance` (Issue #1587 step 4; `null` without rooms or a forced-air thermostat): `{learning: false}` with learning off, else `{learning: true, context (the situation now, `"<heating|cooling>|<closed|open>|<after_run|under_30|30_120|longer>"`, or `null`), verdict_now, verdicts: {<situation>: {verdict (`helps` / `no_help` / `unknown`), runs, mean_f (°F, average improvement, or `null`), vacation_only}}, trial (`{since, until, context}` while a test runs, else `null`), trials_today, runs_needed (5), runs (bool, Blower Balancing Runs), balancing (`{since, until, context}` while a balancing run runs, else `null`), would_help (bool, the Blower would help balance entity's state, or `null` when it does not apply)}` - see [Rooms spec, step 4](rooms-spec.md#step-4-blower-learning-as-built-in-1041) and [step 5](rooms-spec.md#step-5-blower-balancing-runs-as-built-in-1043). `steering` (Issue #1903, since 1.0.44; `null` for a zone with no steering room, or while its steering entities are not loaded): room steering now, the same snapshot the five steering entities show, `{active (bool), reason (why the rooms are not steering, `null` while they are: `automation_off`, `observe_only`, `thermostat_mode` (not set to heat or cool), a stand-down `occupant_change` / `override` / `away` / `door_window_pause` / `fan` / `window_open` / `debounce` / `fireplace` / `stand_down` (any other), `no_reading` (the rooms' readings are too old), `ending` (the last offset is being cleared), `bedroom_sensor` (the sleep window's bedroom sensor steers), `no_room_now`, `no_room_counts`, `starting`), loop_state (the step-1 loop's state while the rooms are its context, else `null`), group (`heating` / `cooling`: the group steering, or standing down the group of the loop's mode; `null` before it has one), comfort_target (the Normal comfort target), setpoint (comfort_target plus the offset the rooms hold), offset (signed difference: heat +, cool -; 0 when not steering), groups: {heating, cooling: {average (the group's combined value, each counted room's reading less its target offset; `null` with none), target (the band edge it is judged against), active_ids, used_ids}}, rooms: [{id, drives (`heat` / `cool` / `both`)}] (the steering rooms in list order; name, priority, in-use state and target offset are in `rooms`), history: {hours (24), start, end, points: [{ts, setpoint, push}]}}`. `history` comes from the chart log: `setpoint` is the row's `setpoint`, and since 1.0.46 `push` is the row's `steer_f`, the rooms' own steering offset then (0 while they held none; never the bedroom sensor's, a remote main sensor's or the humid-air lowering). `push` is `null` on a row written before 1.0.46 (unknown, a gap in the line); a row with no setpoint is left out. Temperatures in `unit`, `offset` and `push` are differences - see [Rooms spec](rooms-spec.md#rooms-card-steering-section-issue-1903). `heating` and `cooling` are `null` until the room was observed in that season, else `{hours, offset, advice}`: observed hours in the last 7 days, the mean offset from the main sensor while the system ran (room minus main), and `advice` = `learning` (under 6 h), `open_more`, `close_a_bit` or `balanced` (cooling reverses the advice). `trend` is the room's temperature in 3-hour means (`null` where nothing was read; `[]` with no reading). Temperatures and offsets are in `unit`. `zone` required with several zones (400 otherwise); 503 `not_loaded`; a zone with no rooms answers `rooms: []`. The chart log is walked in an executor job - see [Rooms spec](rooms-spec.md) |
| `/api/climate_advisor/prediction_accuracy` | v4 vs v3 vs "no change" prediction scoring (Issue #1230 R1, read-only) | `points`, `heat_runs`, `stats`, `model`, `gate`, `gate_summary` - see [below](#get-apiclimate_advisorprediction_accuracy-issue-1230-r1) |
| `/api/climate_advisor/settings_extra` | New-dashboard Settings extras (Issue #1230 R5, read-only; `dashboard_api.py`, registered with `DASHBOARD_VIEWS`) | changed-from-default map (defaults come only from `CONFIG_METADATA` `default`; `no_default` keys are never marked; covers every setting, including the optional `energy_rate`, `heat_power_kw`, `cool_power_kw`, which have no default), TOU schedules, `rooms` (Issue #1911: each stored room's settings resolved to the value in force, `dashboard_api.room_settings_entry`: name, sensor, drives/when/schedule times, target offset in the zone's unit as a delta, priority, in-use entity via `room_in_use_entity`, balance and balance entity; `[]` for a zone with no rooms), GitHub repo and token-set status (never the token), `reload_needed` from the Repairs issue |
| `/api/climate_advisor/activity_record` | Deterministic event timeline table (no AI required) | `table` (from `build_event_timeline_table()`), `hours`, `generated_at`, `is_truncated`, `oldest_available` (Issue #432) — see [Event Log Truncation Signal](#event-log-truncation-signal). **Structured rows (Issue #1341, additive):** `rows` (newest first, from `build_event_timeline_wire()`): `{time, ts, event, settings, source, indoor, outdoor, event_msg, settings_msg}` where `time` is the English day stamp `Sat 11-21 10:31` and `ts` the row's first-event instant (ISO with offset, `null` when unreadable) the dashboard formats in the viewer's language (Issue #1674), and `event`/`settings` are the English text the table shows and `event_msg`/`settings_msg` are the `Msg.to_wire()` form of that cell (`null` for a plain-text cell); plus the table-level notices `limited_msg` (set when the window held more events than the row limit), `no_events_msg` (set when the window is empty) and `whf_warning_msg` (command-only whole-house-fan banner), each `Msg.to_wire()` or `null`. `table` is unchanged. |

**Prediction engines (Issue #1230, additive):** `prediction_engines` = `{primary, shadow, engines: [{id, label, running, primary, shadow, usable, confidence}], primary_state: "ready"|"learning", fallback, fitting, text, control: {engine, source: "<id>"|"defaults", ready, text}}` (settings `primary_engine` default `v4`, `shadow_engine` default `none`; see [Prediction Engines Spec](prediction-engines-spec.md)); `schedule_estimate` (`[{ts, temp}]`, only while the primary has no usable fit: the no-model schedule path); the `v4` block no longer carries `gate`/accuracy-gated emptiness: `ready` means v4 has lines to draw (`sensors` lists them, `"_ca"` first: v4's "Climate Advisor reading" line, the only line of a `_ca`-only model; `breaks: {"_ca": [iso, ...]}` are the bedtime/wake-up sensor swaps within v4's 24 h horizon, none at daily resolution; Issue #1400), top-level `ca_swaps` (`[iso, ...]`, Issue #1400 follow-up) is the same rule for the whole window plus 6 days ahead, built by `get_chart_data()` whichever engine runs (`_chart_ca_swaps` -> `prediction_accuracy.ca_swap_epochs`; `[]` at daily resolution): the page breaks every line that follows the reading CA uses (the actual CA reading, v3, v4's `_ca`) there, falling back to `v4.breaks._ca` for an older backend, `reason` is `ok`/`no_model`/`not_running`/`shadow_off`/`error`. `prediction_accuracy` adds `primary_engine` and `shadow_engine`; `gate`/`gate_summary` are descriptive only (the live 30-day scorecard since Issue #1492).

### Chart capabilities (Issue #1459)

**Chart capabilities (Issue #1459, additive, display only):** `capabilities` is always present on `chart_data` (live and historical views): seven booleans describing what THIS zone has set up, so the Status chart key locks a control only when the home cannot have it (a missing key, from an older backend, means every capability is true). Built by `coordinator.chart_capabilities()` on the executor thread from config and `hass.states` only (no I/O, never the registry):

| Key | True when | Read from |
|---|---|---|
| `v4_running` | v4 is the primary or the comparison engine | `prediction_engines.is_running(config, "v4")` (the same `running_ids()` as `prediction_engines`) |
| `outdoor_sensor` | `outdoor_temp_source` is `sensor` / `input_number` and `outdoor_temp_entity` is set | the same keys the outdoor listener reads |
| `fan` | `fan_mode` `hvac_fan`, or `whole_house_fan` / `both` with a `fan_entity` | `automation._fan_device_label()` + `fan_entity` |
| `door_sensors` | at least one `door_window_sensors` entry | `_resolve_monitored_sensors()` (what `_resolved_sensors` is built from) |
| `occupancy` | a home / vacation / guest toggle entity is set | `_OCCUPANCY_TOGGLE_KEYS` (the occupancy listeners' keys) |
| `humidity_indoor` | the #1414 resolver finds a value NOW for the day room or the bedroom | `humidity_sources.resolve_humidity()` with `_humidity_role_inputs()` (the chart rows' inputs) |
| `humidity_outdoor` | the resolver finds an outdoor value NOW | same, outdoor role |

The humidity device-sensor tier is cache-only here (`_companion_sensors_cache`): `_read_chart_humidity()` fills it on the event loop at every chart row, for both indoor rooms, so a bedroom sensor's humidity counts in the daytime. A lookup not cached yet (right after a restart, before the first row) reads as available: a humidity flag is false only once a warmed lookup found nothing, so time never locks a control. A check that raises reads True (nothing locks) and logs at debug. Nothing reads it for a decision (`tests/test_chart_capabilities_1459.py`, `tests_ha/test_chart_history_hold_1406.py`, `tests_ha/test_chart_humidity_1414.py`).

**Chart data additions (Issue #1230 R2, additive; every older key keeps its shape and unit, except `v4.scores`, removed in #1495):** `indoor_sensors` (`[{id, name, role, primary}]` for each indoor sensor that read in the window, from chart_log `indoor_sensors`), `actual_indoor_sensors` (`{entity_id: [{time, temp}]}`, converted to the display unit like `actual_indoor`), and `v4`: `{ready, reason, model, leads, sensors, future, future_at, baseline, past, corrected_outdoor}` (`prediction_accuracy.build_chart_v4`). Since 0.9.4 there is no accuracy gate: `ready` means v4 has something to draw (a model or archived sensor lines), `reason` is `ok`, `no_model`, `not_running` (v4 is neither the primary nor the comparison engine), `shadow_off` (no store/archive) or `error`. While not ready, `past`, `future`, `baseline` and `corrected_outdoor` are empty. When ready: `past` = `{sensor: {lead: [{ts, temp}]}}` for leads `1h/4h/12h/24h` (what v4 said that long before each 30-minute slot: live archive first, the backtest file for older slots; hourly means beyond 3 days, daily beyond 30), `future` = newest 24 h line per sensor (empty for a historical `before_ts` view), `baseline` = the same predict with no setpoints, `corrected_outdoor` = `{past, future}` the weather service's outdoor values after v4's learned correction. `_ca` is never drawn (it follows the sensor CA reads and jumps when that swaps). Display only: nothing reads these for a decision (a v4 primary reaches the decisions through the separate control feed, [Prediction Engines Spec](prediction-engines-spec.md#control-feed-r6b)).

**Past band during a time-of-use bank (Issue #1406, additive, 0.9.6+):** a `state_log` row may carry `hold_lower` / `hold_upper` (display unit, converted like `lower` / `upper`): the band the chart drew at that moment when it differs from the band schedule in `lower` / `upper`, e.g. an Away cool bank to 77 °F in a 60–80 °F band is `lower` 77 / `upper` 80 (the schedule) and `hold_lower` 60 / `hold_upper` 77 (the hold). Written only on such rows (a bank that owns the thermostat, a deferred bank, the Away/Vacation widened period); rows from before 0.9.6 never have them. A historical view (`before_ts` more than 1 h before now) builds `target_band` (and `defense_lines`) from the hold when a row has both keys, else from `lower` / `upper`; the frontend draws the past band the same way. In 7d/30d/1y buckets the pair is the mean of each row's drawn band (its hold, else its `lower`/`upper`), present only when a row in the bucket had it. `lower` / `upper` keep their meaning. See [Chart State Log Spec](chart-log-spec.md#hold-fields-issue-1406).

**Chart Data Query Parameters:** `range` (string, default `24h`) and `before_ts` (Unix ms, optional). When `before_ts` is absent, the window ends at now (live mode); when present, the window is anchored at that point for historical navigation.

### GET /api/climate_advisor/prediction_accuracy (Issue #1230 R1)

Occupant view: a read-only page that shows how well prediction engine v4 (the default primary engine since 0.9.4) guessed the room temperature hours ahead, next to v3 and "the temperature just stays put". Reading it changes nothing in the house. Implementation: `ClimateAdvisorPredictionAccuracyView` (`api.py#L1377`) -> `prediction_accuracy.build_prediction_accuracy` (`prediction_accuracy.py#L181`); data and files: [v4 Shadow Spec](v4-shadow-spec.md).

**Query parameters** (every bad value is clamped to its default, never a 400, like `chart_data`):

| Param | Values | Default | Notes |
|---|---|---|---|
| `zone` | config entry id (`entry_id` accepted too) | the only zone; with several zones and no `zone` the view refuses with 400 (`resolve_zone(..., allow_guess=False)`, the `_ambiguous_zone_payload` body with `zones`) instead of guessing: a scorecard showing another zone's numbers would mislead the per-zone v4 decision. The preview page always sends `zone` once `/status` has listed the zones | |
| `sensor` | an indoor entity id, or `_ca` | `_ca` | `_ca` = the reading Climate Advisor itself uses. Unknown ids simply return no points |
| `lead` | `1h`, `4h`, `12h`, `24h` | `4h` | How far ahead the prediction was made. Invalid -> `4h` |
| `range` | `6h`, `12h`, `24h`, `3d`, `7d`, `30d`, `1y` | `24h` | Window length. Invalid -> `24h` |
| `before` | ISO timestamp | now | The window ends here (scrolling back). Unparseable -> ignored; a naive time is read in the HA local zone |

**Downsampling** (same thresholds as `ChartStateLog.get_entries`): window up to 3 days -> `"raw"` (one point per 30-minute slot); up to 30 days (`7d`, `30d`) -> `"hourly"` (mean of `actual`/`v4`/`v3`/`flat` per local hour, `t` = hour start); longer (`1y`) -> `"daily"` (per local day). `stats` are always computed from the undownsampled slots. `heat_runs` is `[]` in `daily` mode.

**Units.** Internally everything is degrees F. At this boundary absolute temperatures (`actual`, `v4`, `v3`) go through `display_temp(..., 1 dp)` and errors (`*_mae`, `*_bias`, and the `v4`/`v3`/`flat`/`bias` of `gate` rows) through `display_delta(..., 2 dp)` (no 32 offset). `unit` is the symbol (`"°F"` / `"°C"`). The page appends it and does no conversion of its own.

**How a point is built.** One point per 30-minute slot that a non-event chart row (with a reading, or with v3's `pred_indoor`) or a v4 prediction covers. **Each engine is scored on its own points (Issue #1400):** a zone whose v4 archive is still empty still gets `actual`, `v3` and `flat` points and their stats. The v4 value of a slot is what v4 said `lead` before that slot (first write wins). `actual` is the chart-log reading of the chosen sensor nearest that slot (within 20 minutes; `indoor` for `_ca`, `indoor_sensors[entity]` otherwise). `v3` exists only for `sensor=_ca` and `lead=4h` (v3's archive is 4 h ahead, stored as chart-log `pred_indoor`; note that since #1230 R6 X5 rows written while v3 is neither the primary nor the comparison engine carry `pred_indoor: null`, so v3 then scores only over older history). `flat` ("no change") is the sensor reading `lead` before the slot.

**Merge rule (live archive + backtest file).** Live archive slots (`climate_advisor_v4_archive_<id>.json`) win. A point from the published backtest file (`climate_advisor_v4_backtest_<id>.json`, `points[sensor][lead]`) is used only for a 30-minute slot the live archive does not cover; its `actual`/`v3`/`flat` fill in only where the chart log no longer has a row. v4's live history exists only from the first release with v4 running (0.9.4); older ranges come from the backtest. `gate` and `gate_summary` are NOT taken from the backtest file any more (Issue #1492): they are the live scorecard below. The backtest file's own `gate`/`gate_summary` are still written by the tool (its report) but ignored here. v3 points: at 4 h the chart log's `pred_indoor`, at any lead also v3's own archive (`climate_advisor_v3_archive_<id>.json`, 1/4/12/24 h, Issue #1492) for slots the chart log lacks, then the backtest's `v3`.

**Live scorecard (`gate` / `gate_summary`, Issue #1492).** `prediction_accuracy.live_scorecard`, on every request, over the last `SCORECARD_WINDOW_DAYS` (30) days ending now (independent of `range` / `before`). Rows: `_ca` for each season (heating, summer) at `1h`, `4h`, `12h`, `24h` (8 rows, always present). A point is a 30-minute slot with a chart-log reading at the slot and at slot − lead ("no change"); its season is that of the local day the prediction was made (slot − lead) by what the HVAC did that day (`hvac_season.day_seasons`, the same rule `tools/predict_backtest.py` imports). v4 from the live archive, v3 as above. v4 and "no change" MAEs and the bias are over the same points (both present, `n`). Issue #1904: v3 is compared with v4 only over the points that have a v3 prediction (`n_v3`; the `v3` MAE is over those), and only when there are at least 72 of them; otherwise `beats_v3` is `null` and the row is judged against "no change" only (v3 off, still collecting, or v3 ran for too little of the window). `scored` = n >= 72 and both MAEs; `pass` = scored and v4 < v3 (where judged) and v4 < "no change" and |bias| <= 0.5 °F and coverage (v4's share of the row's points) >= 0.8. A row with n < 72 is unscored with the reason `not enough data yet (n=…, need 72)`. `v3_state` is `ok`, `collecting` (no v3 point yet at that lead) or `off` (v3 is neither the primary nor the shadow, so nothing records it); the collecting / off reasons are notes and never fail a row.

**Response**

| Field | Meaning |
|---|---|
| `zone`, `sensor`, `lead`, `range`, `unit` | Echo of the resolved request |
| `sensors` | `[{id, name, role}]`, one entry per id (a `_ca`-only model no longer adds a second `_ca`, Issue #1400): first `{id:"_ca", name:"Climate Advisor reading"}`, then the model's and chart-log sensors with a friendly name and a role (`thermostat's finer sensor`, `thermostat`, `bedroom sensor`, `room sensor`); entity ids found only in the archive/backtest are appended with an empty role. Each entry also has `has_v4` (v4 predicted this sensor at least once: live archive or backtest, any look-ahead) and `has_readings` (the chart log has a reading for it, any time; `_ca` = the `indoor` column), Issue #1431: the page labels a sensor without v4 "no v4 data yet" and disables one with neither |
| `start`, `end`, `downsample` | Window (ISO, local offset) and `raw`/`hourly`/`daily` |
| `points` | `[{t, actual?, v4?, v3?, flat?}]` ascending; fields absent when unknown (`v4` is absent on slots v4 has not predicted) |
| `heat_runs` | `[[start, end], ...]` spans of consecutive chart rows with `hvac == "heating"` (page shades them) |
| `stats` | `{n, n_v3, n_flat, v4_mae, v3_mae, flat_mae, v4_bias, v3_bias}` over the window, each engine over its own points (`n` = v4's, `n_v3`, `n_flat`); bias = mean(predicted - actual), positive = ran warm; `null` where there is nothing to score |
| `model` | `{confidence: "none"|"low"|"ok", fitted_at, span_days}`; `confidence: "none"` with nulls when no model is stored |
| `gate` | The live scorecard (Issue #1492): 8 rows `{zone, sensor: "_ca", season: "heating"|"summer", lead: "1h"|"4h"|"12h"|"24h", v4, v3, flat, bias, n, n_v3, coverage, v3_state: "ok"|"collecting"|"off", beats_v3, beats_flat, bias_ok, scored, pass, reasons}`; `v4`/`v3`/`flat`/`bias` are errors in the display unit (`null` with no points; `v3` `null` while collecting/off), `beats_*`/`bias_ok` `null` when a side is missing or not judged (`beats_v3` with fewer than 72 v3 points). Information only |
| `gate_summary` | `{live: true, window_days: 30, start, end, min_n: 72, passed, scored, with_v3, total}`; `with_v3` (Issue #1904) = scored rows also judged against v3. The page shows "Last 30 days, live" and a verdict: "The Standard model beats both v3 and \"no change\" in N of M scored rows" when every scored row had v3, "beats \"no change\" in N of M scored rows" when none did (and the v3 columns are left out when no row has a v3 prediction), "beats \"no change\", and v3 where v3 made predictions, in N of M scored rows (v3 made predictions in K of them)" otherwise; unscored rows are added as "; U more rows not scored yet", and with nothing scored it reads "U rows not scored yet". The Debug tab's backtest line follows the same three cases. `null` only if the scorecard failed (logged at WARNING, empty table) |
| `primary_engine`, `shadow_engine` | The zone's configured engines, so the tiles lead with the primary and the key names each engine by its role ("v4 (main engine)", "v3 (comparison)", "(not running now)") |
| `ca_swaps` | `[iso, ...]` (Issue #1431, additive): when the reading Climate Advisor uses swapped sensor (bedtime / wake-up) inside the window, by the Status chart's rule (`prediction_accuracy.ca_swap_epochs` over the chart log's `band_sensor` changes, plus every configured bedtime/wake time outside the recorded span while `sleep_indoor_temp_entity` is set; the view passes `sleep_indoor_temp_entity`/`sleep_time`/`wake_time` from the zone's config). `[]` at daily resolution. The page breaks every `_ca` line (actual, v4, v3, "no change") there and marks the time |

Sample (trimmed; full fixture `tests/fixtures/prediction_accuracy_sample.json`):

```json
{"zone": "9a0c...", "unit": "°F",
 "sensors": [{"id": "_ca", "name": "Climate Advisor reading", "role": "the reading Climate Advisor uses"},
             {"id": "sensor.hallway_temp", "name": "Hallway", "role": "thermostat's finer sensor"}],
 "sensor": "_ca", "lead": "4h", "range": "3d",
 "start": "2026-10-31T04:00-07:00", "end": "2026-11-02T19:00-08:00", "downsample": "raw",
 "points": [{"t": "2026-10-31T06:00-07:00", "actual": 64.9, "v4": 64.0, "v3": 66.0, "flat": 65.7}],
 "heat_runs": [["2026-10-31T06:30-07:00", "2026-10-31T06:45-07:00"]],
 "stats": {"n": 65, "n_v3": 65, "n_flat": 61, "v4_mae": 0.76, "v3_mae": 1.6, "flat_mae": 1.51, "v4_bias": 0.07, "v3_bias": 1.36},
 "model": {"confidence": "ok", "fitted_at": "2026-11-02T03:15:00-08:00", "span_days": 30},
 "gate": [{"zone": "Zone 1", "sensor": "_ca", "season": "heating", "lead": "4h", "v4": 0.76, "v3": 1.6, "flat": 1.51,
           "bias": 0.07, "n": 1176, "n_v3": 1176, "coverage": 0.97, "v3_state": "ok", "beats_v3": true, "beats_flat": true,
           "bias_ok": true, "scored": true, "pass": true, "reasons": []}],
 "gate_summary": {"live": true, "window_days": 30, "start": "2026-10-10T12:00:00-07:00",
                  "end": "2026-11-09T12:00:00-08:00", "min_n": 72, "passed": 2, "scored": 4, "with_v3": 4, "total": 8}}
```

Errors: 400 several zones loaded and no `zone`/`entry_id` given (body `{message, zone_selection_required: true, zones, zone_count}`, the zone-resolution Repairs issue is raised on every such request); 503 Climate Advisor not loaded or an unknown `zone`. The payload is built in the executor (it reads the backtest file and walks the chart log); the view itself only calls `coordinator.v4_accuracy_inputs()` on the loop.

### Engines and debug keys for v4

- `GET /api/climate_advisor/engines` -> existing engine status plus `v4` = `coordinator.v4_model_summary()` (`api.py`, `ClimateAdvisorEnginesView`).
- The same payload carries `emitter` = `coordinator.emitter_model_summary()` (Issue #1775, phase 2) only for a zone whose `heating_system` is radiators or underfloor (the key is absent otherwise): `label` ("Radiator / underfloor model (shadow)"), `has_model`, `confidence`, `fitted_at`, `diagnostics` (`tau_e_h`, `confidence`, `cost_cut`, `post_stop_rise_min`, `post_stop_runs`), `scores` (errors in the user's unit; per lead 1h/4h/12h `n`, `emitter_mae`, `v4_mae`, `flat_mae`, `delta`, `emitter_bias`, `v4_bias`; `post_start` / `post_stop`; `heating_days` against `min_heating_days`), `last_fit`, `last_fit_error`, `fit_running`, `archive_slots`. Read-only; nothing decides from it.
- `GET /api/climate_advisor/automation_state` (debug state) -> `v4_model` = the same dict (`coordinator.py`).
- Keys (temperatures/errors in the user's unit; `unit` carries the symbol): `has_model`, `confidence`, `fitted_at`, `span_days`, `n_anchors`, `mae_by_lead` (`{"1h","4h","12h"}` training MAE), `primary`, `sensors`, `schema_version`, `unit`, `engine_available`, `mass` (hidden thermal-mass estimate), `fit_running`, `last_fit` (`{at, reason: nightly|first, seconds, ok}`), `last_cycle` (`{at, ms, predicted, archived, inputs}`), `archive_slots` (slots per sensor line). Failure yields `{has_model: false, confidence: "none", error: true}`. Debug visibility only; nothing consumes it for a decision.

### POST Endpoints

| URL | Purpose | Key response fields |
|---|---|---|
| `/api/climate_advisor/force_reclassify` | Force immediate day reclassification | `status`, `message` |
| `/api/climate_advisor/send_briefing` | Send today's briefing via notify service. A real notification is limited to one per zone per 60 s (shared with the `resend_briefing` service): an early repeat is 429 `{error_code: too_frequent, error_msg.params.seconds}`; `{"notify": false}` (regenerate) is not limited (Issue #1772) | `status`, `message` |
| `/api/climate_advisor/respond_suggestion` | Accept, dismiss, or feedback a learning suggestion | accept (an acknowledgement; Issue #1652: no setting changes): `status`, `acknowledged` (the key), `changes` (always `{}`, kept so older clients that read it still work); dismiss: `status`, `dismissed`; feedback-only: `status` |
| `/api/climate_advisor/cancel_override` | Cancel active manual temperature override | `status`, `message` |
| `/api/climate_advisor/resume_from_pause` | Resume automation from door/window pause | `status`, `message`, `restored_mode` |
| `/api/climate_advisor/cancel_fan_override` | Cancel active fan override | `status`, `message` |
| `/api/climate_advisor/toggle_automation` | Enable or disable automation engine | `status`, `automation_enabled`, `message` |
| `/api/climate_advisor/ai_investigate` | Run AI Investigator skill | Delegated — returns `coordinator.ai_skills.async_execute(...)` result dict, plus `error_code`, `cut_short`, `cut_short_code` (Issue #1336); the streaming form is SSE, see [AI investigate stream fields](#ai-investigate-stream-fields-issue-1336) |
| `/api/climate_advisor/delete_report` | Delete a stored investigation report (`report_type: "investigation"`, `timestamp`) | `success`, `found`; 400 `invalid_json` / `missing_timestamp` / `invalid_type` |
| `/api/climate_advisor/submit_github_issue` | Create a GitHub issue from a report (needs the GitHub repo + token configured; the token is never logged or returned) | `success`, `issue_url`, `issue_number` (`issue_url` is passed on only if it starts with `https://github.com/`, otherwise it is `""`; the issue still exists and the dashboard shows its number without a link, Issue #1762); or `success: false` with `error` (`not_configured`, `network_error`, `github_api_<status>`); 400 `invalid_json` / `missing_title` / `invalid_issue` (title over 256 characters, body over 65000, more than 5 labels, or a label that is not a string of 1 to 50 characters; a `labels` value that is not a list still falls back to `["bug"]`) |

### GET /api/climate_advisor/ai_limits (Issue #1336)

**What the occupant experiences.** Before an investigation starts, the dashboard checks the
chosen AI provider's settings. If the output limit or context window is too small, it lists
what to raise and where, with *Run anyway* and *Cancel*. If the provider's limits can't be
read, a one-line note says so and the run starts. Reading this changes nothing.

`GET /api/climate_advisor/ai_limits?entry_id=<id>` (or `?zone=`). Auth required, like every
view. Built by `ai_limits.async_read_limits(hass, config)`, the same reader the options
flow's `ai_limits_warning` step uses. Response:

```json
{"entity_id": "<resolved entity or null>",
 "integration": "<domain or null>",
 "readable": true | false,
 "checks": [{"kind": "output" | "context" | "combined",
             "setting": "max_tokens" | "num_ctx",
             "value": 3000, "required": 8192, "ok": false}],
 "ok": true | false}
```

| Field | Meaning |
|---|---|
| `entity_id` | The AI Task entity used: `ai_task_entity`, or HA's preferred entity when that is empty; `null` when none resolves |
| `integration` | The entity's integration domain (`anthropic`, `openai_conversation`, `google_generative_ai_conversation`, `ollama`, ...), or `null` |
| `readable` | Whether Climate Advisor knows where this provider stores its limits |
| `checks` | One entry per readable limit. `required` is `AI_REQUIRED_OUTPUT_TOKENS` (8192) for `output`, `AI_REQUIRED_CONTEXT_TOKENS` (16384) for `context`, `AI_REQUIRED_COMBINED_TOKENS` (24576) for `combined`. `value` is the stored setting, or the integration's default when it is absent |
| `ok` | `false` only when a readable check fails. Unreadable means `readable: false` and `checks: []`, with `ok: true` |

| Provider | `checks` |
|---|---|
| Anthropic, OpenAI | one `output` check on `max_tokens` (absent = 3000) |
| Google | one `output` check on `max_tokens` (absent = 19400) |
| Ollama | one `combined` check on `num_ctx` (absent = 8192) |
| OpenRouter, Nabu Casa Cloud, custom | none (`readable: false`) |

Detail and sources: [AI Integration: provider limits](ai-integration.md#provider-limits-climate-advisor-can-read).

### AI investigate stream fields (Issue #1336)

The `ai_investigate` SSE protocol is unchanged except for three additions. The non-streaming
JSON result gets the same `error_code`, `cut_short` and `cut_short_code`.

| Event | Added field | Value |
|---|---|---|
| `{"type": "status", "text": ...}` | `key`, plus `params` if any | `ai.status_gathering`, `ai.status_sending` or `ai.status_provider`. The dashboard renders `key` through `frontend/i18n/ai/<lang>.json` and falls back to `text` |
| `{"type": "error", "message": ...}` | `error_code` | `ai_output_limit`, `ai_context_limit`, `ai_task_no_entity`, `ai_provider_error`, or `null` |
| `done` | `cut_short` (bool), and `cut_short_code: "ai_report_cut_short"` when true | `true` when `parse_investigation_response` shows any required section empty while `full_text` is non-empty |

The text arrives as one `text` event (no streaming deltas or thinking). Contracts: [ai-skills-spec.md](ai-skills-spec.md#cut-short-and-error-codes-issue-1336),
[claude-api-spec.md](claude-api-spec.md#error-classification).

## Sensitive Field Redaction

`ClimateAdvisorConfigView` applies a two-case redaction rule before serialising any config setting:

1. **A `"sensitive": True` flag in `CONFIG_METADATA`** — no field carries it today (`ai_api_key`, the only one, was removed with built-in Claude in 0.9.101). Redacted via the metadata check: `meta.get("sensitive")`.
2. **`notify_service`** — no metadata flag; redacted via a hard-coded name check: `if key == "notify_service"`.

Both cases substitute `"configured"` if a value is present, or `"not set"` if absent. The raw value is never included in the response. All other fields return their actual value.

## Config Display Transforms

Before returning config values, `ClimateAdvisorConfigView` applies these transforms:

| Transform | Fields affected | Rule |
|---|---|---|
| `seconds_to_minutes` | `sensor_debounce_seconds`, `manual_grace_seconds`, `automation_grace_seconds`, `override_confirm_seconds`, `welcome_home_debounce_seconds` | Integer value divided by 60 |
| List → count string | Any list-typed field | Replaced with `"N configured"` |
| Time → string | Any `time` object | `str(value)` |
| `temp_abs` (`display_transform` in `CONFIG_METADATA`, Issue #1048/#1050) | 10 absolute temperature settings: `comfort_heat`, `comfort_cool`, `setback_heat`, `setback_cool`, `sleep_heat`, `sleep_cool`, `threshold_hot`, `threshold_warm`, `threshold_mild`, `threshold_cool` | Stored °F; value converted with `temperature.display_temp()` into the user's `temp_unit` (1 decimal) and the entry gains `unit` (`"°C"` / `"°F"`). |
| `temp_delta` (same mechanism) | 6 "degrees of tolerance" settings: `max_setback_depth_f` and the five `comfort_deadband_{hot,warm,mild,cool,cold}_f` | Stored °F deltas; value converted with `temperature.display_delta()` (scale-only, 1 decimal -- the same conversion the options form uses, Issue #1063) into the user's `temp_unit`, and the entry gains `unit` (`"°C"` / `"°F"`). The "(°F)" suffix was dropped from these six labels (`const.py`) because the unit now travels with the value. |
| Missing key fallback | Any key absent from the config entry (added after entry was created) | Falls back to `meta.get("default")` |
| Temp-source label (`temp_source_label`) | `outdoor_temp_source`, `indoor_temp_source` | Friendly source label, plus the selected entity id (Issue #1032): `Dedicated sensor — sensor.x`; `… (<reason> — using weather service)` while the outdoor sensor is falling back; `Weather service — sensor.x selected but not in use` for a pre-#1032 mismatch. **Indoor (Issue #1033):** `indoor_temp_source` gets the same treatment from the zone's primary-sensor failure episode, with the consequence worded as pausing rather than falling back: `Dedicated sensor — sensor.x (<reason> — indoor decisions paused)`, `Dedicated sensor — none selected (indoor decisions paused)` when a dedicated source has no entity, and `Thermostat's built-in sensor (<reason> — indoor decisions paused)` for `climate_fallback`. **Companion sensor (Issue #1230 R1b):** while the thermostat's finer same-device temperature sensor is the indoor reading, `climate_fallback` shows `Thermostat (finer sensor — sensor.x)` (set by `thermostat_companion_sensor`, default `auto`; see [Bug D](08-COMPUTATION-REFERENCE.md#bug-d--thermostat-companion-sensor-issue-1230-r1b)). `<reason>` is the human label of `no_reading`/`unavailable`/`stale`/etc. (shared `SENSOR_REASON_LABELS`); the suffix is absent while the sensor is healthy. Entity id only (never a friendly name); the frontend HTML-escapes every settings value. |

**Where `unit` lives:** in each `settings` entry of the response, not in `CONFIG_METADATA` -- the unit depends on the installation's configured `temp_unit`, while `CONFIG_METADATA` is static (`tests/test_config_metadata.py` enforces that it carries only `display_transform`, never a temperature unit; its static `time_unit` of a time setting rides in the response as `time_unit`). Only numeric (non-bool) values are transformed. The frontend appends `unit` via its single `unitSymbol()` helper.

**Units across the other endpoints (Issue #1050):** every temperature the status/learning endpoints and the sensors expose is built with `display_temp()` / `display_delta()` from `temperature.py` (absolute vs scale-only delta) instead of hand-rolled `round(from_fahrenheit(...))` copies: status `indoor_temp`, `outdoor_temp`, `ca_target_heat/cool` (resolved through `automation.resolve_active_band()` with the engine's TOU away/vacation expansion -- the band the thermostat is armed with; before the first classification, `fallback_edges_without_classification()` supplies a sleep/day-only placeholder, Issue #1080; since Issue #1345 assembled by `automation.active_thresholds_for()`, which also feeds the zone's **Heat Threshold** / **Cool Threshold** sensors, so the sensors and these fields always agree -- see [08 Computation Reference](08-COMPUTATION-REFERENCE.md) §5d), `nat_vent_*`, `trend_magnitude`; learning `comfort_range_low/high` and `tomorrow_plan`. The Compliance sensor's `comfort_range_low/high` attributes and the Day Type sensor's `trend_magnitude` attribute are now in the user's unit too (previously raw °F) -- see [temperature-conversion.md](temperature-conversion.md).

## Message siblings and codes (Issue #1341)

Every occupant-facing prose field keeps its name and its meaning. It is rendered in the **backend language** (`hass.config.language` mapped to one of the 16 shipped languages, `i18n.hass_language`); in English it is byte-identical to before. Beside it, a sibling named `<field>_msg` holds the same message as the wire form of `i18n.Msg` (`{"key": "status.auto.grace_period", "params": {...}}`; typed params per [i18n-spec](i18n-spec.md#messages-typed-params-and-the-wire-format-d3)). The dashboard renders `_msg` with `CAI18N.tw()` in the viewer's own language; a field whose value is plain text with no catalog message yet has `_msg: null`. Catalog areas: `status` (status, next action, fan, contact, pre-cool, remote offset, hold sentences) and `errors` (API errors and action replies).

**New fields on `GET /status`**

| Field | Meaning |
|---|---|
| `automation_status_msg`, `status_code` | `status_code` is the stable code of the Status line: `disabled`, `starting_weather`, `starting_init`, `windows_planned`, `nat_vent`, `nat_vent_soft_start`, `paused_away`, `paused_vacation`, `paused_door_window`, `override_pending`, `override_stuck`, `resumed_door_window`, `grace_period`, `tou_hold`, `tou_precondition`, `tou_high_cost`, `tou_high_cost_idle`, `active_vacation`, `active_away`, `active_guest`, `active`. Params (cause, duration, clock times, source) travel in `automation_status_msg`. |
| `next_action_msg`, `next_action_code` | Next User Action. `next_action_code` names the branch (`comfortable`, `open_windows_cooler`, `away_line`, ...); `null` when the text came from the operation timeline card (still plain English until its module converts). |
| `next_automation_action_msg`, `next_automation_action_code`, `next_automation_time_msg` | Next Automation card and its clock (`status.clock`, a typed `time` param). |
| `fan_status_msg`, `fan_status_code`, `whf_status_msg`, `whf_status_code`, `hvac_fan_status_msg`, `hvac_fan_status_code` | The three fan cards **keep their English values** (the documented "Fan Status Values" tokens, plus the rate-limit and indoor-blind notes): dashboards and automations compare them. `_code` is the token's code (`disabled`, `inactive`, `active`, `active_unconfirmed`, `running_manual_override`, `off_manual_override`, `running_untracked`, `running_thermostat`, `nat_vent_idle`); `_msg` renders token and notes in the viewer's language. |
| `contact_status_msg`, `contact_status_code` | `no_sensors`, `all_closed` or `counts` (the open / not-responding counts are params). `contact_status` itself is rendered in the backend language. |
| `pre_cool_status_msg` | The pre-cool line (`scheduled`, `rescheduled`, `suppressed`, `active`, `not_applied` are the codes in the message keys under `status.pre_cool_status.*`). |
| `pause_suppressed_classification_text_msg` | The "classification suppressed" line. |
| `remote_offset.text_msg`, `remote_offset.context_label_msg` | The remote-sensor sentence and its sensor label; `remote_offset.text` / `context_label` are in the backend language. |
| `current_hold.text_msg`, `current_hold.after_text_msg` | The time-of-use bank sentences; `text` / `after_text` are in the backend language. |

**Other siblings.** `automation_state` (debug): `last_action_reason_msg` (`status.action_reason`; the action and the reason as a message; `last_action_reason` stays the English record, and a restart shows the English record only because the message is not persisted), `comfort_family_hold_msg`, `promise_summary.promises[].label_msg`, the remote-offset and thermostat-notice rows (`text_msg`, English `text` kept because the AI context reads it). Sensors in `chart_data.indoor_sensors` and the prediction-accuracy `sensors_meta`: `role_code` + `role_msg` (`name` is the entity's own friendly name, or the `name_msg` of the "Climate Advisor reading" row).

**Errors and action replies.** A prose error is `{"error": "<text>", "error_code": "not_loaded", "error_msg": {...}}` (status codes unchanged). A reply that was already a stable code (`timeline_not_ready`, `night_strategy_not_ready`, `invalid_json`, `missing_timestamp`, `invalid_type`, `not_configured`, `missing_title`, `network_error`, `github_api_<status>`) keeps `error` as that code and adds `error_code`, `error_msg` and `error_text` (the sentence in the backend language). Action replies (`status: "ok"`) keep `message` and add `message_msg`. Text produced outside `api.py` (the investigator's failure text, the AI rate-limit reason, the night-strategy `reason`) is passed through as it is.

**Stored data stays English** (D4): `event_log` `reason`/`detail` and `last_action_reason` are English records; `indoor_source_changed` and `humidity_source_changed` events add `reason_key` / `reason_params` (and `from_role_key` / `to_role_key`, `subject_key`, `from_kind_key` / `to_kind_key`) beside their English text.

## Error Handling

| Code | When issued |
|---|---|
| 400 | Invalid parameter, missing or invalid JSON field, JSON parse failure |
| 403 | AI feature disabled in config, or investigator feature not enabled |
| 429 | AI request limit exceeded |
| 500 | AI investigation skill returned a failure result |
| 503 | Coordinator not yet loaded, or AI client unavailable |

**Silent clamping**: Out-of-range numerics are never rejected with 400. The `hours` parameter in `event_log`, an unrecognised `range_str` in `chart_data`, and the `hours` field in AI activity requests are all silently clamped or reset to their defaults.

## Event Log Truncation Signal

**Decision (Issue #432):** Silent clamping of `hours=` (above) means a caller can request a window the stored event log doesn't actually reach back far enough to cover — before this fix, both `event_log` and `activity_record` would render whatever partial data existed with no signal that it was incomplete. Both endpoints now include two additive response fields, computed identically (each view derives `cutoff = now - hours` and compares it against the oldest stored entry's `time`):

| Field | Type | Meaning |
|---|---|---|
| `is_truncated` | bool | `True` if the event log's oldest stored entry is newer than the requested window's cutoff — i.e. the response cannot possibly cover the full requested window, regardless of cause (fresh install, recent restart, or the `EVENT_LOG_MAX_AGE_HOURS`/`EVENT_LOG_CAP` retention backstop having already evicted older entries). `False` otherwise. |
| `oldest_available` | string (ISO timestamp) or `null` | The `time` field of the oldest event currently in storage (`coordinator._event_log[0]`). `null` only when the event log is currently empty. |

`hours=` parameter handling itself is unchanged by this fix — this is a pure additive change to both responses; existing consumers that ignore the two new fields are unaffected. See [Event Log Provider](ai-skills-spec.md#event-log-provider) and the coordinator retention brief in [Architecture Reference](02-ARCHITECTURE-REFERENCE.md) for how the underlying log's retention window is enforced.

## Coordinator Access Pattern

- **Prediction accuracy (Issue #1230 R1)**: the view calls the public `coordinator.v4_accuracy_inputs()` once on the event loop (shallow copies plus the archive object) and builds the payload in the executor, so no coordinator attribute is read off the loop.
- **Primary**: `coordinator.data.get(key, default)` — reads from the last 30-minute update cycle snapshot.
- **Freshness bypass**: `hass.states.get(climate_entity_id)` is called directly for live HVAC state to avoid serving stale data between update cycles.
- **Private attribute access**: `api.py` reads these coordinator attributes directly by name: `coordinator._last_briefing`, `coordinator._briefing_sent_today`, `coordinator._occupancy_mode`, `coordinator._event_log`, `coordinator._current_classification`, `coordinator._last_outdoor_temp`, `coordinator.automation_engine` (and the engine's private fields).

## Security Notes

- **AI status endpoint**: the status dict holds counters and the AI Task entity id only; Climate Advisor stores no AI key (removed with built-in Claude, Issue #1650).
- **Suggestion accept**: Accepting a suggestion writes nothing to the HA config entry and changes no setting (Issue #1652: every suggestion is advice). Unknown keys are rejected with a 400.
- **Config endpoint**: See [Sensitive Field Redaction](#sensitive-field-redaction) — no raw sensitive value is ever returned.
- **`current_setpoint`**: Returned as `null` when HVAC mode is off — withheld for UX clarity, not security.

## Invariants

1. Every view class sets `requires_auth = True` — no endpoint is reachable without a valid HA long-lived access token.
2. A field flagged `"sensitive": True` is never present in any API response — redacted at the redaction layer before serialisation, not conditionally (no field carries the flag today).
3. `notify_service` is never returned as a raw value — redacted by hard-coded name check independent of its metadata flags.
4. Suggestion accept writes nothing to the HA config entry (Issue #1652); an unknown suggestion key is rejected.
5. All numeric range parameters are clamped, not rejected — no 400 is issued for an out-of-range numeric param.
6. `ai_limits` never blocks anything and writes nothing; it only reads the chosen entity's registry entry and subentry options (Issue #1336, [boundary exception §3](HA-BOUNDARY-EXCEPTIONS.md#3-ai-task-generate-data-and-the-limit-lookup-issue-1336)).
7. `ai_status` is install-wide: the same response for every zone (Issue #1336).

## Disclosure Path

← Tier 2 parent: [02-ARCHITECTURE-REFERENCE.md](02-ARCHITECTURE-REFERENCE.md)
→ Tier 3 (not yet authored): per-endpoint request/response contracts (pre-conditions, post-conditions, field-level invariants)
↔ Siblings: [state-persistence.md](state-persistence.md), [temperature-conversion.md](temperature-conversion.md), [thermal-model-v3-spec.md](thermal-model-v3-spec.md), [grace-periods-spec.md](grace-periods-spec.md)
