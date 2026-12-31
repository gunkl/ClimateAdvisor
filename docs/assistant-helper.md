# Home Assistant's assistant helper (Issue #1864)

Tier 2 brief. Code: `custom_components/climate_advisor/llm.py` (the Home Assistant platform) and
`custom_components/climate_advisor/assistant_helper.py` (Home Assistant-free logic). Tests:
`tests/test_assistant_helper_1864.py`, `tests/test_repairs_no_forecast_1864.py`,
`tests/test_submission_check_assistant_1864.py`, `tests_ha/test_assistant_helper_1864.py`,
`tests/test_assistant_guides_1943.py`, `tests_ha/test_assistant_guides_1943.py`, `tests_ha/test_assistant_describe_1943.py`,
`tests/test_example_automations_2052.py`, `tests_ha/test_example_automations_2052.py`.

## Scope

Home Assistant's `llm` integration asks each loaded integration's `llm.py` for tools (`async_get_tools(hass,
llm_context, api_id)`). Climate Advisor answers with three read-only tools. Home Assistant versions without the `llm`
integration never import `llm.py`; the minimum Home Assistant version is unchanged.

| Tool | AI option (API id) | What it returns |
|---|---|---|
| `climate_advisor__check_setup` | "Home Assistant" (`homeassistant`, admin) | Per zone: missing or unavailable entities (`entity_health`, plus the entity settings it does not sweep: `ASSISTANT_ENTITY_CHECKS` and each room's `ROOM_ENTITY_CHECKS`), a weather service with no forecast (`forecast_source`), the setup forms' own warnings re-run on the saved settings (`config_flow._setpoint_warnings`, `_whf_setup_findings`, `zone_registry.thermostat_owned_by_other_zone`, each time-of-use schedule's pre-heat / pre-cool limit warnings `scheduler.schedule_limit_warnings`, Issue #1984), settings that only act on radiators or underfloor but are on or chosen for another Heating system (`radiant_only_setting_problems`, Issue #1968: Radiant overshoot control, the radiator / underfloor model as Prediction or Comparison engine), a thermostat that never reports when it heats or cools (`coordinator.thermostat.no_report_notice`, Issue #1350), a zone that is not running, and open Climate Advisor Repairs notices with their text. Each with what to do. |
| `climate_advisor__explain_setting` | "Home Assistant" (`homeassistant`, admin) | One setting (by key or label, or the one setting part of a name matches): label and help text in Home Assistant's language, `CONFIG_METADATA` description, default, each zone's current value (per room or schedule for room and time-of-use settings), where to change it, its features, doc link. A feature (fireplace, rooms, whole-house fan, ...): its guide, with example automations where the home's own automations do part of the work (Issue #2052). Several matches: the list of them. Without a setting: every setting and feature. |
| `climate_advisor__describe_zone` | "Home Assistant" and "Device control" (`assist`) | What the zone does now and why, from `coordinator.data` and the engine's pause/override/grace flags; today's plan, the short briefing, tomorrow's forecast and each configured feature's live state (Issue #1943, below). On `assist`, only zones whose thermostat is exposed to the assistant. |

Tool names and the option each joins are owner decisions (one-way doors, 2026-12-09).

## Data rules

Allowed: setting values, entity ids and friendly names, room names, temperatures, current state. Never: the GitHub
token, any key, secret or password, exact latitude/longitude, log files. One step decides: `is_secret_setting()` (a
key containing token, key, secret, password, latitude or longitude, `REDACTED_CONFIG_KEYS`, or a `sensitive`
CONFIG_METADATA entry) and every answer passes `scrub()`, which removes any secret value from every string.

## Completeness

`assistant_helper.py` lists how `check_setup` covers each repair notice (`REPAIR_COVERAGE`) and each setup form
warning or error (`SETUP_WARNING_COVERAGE`), or why not (`REPAIR_EXCLUSIONS`, `SETUP_WARNING_EXCLUSIONS`,
`SETTING_EXCLUSIONS`). `tests/test_assistant_helper_1864.py` fails when a notice created anywhere in the package, an
error key in `strings.json` or a setting is in neither list, and when a setting has no help text or no doc section.

## Explain a setting: lookup, guides, room values (Issue #1943)

`resolve_query()` takes the question as given: a setting key or label said exactly (any case, Home Assistant's
language) wins; then a feature guide (`find_guides`: every word of the question, less words such as "how do I
configure", in the guide's id, title or aliases; a word may be the start of one, or a near miss for a typo); then
settings whose key or label hold every word (`search_settings`); then the guide a question in plain words is about
(`rank_guides`: half how much of the question a guide covers, half how near its closest name or example question is, more when the question says one of its longer names in full, rare
words counting most and words no guide says counting against; an answer needs `ASK_ANSWER_MIN`). When nothing is clear,
the answer is not an error: `no_match_answer` lists the closest guides (`ASK_CLOSEST_MIN`), every feature's name and "do
not guess". Form controls (`manage`, `room_manage`,
`delete_room`, `delete_schedule`) are not settings (`SETTING_EXCLUSIONS`).

`FEATURE_GUIDES`: one entry per feature (zone basics, temperatures, wake-up and bedtime, day types and briefing,
occupancy, doors and windows, manual changes, whole-house fan, HVAC fan, Humid-Air Guard, outdoor air, ventilator,
fireplace, rooms, room steering, blower balancing, Rooms card, bedroom sensor, temperature sources, main sensor away,
two thermostats, single room heater, awake schedule, comfort periods, which temperature comes first, schedule card,
heating demand, high-cost hours from a price source or calendar, time of use, notifications, Automation switch, learning, prediction engines, fine-tuning, cost
estimate, AI Investigator, GitHub, troubleshooting). Each has a summary (at most 300 characters), at least three example `questions` in people's own words, what it needs, the
steps in order (each naming setting keys, all changed in one place, with an optional note), its entities
(`<platform>.<key>`) and services, and a doc section. The answer renders each setting with the form's label and help
text, each zone's current values, and each zone's entity ids found in the entity registry (unique id
`<entry id>_<key>`; per-room entities are named only). English text: AI input. A setting's doc link is its most
specific guide's section in `docs/configuration-options.md`, else its form step's.

Room settings are stored inside `rooms[]` under other names (`sensor`, `target_offset`, `priority`, `in_use_entity` /
`occupancy_entity`, `balance`, `balance_entity`, `drives`, `when`, `schedule_start`, `schedule_end`, `fireplace`);
`ROOM_FIELD_VALUES` reads each with the Rooms form's own readers. Time-of-use fields are stored per schedule under the
form's names (`SCHEDULE_FIELDS`). Both answer `{room or schedule name: value}`.

Guard (`tests/test_assistant_guides_1943.py`): every setting, `services.yaml` service and `strings.json` entity is in
a guide or in `GUIDE_EXCLUDED_SETTINGS` / `_SERVICES` / `_ENTITIES` with a reason; guides name only things that exist;
doc sections exist; every Rooms and TOU form field has its reader. Each failure says what to add, and where.

## Example automations (Issue #2052)

`guide_examples.GUIDE_EXAMPLES`: for a feature that only publishes a signal or a setting (ventilator, dampers and smart
vents, heat source, House Heating, heating demand, a thermostat that does not report heating, temperatures, wake-up time, arrival window, whole-house fan
recommended, thermal learning, the months a time-of-use schedule applies, high-cost hours from prices or a calendar), the working automation, script or helper its guide returns as `example_automations`: what it
does, the YAML, the zone it is filled in for, the ids to replace, the entities the zone does not have yet, and a note.

- **One source.** `docs/configuration-options.md` prints the same text in the section the example names (`doc`), for a
  zone titled "Living Room" in °F. Change both together.
- **Filled in.** `[[<platform>.<key>]]` becomes the zone's own entity id, `[[room.room_comfort_demand]]` its first room's
  sensor, `[[entry_id]]` its id, `[[temp:71]]` that °F temperature in the zone's unit. With several zones, the one that
  has most of the entities is used. A value the zone lacks becomes `<platform>.your_zone_<key>` and is listed.
- **The person's own devices** are ids starting with `your_`, each explained in `yours`.

Guard (`tests/test_example_automations_2052.py`): a section of the configuration page with an example automation that no
guide returns, a guide that mentions people's own automations without an example, and a difference between docs and
guide each fail; `EXAMPLE_EXCLUDED_SECTIONS` / `EXAMPLE_EXCLUDED_GUIDES` hold the exceptions with their reason.
`tests_ha/test_example_automations_2052.py` loads every example in Home Assistant and runs most of them;
`tests_ha/test_heating_feedback_example.py` runs the one for a thermostat that does not report heating.

## Check setup: entity settings the sweep does not watch (Issue #1943)

`ASSISTANT_ENTITY_CHECKS` (fireplace signal, fireplace room sensor, extra thermostat, sleep sensor and its humidity
sensor, indoor and outdoor humidity sensors, AI Task entity while AI is on) and `ROOM_ENTITY_CHECKS` (each room's
sensor, in use signal and balance signal) report a missing or unavailable entity like the sweep, with where to change
it. They stay out of `entity_health.ENTITY_HEALTH_REGISTRY` on purpose: that registry raises dashboard banners and
notifications. Guard: every form field holding an entity (`*_entity`, `*_entities`, `*_sensor`, `*_sensors`, plus
`room_in_use`) is swept, checked here or listed in `ENTITY_CHECK_EXCLUSIONS` (`thermostat_companion_sensor` is a
choice from a list, not an entity), and no key is in both.

## Repairs fix steps

A fix step that changes a setting only shows that setting, prefilled and explained; the occupant saves it, through
`config_flow.commit_zone_settings()` (the options screen's own save: entry data, then a "reload needed" notice). Today:
`weather_no_forecast_<entry_id>` (choose another weather service). Notices with no single-setting fix stay text only.

## describe_zone fields (Issue #1943)

Read-only, English (AI input) whatever Home Assistant's language, temperatures in the zone's unit (`unit`). Each read is
tolerant: a view that fails leaves its field out and the rest of the answer stands. A feature's field is left out when
the zone does not use it, never sent as null. One zone with every feature stays under 4 KB (tested).

| Field | Shape | Source (no second copy of any decision) |
|---|---|---|
| `running`, `unit`, `thermostat_name`, `thermostat_mode`, `thermostat_reports`, `automation_enabled`, `status`, `next_automation_action`, `next_automation_time`, `advice_for_you`, `last_action_reason`, `fan`, `pre_cooling`, `lockout`, `day_type`, `trend`, `occupancy`, `indoor_temperature`, `outdoor_temperature`, `aiming_for`, `forecast_high_today`, `forecast_low_today`, `note` | text, number or bool | the fields every zone has (Issue #1864): `coordinator.data`, the thermostat's state, the Automation switch |
| `blower_balancing` | what the blower balancing does now | `assistant_helper.blower_balancing_summary` on `coordinator.blower_balance_view()` (Issue #1587) |
| `plan_today` | list of text, at most `PLAN_TODAY_MAX_LINES` (12) | `coordinator.timeline.operations_lines(lang="en")`: the briefing's operations list, bullets removed |
| `briefing` | text | `coordinator.briefing.short_en()`: today's short daily briefing |
| `forecast_high_tomorrow`, `forecast_low_tomorrow` | number | `coordinator.data` |
| `holds` | list of text | as before; the hold sentence is rendered in English from its message (`text_msg`) |
| `fireplace` | `burning`, `holds_heating`, `heating_held_at`, `effect` (the Status line), `blower_spreading_heat`, `fire_room`, `fire_room_temperature` (never a stove's: left out when no sensor in the room can be read), `signal_unavailable`; while the Fireplace Room Sensor is on the stove (Issue #2072): `room_sensor_on_stove`, `heat_alerts_read` (main sensor / fireplace room's own sensor) | `coordinator.fireplace.status()`, `rooms.fire_room()` |
| `steering` | `who_steers` (rooms / bedroom sensor / remote sensor / main sensor / nobody: away setback), `rooms` (names), `push`, `thermostat_set_to`, `reading`, `held_to`, `until`, `rooms_not_steering_because` | the Rooms payload's `steering_now` (`room_balance.steering_now` on `api._steering_now_inputs`), reasons from the Rooms card's catalog text. Present with a steering room, or while a sensor steers |
| `outdoor_air_blocked_by` | list of text | `coordinator.outdoor_air.blocks()` (Humid-Air Guard, "Outdoor air not suitable"), the Windows recommended reason names |
| `fan_held` | text | `coordinator.fan.nat_vent_held_by()`, the Status fan line's text (humid air, outdoor air, fireplace, ...) |
| `whole_house_fan_recommended` | `run_now`, `why` (the entity's reason text), `fan_running` | `coordinator.signals.whole_house_fan_recommendation()` (Issue #1940); whole-house fan zones only, also with the Automation switch off |
| `heat_source` | `use` (Main / Second / Both), `second_thermostat`, `backup_takeover` (the Backup takeover choice as the form shows it), `outage` (only while a thermostat is out: `not_responding`, `backup`, `state` confirming / held / taken_over, `takes_over_at`, or while the first thermostat waits for its job back `state` switching_back, `responding_again`, `backup`, `switches_back_at`; `starts_below` / `starts_above` in the zone unit, `unit`, `room_readable`; Issue #1983) | `coordinator.sources.heat_source_setting()`, `config_entry.data["backup_takeover"]`, `coordinator.sources.outage_view()`; two-thermostat zones only |
| `ventilator` | `running`, `outdoor_air_mode`, `outdoor_air_recommended`, `why`, `next_start`, `next_stop` | `ventilation.ventilation_fractions()`, `coordinator.signals.ventilation_recommendation()`; zones with a ventilator or outdoor-air entity |
| `radiant_overshoot_control` | `enabled`, `acting` (`reason` overshoot / bedtime, `lowered_by`, `unit`, `until`, or null) | the zone's `emitter_overshoot_control` setting and `AutomationEngine.coast_adjustment_view()` (the Heat Threshold's `coast_adjusted`, Issue #1956); radiator and underfloor zones only |
| `night_temperatures` | `apply_now`, and while true `heat`, `cool` (the zone's unit) | `ComfortBand.night` of `coordinator.target_band.current_hold().band`, the band the thermostat commands use, not the clock. `heat` / `cool` are the range held, so they include an overnight pre-cool, a "Lower" high-cost period or a linked zone waiting for another. False while Away or on Vacation (true in the sleep hours when an arrival window has the house ready), with an early start under way, during a time-of-use pre-heat or pre-cool, when an edge is held at a safe temperature or by the fireplace, and whenever Climate Advisor is not setting its temperatures (`tou_bank_gates_pass()`, the Automation switch): a manual change, an open door or window, a fan session. No bedtime, wake-up time or sleep history is shared. Left out before today's plan exists |
| `bedroom_sensor_in_charge` | bool | `coordinator.data["sleep_indoor_sensor_active"]`; zones with a bedroom sensor. Which sensor is read during the sleep hours, not which temperatures apply: it can be true while `night_temperatures.apply_now` is false (a manual change, an early start) and false while that is true (radiators stopped early before bedtime, or no reading from the sensor) |
| `arrival_window` | `state` (set / preparing), `earliest`, `latest`, `start`, `back_to_away`, `mode`, `comfortable_at`, `home_learned_well_enough` (false: the times are estimates; null: nothing to warm up or cool down) | `coordinator.arrival.describe()` (Issue #1981); only while a window is set |
| `heating_demand` | `percent` (null while learning), `why` (the entity's reason text), `recent_error_points` | `heating_demand_live.heating_demand_now()` (Issue #1987); left out while heating is off |
| `radiator_runs` | `runs_watched`, `undisturbed_runs`, `average_overshoot` (text, user's unit), `minutes_to_peak`, `overshoot_correction`, `overshoot_correction_learned`, `bedtime_early_stop_fraction` | `EmitterLive.runs_view()` (Issue #1956, the Debug tab's numbers); radiator / underfloor zones only |
| `preheat_limited_to`, `precool_limited_to` | number (the zone's unit) | `coordinator.target_band.current_hold_payload()` (`kind` tou_bank, `limited`): a time-of-use pre-heat (pre-cool) held short of the comfort range by its schedule's "Pre-heat no higher than" ("Pre-cool no lower than", Issue #1984); only while that bank holds the thermostat |
| `linked_zones` | a room: `main_zone` (name), `uses_main_zone_home_away`, `uses_main_zone_high_cost_hours`, `heating_order`, `cooling_order`, `tests_each_heater_while_home`; a main zone: `rooms` (names), `house_heating`; both: `right_now` (what the zone does for the others, when anything). On `assist`, zones not exposed to it are left out | `linked_zones_live` (Issue #1986); linked zones only |
| `time_of_use_period` | `during` (`lower` or `off`), `until` (ISO time the period ends), `heating_to` or `cooling_to` (the zone's unit; for `off` the safe temperature heating or cooling is off to); after someone came home and the schedule says Go to comfort, `usual_temperatures_because` (`someone_came_home`) instead of a temperature | `tou.peak_at()` / `tou.relaxed_peak()` with `tou.lowered_edge()` / `tou.off_edge()` (Issue #1984 parts B and C): a high-cost period whose schedule says "During the period: Lower" lowers heating (raises cooling) now, or "Off" holds it at the lowest (highest) safe temperature; only while it does |
| `high_cost_hours` | `coming` (up to 6 periods under way or starting in the next 7 days: `start`, `end`, ISO times; empty when none are known), `more_after_these`, `hours_from` (the typed days and times, the chosen helper or sensor, or the typed ones as the backup because that can't be read). No schedule name and no price | `coordinator.high_cost_hours_ahead()` (Issue #2098): the schedules that apply now, whatever they do during the period; left out when none applies |
| `comfort_period` | `name`, `heat`, `cool` (the zone's unit) | `comfort_periods.active_period()` (Issue #2004): the comfort period in force; only while one is |
| `starting_early` | `mode` (`heat` or `cool`), `target` (the zone's unit), `ready_by` (ISO time), `home_learned_well_enough` (false: a fixed time ahead is used) | `coordinator.early.running` (Issues #2004, #2008): heating or cooling has started ahead of a wake-up or a comfort period; only while it has |
| `away_off` | `main`, `extra` (the "When away" choices as the form shows them), `in_force`, `sources_off`, `held` (heating / cooling / both), `never_started` and `unprotected` (freezing / overheating; only while a thermostat is really off), `protected_only_while_home_assistant_and_wifi_work` (the sides only a restarting thermostat covers), `restarts_past_safe_temperature`, `restarted_because`, `restarted_target` and `off_again_at` (only with the choice that restarts; the last two only during a run), `safety_minimum`, `safety_maximum` (the zone's unit) | the zone's `away_strategy_*` settings and `AutomationEngine.away_off_view()` (Issue #1985); only when a thermostat is set to Off |
| `delay_after_leaving` | `ends` (ISO time), `then` (what starts then, in the words of Next Automation: the Away temperatures, Off, or which thermostat does which), `until_then` (nothing is changed for Away yet; true from home and from Vacation) | `AwayOffLive.coming()` (Issue #2119), which Next Automation shows too; only while the Delay After Leaving runs. Left out after a restart (the wait is not resumed) and when an arrival window keeps the house ready at that moment |
| `ran_today` | `heating_hours`, `cooling_hours` (a number, or a text that says they are unknown until the thermostat has reported a run), and `whole_house_fan_hours` or, in a zone without one, `blower_without_heating_or_cooling_hours` | `coordinator.runtime_today.hours()` (Issue #2066): what the three runtime sensors count, from zero every night |
| `safety_limits` | `low`, `high` (the zone's unit), `unit`, `low_set`, `high_set` | `setpoint_combinations.safety_limits()` (Issue #1983): the lowest / highest safe temperatures in force; a side not set is the vacation temperature in force and bounds no band; always |
| `learning` | `thermal_learning_switch`, `learning_now`, `not_learning_because`, `cannot_learn` (only when the thermostat has never reported heating or cooling), `pending_suggestions` (count) | `coordinator.learning_pause.status()`, `coordinator.thermostat.no_report_notice()`, `coordinator.data["pending_suggestions"]`; always |

Tests: `tests_ha/test_assistant_describe_1943.py`, `tests_ha/test_away_delay_visible_2119.py`, `tests_ha/test_assistant_radiator_runs_1956.py`, `tests/test_safety_limits_1983.py`, `tests/test_stove_alerts_1897.py`.

## Keeping it complete (Issue #1943)

Every PR: a new feature, setting, entity, service or live state is in a feature guide (`FEATURE_GUIDES`) and, when it
has a live state, in a `describe_zone` field (the table above), or it is excluded with a reason. The guards in
`tests/test_assistant_helper_1864.py`, `tests/test_assistant_guides_1943.py` and
`tests/test_assistant_plain_questions_1943.py` (every guide's `questions` find it first; questions no guide has seen, and
questions about something else) catch settings, entities, services,
repair notices, setup warnings and entity settings; a missing `describe_zone` field is a review item (PR template).

`python tools/assistant_coverage.py --base <tag>` lists what was added since a release and what covers it
(`tests/test_release_coverage_report_1943.py`).

## Anchors

| Topic | Where |
|---|---|
| Platform entry point | `llm.py::async_get_tools` |
| Redaction | `assistant_helper.py::is_secret_setting`, `shown_value`, `redact`, `scrub` |
| Setting explanation | `assistant_helper.py::explain_setting`, `current_fields`, `STEP_DOC_SECTIONS` |
| Lookup and guides | `assistant_helper.py::resolve_query`, `FEATURE_GUIDES`, `guide_answer` |
| Example automations | `guide_examples.py::GUIDE_EXAMPLES`, `example_answers` |
| Room and schedule values | `assistant_helper.py::ROOM_FIELD_VALUES`, `SCHEDULE_FIELDS` |
| Assistant-only entity checks | `assistant_helper.py::ASSISTANT_ENTITY_CHECKS`, `ROOM_ENTITY_CHECKS`, `assistant_entity_problems` |
| Coverage lists | `assistant_helper.py::REPAIR_COVERAGE`, `SETUP_WARNING_COVERAGE` |
| Fix step | `repairs.py::WeatherNoForecastRepairFlow` |
| describe_zone feature fields | `llm.py::_plan_today`, `_feature_states` |
| What a release range added | `tools/assistant_coverage.py` |
