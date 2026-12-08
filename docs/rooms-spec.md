# Room sensors and per-room demand (R3a, Issue #1353)

Part of 1.0 Release 3 (#1353), placed next, ahead of Release 2 (#1545); partly satisfies #1503. Owner approved the
design on 2026-12-03. This spec is the contract later PRs build on.

**Purpose.** A zone can list up to 10 extra temperature sensors ("rooms"). Each room will get an output that says
whether it needs heat or cooling, so occupants can trim registers by hand or drive their own automations for dampers, radiator valves or floor-loop actuators.
**Climate Advisor never commands dampers, registers, radiator valves (TRVs) or floor-loop actuators** (HA Boundary Rule, `claude.md`); it only publishes demand.
Room readings do not enter control, learning, the sleep offset loop or recalibration in R3a.

## Status

| PR | Scope | State |
|---|---|---|
| 1 | Storage, Configure → Rooms (list/add/edit/delete, validation, 17 languages), docs row | **shipped in 0.9.126** |
| 2 | Pure decision module `room_demand.py` (strict typed) plus decision-table unit tests (°F and °C, hysteresis, dwell, stale) | **shipped in 0.9.127** |
| 3 | Coordinator wiring (listeners, latch, chart_log) and the two entity types, real-HA tests (create, remove, translate, unavailable, observe-only), a simulation scenario showing no chatter | **shipped in 0.9.129** |
| 4 | README Rooms section, entity row and an example automation; quality-scale notes; the [Balancing manual registers](balancing-manual-registers.md) guide; small PR 3 follow-ups (offset plausibility guard, dropout-grace wording) | **shipped in 0.9.131** |
| 5 | Rooms panel in the Climate Advisor dashboard: per-room performance and register/airflow advice, display only (see below) | **shipped in 0.9.134** |

## Owner decisions (2026-12-03)

| # | Decision | Door |
|---|---|---|
| Q1 | Per room: one ENUM status sensor (`heat_needed` / `cool_needed` / `satisfied`) plus a numeric signed-delta sensor, disabled by default. The delta sensor's device class is `temperature_delta` (owner decision 2026-12-03): HA converts a temperature-class value between units with the 32-degree offset, which is wrong for a difference, while `temperature_delta` converts by scale only, so a unit change in the entity settings (or in statistics) never turns a 2-degree gap into 35.6. It exists in every supported Home Assistant (checked: present in 2025.11 and every later release; `hacs.json` asks for 2026.3) | one-way |
| Q2 | "Needed" = the room is outside the zone's band in force now (`automation.active_thresholds_for()`, the same edges as the Heat/Cool Threshold sensors). `offset_from_main` and `zone_hvac_action` are attributes | one-way |
| Q7 | The main and bedroom sensors keep their current roles. The bedroom sensor may also be listed as a room, to get an output. No migration | two-way |
| Q13 | R3a under #1353, shipped next | two-way |

## Defaults (recommendations, open to change)

| # | Default | Door |
|---|---|---|
| Q3 | Room band = the zone band in force, exactly; per-room ranges come with Release 5 (#1587) | two-way |
| Q4 | Away / vacation: keep computing against the setback band; a `band_context` attribute says which | two-way-ish |
| Q5 | Room readings go into chart_log, so they get chart lines (about 7 MB/year per zone at 10 rooms) | two-way |
| Q6 | Storage `entry.data["rooms"]` = list of `{id: uuid, name, sensor}`, max 10; Configure → Rooms list and edit (the TOU scheduler pattern) | one-way-ish |
| Q8 | Hysteresis: enter 0.5 °F (0.3 °C) past the edge, release 0.5 °F (0.3 °C) back inside, 10-minute minimum hold; tuned in simulation | two-way |
| Q9 | Room sensor not updated for 120 min, or unavailable → output entity unavailable | two-way |
| Q10 | Observe-only: keep publishing, with an `automation_enabled` attribute | two-way |
| Q11 | No zone-level "safe state" or count entities until steering (R3c) | deferred |
| Q12 | README example automations (register notification, damper); a blueprint waits for R3c | two-way |
| Q13 | The demand sensor carries `heating_system` (`forced_air` / `radiators` / `underfloor`): the zone's own setting, never detected, read as `forced_air` when absent or unknown. Additive attribute (no entity, state or unique id change). Examples for TRVs, valve switches and floor actuators in [room-radiator-valves.md](room-radiator-valves.md) | two-way |

## Storage (PR 1, as built)

- **Where:** `entry.data["rooms"]`, beside the TOU schedules (`entry.data["schedules"]`), which is where the
  integration keeps every per-zone setting (there is no `entry.options` use).
- **Shape:** a list, at most `rooms.MAX_ROOMS` (10) long, of `{"id": <uuid4 hex>, "name": str, "sensor": <sensor entity id>}`.
- **Id:** assigned with `uuid.uuid4().hex` when a room is added, never changed by an edit. Future entity unique ids
  are `<entry_id>_room_<id>_demand` (and `_delta`), so a renamed room or a swapped sensor keeps its history.
- **Unknown fields are kept:** a field the form does not show (a later release's `drives`, `when`, own range or
  priority) is carried over when the room is saved again (`rooms.build_room`, as `scheduler.SCHEDULE_FIELDS` does).
- **Invariant (later releases must keep it):** `rooms` is always a list, and every room's `id` is always a
  string. This release's save path writes back only the entries `stored_rooms` returns, so a later release that
  stored a room without a string id (or `rooms` as anything but a list) would have that data dropped when an
  older release saves the zone's rooms.
- **Reading:** always `rooms.stored_rooms(config)`: a missing key (an entry from before rooms) or a non-list value
  reads as `[]`; an entry that is not a dict with a string `id` is skipped. No config-entry version bump and no
  migration: older releases ignore the key.
- **Saving raises the reload repair (since PR 3, 0.9.129):** the zone reads the rooms when its sensor platform is set
  up, so a save writes the entry and raises the usual `reload_needed` repair (the room outputs appear, change or go
  with the reload; the options flow never reloads by itself). In 0.9.126 and 0.9.127 nothing read the list, so a save
  raised no repair; the `reload_needed=False` option of `_commit_section` went away with PR 3.
- **Diagnostics:** the zone's `config` block shows the rooms with ids and sensor ids but each name replaced by `room_N`
  (0.9.135, `diagnostics._config_for_diagnostics`): a room name is free text that can be personal ("Emma's room") and the
  file is often attached to public issues. The chart log and the room tracker use the room id and carry no name.

## Configure → Rooms (PR 1, as built)

Menu entry `rooms`, right after Temperature Sources. The TOU scheduler's list and edit pattern:

- `rooms` lists each room as "name — sensor friendly name" (the entity id when the sensor has no state) plus
  "+ Add a room". At 10 rooms "Add" is not offered and the step description says why (the `rooms_full_notice`
  text in the `{notice}` placeholder; a notice, not an error).
- `rooms_add` ("Add a room") and `rooms_edit` ("Edit room") share one form: **Room name** (`room_name`),
  **Temperature sensor** (`room_sensor`, a `sensor` entity picker with no device-class filter: the server rules
  below decide), and, editing only, **Delete this room** (`delete_room`; deleting skips validation). A validation
  error keeps what was typed. If the room being edited no longer exists when the form is opened or submitted
  (deleted from another settings dialog), the flow returns to the list; an edit never turns into an add.
- Limits reach the text through placeholders (`{max}` rooms, `{max_len}` characters), never hard-coded numbers.

Validation (`rooms.py`, pure; the flow passes in live facts):

| Rule | Error |
|---|---|
| Name required after trimming | `room_name_required` |
| Name at most 40 characters (`ROOM_NAME_MAX_LENGTH`); no Unicode `Cc`, `Cf`, `Zl` or `Zp` characters (control, zero-width, bidi overrides, line/paragraph separators), so a name made only of them is refused too | `room_name_invalid` |
| Name unique in the zone after NFC normalisation, ignoring case (casefold); the name is stored NFC and trimmed | `room_name_duplicate` |
| Sensor exists (a state, or an entity registry entry for a sensor that is offline now) | `room_sensor_not_found` |
| Sensor reads temperature: device class `temperature` (state or registry), or a numeric state in °F, °C or K | `room_sensor_not_temperature` |
| Not the zone's main indoor sensor (`indoor_temp_entity` while `indoor_temp_source` is `sensor` or `input_number`) | `room_sensor_is_main` |
| Not the zone's outdoor sensor (`outdoor_temp_entity` while `outdoor_temp_source` is `sensor` or `input_number`) | `room_sensor_is_outdoor` |
| Not one of the thermostat's own temperature sensors (`indoor_temp.discover_companion_temp_sensors`), whatever the companion setting | `room_sensor_is_companion` |
| Not another room's sensor | `room_sensor_duplicate` |
| At most 10 rooms (the list hides "Add"; the edit step refuses an add past the cap) | `rooms_max_reached` |

The bedroom (sleep) sensor is allowed (Q7).

**Not re-validated later:** the rules run only when a room is saved. A later change elsewhere (the main indoor or
outdoor source switched to a room's sensor, a thermostat that gains a companion sensor, a sensor that loses its
temperature class) leaves the stored room as it is. PR 3 tolerates such rooms: the room is evaluated as usual (or shows
unavailable when its sensor reads nothing usable), the overlap with the main, outdoor or companion sensor is logged once
at INFO (room id and role, never the room's name), and setup never fails on them.

## Decision rules (PR 2, as built: `room_demand.py`)

Pure, strict-typed, no Home Assistant imports, no I/O; time is passed in. Internal °F throughout. PR 3 reads a
room sensor with `temperature.read_sensor_state_f(state, unit)` (it parses HA state strings, rejects unavailable and
non-finite values, and converts °C/K to °F); `room_demand.numeric_temperature_f` accepts only real numbers and
rejects numeric strings, so it is not a substitute. The margins are °F deltas (0.5 °F is about 0.28 °C, displayed as
0.3 °C; no Celsius maths happens in the decision, so °C and °F rooms at the same real temperature always agree).
Constants live in `const.py` (`ROOM_ENTER_MARGIN_F`, `ROOM_RELEASE_MARGIN_F`, `ROOM_MIN_HOLD_MINUTES`,
`ROOM_STALE_MINUTES`, the last aliasing `REMOTE_OFFSET_FRESHNESS_MINUTES`; since 0.9.129 also `ROOM_DROPOUT_GRACE_MINUTES`, below).

`decide_room_demand(*, temp_f, band, latch_state, latch_since, last_seen, available, now)` (keyword-only) returns a
frozen `RoomDemand(state, delta_f, latch_state, latch_since)`. `band` is the `active_thresholds_for()` dict (`heat` =
low edge, `cool` = high edge); it is read, never recomputed.

**`last_seen` (PR 3 must pass it right).** It is when the sensor last reported: HA's `state.last_reported` falling
back to `state.last_updated`, exactly as `temperature.is_sensor_stale` does. HA does not move `last_updated` when the
value is unchanged, so passing `last_updated` alone would turn a steady room (a bedroom overnight) unavailable. The
staleness comparison is the shared pure `temperature.is_timestamp_stale` (also used by `is_sensor_stale`).

| Rule | Behaviour |
|---|---|
| Enter | `heat_needed` when temp < low − 0.5 °F; `cool_needed` when temp > high + 0.5 °F (exactly 0.5 past is not enough) |
| Release | a latched state returns to `satisfied` once temp is at or past 0.5 °F back inside the edge (heat: ≥ low + 0.5; cool: ≤ high − 0.5) |
| Flip | `heat_needed` → `cool_needed` (or back) directly when the room crosses the whole band and passes the far entry margin |
| Minimum hold | after any state is entered (satisfied included) no change for 10 min; a change is allowed at exactly 10 min; a direct flip obeys it too; no latch time means no hold; an entry time in the future (clock moved back) or not comparable with `now` counts as an expired hold, never a freeze; the original entry time is kept while the state is held |
| Unavailable | sensor unavailable, non-numeric (None, text, bool, NaN, infinity), no usable band, or last seen more than 120 min ago (exactly 120 min is still fresh) → `unavailable`, `delta_f` None, and `decide_room_demand` returns no latch (see the dropout grace below for what the caller keeps). A missing or incomparable `last_seen` (not a datetime, naive against aware) counts as fresh, like `is_sensor_stale` |
| Dropout grace (0.9.129) | the caller keeps the room's last held state and entry time through an unavailable period (sensor unavailable or silent, or the zone's band missing: every `unavailable` decision counts the same) of up to `ROOM_DROPOUT_GRACE_MINUTES` (15; exactly 15 is still kept) and feeds them back when the sensor returns, so hysteresis and the hold carry on as if there had been no gap. The entity still shows `unavailable` during the dropout. The hold clock keeps running through the gap (the entry time is not moved, so a release that came due during a 10-minute dropout shows as soon as the sensor returns). After more than 15 minutes unavailable the latch is dropped and the room starts fresh (no hold). A gap start in the future or not comparable with `now` counts as over. Pure helpers `RoomLatch`, `latch_for_decision(latch, now)` and `latch_after(previous, decision, now)` in `room_demand.py`, so `decide_room_demand` itself stays unchanged |
| Delta | `delta_f` = signed distance outside the band now: negative below low, positive above high, 0.0 inside; unrounded; always against the band in force, not the latch |
| Band change mid-latch | the latch is re-evaluated against the new band (an away/vacation context switch); the minimum hold still applies |

Helpers for PR 3: `offset_from_main(room_f, main_f)` (room − main, None if either is not a number),
`state_translation_key(state)` (the state name for the three real states, None for `unavailable`),
`band_edges(band)` and `band_delta_f(temp, low, high)`. The caller (`room_tracker.py`) owns the latch as a `RoomLatch` and feeds it back on the
next call through `latch_for_decision` / `latch_after`. PR 3 notes: show the delta with `temperature.convert_delta` / `display_delta` (never `to_fahrenheit`, which would add 32); the no-chatter simulation includes unavailable blips of 5, 10 and 15 minutes (each costs only its own unavailable pair, plus at most two extra changes over a week) and a 20-minute outage (the latch resets). In 0.9.127 nothing read this module; since 0.9.129 `room_tracker.py` calls it.

## Entities (PR 3, as built in 0.9.129: `room_tracker.py` and `sensor.py`)

Two sensors per room, both on the zone's device, created when the zone's sensor platform loads (so a room added or
renamed in Configure appears or changes after the reload the "reload needed" notice asks for; a deleted room's
sensors disappear at once). The name is the room's own name plus a
translated suffix (`entity.sensor.room_comfort_demand.name` = `"{room} comfort demand"`, `room_comfort_delta` =
`"{room} comfort delta"`, with a `room` translation placeholder, in all 17 languages), so the entity ids look like
`sensor.<zone>_<room>_comfort_demand`. The entity id is built once when first registered; a rename changes the name,
never the unique id.

| | `comfort_demand` | `comfort_delta` |
|---|---|---|
| Unique id | `<entry_id>_room_<room id>_demand` | `<entry_id>_room_<room id>_delta` |
| Device class | `enum`, options `heat_needed`, `cool_needed`, `satisfied` (states translated: `entity.sensor.room_comfort_demand.state.*`) | `temperature_delta` (scale-only unit conversion: a temperature class would make HA convert a difference with the 32-degree offset); state class `measurement` |
| Value | the decision of `room_demand.decide_room_demand` | signed distance outside the band in the zone's display unit (`temp_unit`): negative below the low edge, positive above the high edge, 0 inside; converted with `temperature.display_delta` (scale only, never `from_fahrenheit`), rounded to 1 decimal |
| Unit | none | `°F` or `°C`, set explicitly from `temp_unit` |
| Enabled by default | yes | **no** (disabled by default; the demand sensor carries the same number as its `delta` attribute) |
| Unavailable | Home Assistant's own state, never a state of its own: the room's sensor is missing, `unavailable`, non-numeric, silent more than 120 min, no band, or the zone's last coordinator update failed | same |
| Icons | `icons.json`: fire / snowflake / thermometer-check by state | thermometer-lines |

Demand attributes (all in the zone's display unit; absolute temperatures with `display_temp`, delta and offset
scale-only): `source_entity` (the room sensor), `temperature`, `target_low`, `target_high` (the band edges in force,
from `active_thresholds_for()`, the same dict the Heat / Cool Threshold sensors read), `delta`, `offset_from_main`
(room minus the zone's main indoor reading, never the sleep-window swap; None when either is unreadable. The main reading is read without the indoor resolver, which keeps companion and recalibration state and must not run on every room event: it is the configured indoor sensor (or `input_number`) read like a room sensor, in its own unit and with the 12-hour silence rule, or else the thermostat's `current_temperature`; the thermostat's finer companion sensor is not used here. Since 0.9.131 a main reading outside the plausible indoor range, 40 to 110 °F (`indoor_temp.MIN_PLAUSIBLE_INDOOR_F` / `MAX_PLAUSIBLE_INDOOR_F`, the range the indoor resolver applies), counts as no reading, so a thermostat glitch cannot produce a huge offset; and any exception while reading the main sensor blanks only this attribute (logged once per room at debug), never the room's state),
`band_context` (the band's `context`: comfort, prefer_savings, sleep, away, vacation, tou_expansion, tou_bank),
`zone_hvac_action` (the thermostat's `hvac_action`, None when it reports none) and `automation_enabled` (False in
observe-only: the room outputs keep publishing, Q10). Q4: away and vacation keep computing against the setback band;
`band_context` says which.

**Reading the room sensor.** `room_tracker.read_room_temp_f` = `temperature.read_sensor_state_f` on the sensor's own
`unit_of_measurement` when it is °F, °C or K (HA converts temperature sensors to its unit system and says so in that
attribute), else the zone's `temp_unit`. `last_seen` is `state.last_reported`, falling back to `state.last_updated`
(`temperature.state_last_seen`, the one helper `is_sensor_stale` uses too). No plausibility window is applied (a reading of 0 degrees is a reading); the decision
rule's own unavailable rules decide.

**Reading the main sensor.** The zone's main indoor entity is `rooms.main_indoor_entity` (the configured sensor or helper, else the thermostat). The live `offset_from_main` reads it with `temperature.read_sensor_state_f` in the zone's unit, exactly as the indoor resolver and chart_log's `indoor_sensors` do, so the room entity and the Rooms panel agree even when the sensor's own unit differs (room sensors keep their own-unit rule).

**When a room is decided (`RoomDemandTracker`, one per loaded zone, built in `sensor.async_setup_entry` and released with
the entry).** On a state change of the room sensor; on a repeated report of the same state
(`async_track_state_report_event`: a steady sensor that was silent returns the moment it speaks); on every coordinator
update (each 30-minute cycle and every refresh request, which is what an occupancy, classification or schedule band
change causes: the room entities call `refresh` from their coordinator update, so the band in force is re-read); and when
a state's 10-minute hold ends (one one-shot timer per room, armed only while a hold is running, cancelled on unload), so
a steady room is released when the hold allows, not at the next cycle; when the room's sensor reaches 120 minutes of
silence (one one-shot timer per room at last seen + 120 minutes, re-armed on every report, cancelled on unload), so a
silent sensor shows unavailable at 120 minutes and not at the next cycle after it; and when the thermostat's state
changes (its `hvac_action` is shown on every room as `zone_hvac_action`). The entities are told, and write their state, only
when the room's `RoomReading` (a frozen dataclass, compared by equality) changed; a refresh that changes nothing writes
nothing. An entity also checks its own (availability, value, attributes) before any write, so a coordinator failure that
flips availability is written once.

**The latch is in memory only.** The held state and when it was entered are not stored: after a restart or a reload the
first reading starts a room fresh, with no hold, and shows the plain answer for the band in force (a room sitting in the
0.5-degree release zone then reads `satisfied`). Persisting it would add a stored format for at most ten minutes of
hysteresis. While running, a short dropout does not reset it: the dropout grace above keeps the held state and entry
time through up to 15 minutes of unavailable or silent sensor (the entity shows `unavailable` meanwhile, then decides with
the remembered latch); a longer outage starts the room fresh.

**Cleanup.** `room_tracker.remove_stale_room_entities(hass, entry_id, keep_room_ids)` removes the entity registry entries
whose unique id is `<entry_id>_room_<id>_<demand|delta>` for a room not kept. It runs when the options flow deletes a
room (so both entities, the disabled delta sensor included, are gone at once) and whenever the sensor platform loads (a
room removed by any route leaves nothing behind). Other entries are never touched.

**Not read by anything else.** The room readings do not enter control, learning, the sleep offset loop or recalibration.

### chart_log: `room_temps` (Q5)

Every row the coordinator writes (all five `append` sites) carries `room_temps`: `{room id: internal °F (2 dp) | null}`,
one entry per room the zone lists, `null` when the room reads nothing usable or has been silent for more than 120 minutes
(the moments its output is unavailable). It is a separate key from `indoor_sensors` on purpose (the v4 model fits a node
per `indoor_sensors` entry), is keyed by the room's stored id (a rename or a swapped sensor keeps its line), is written
only when the zone has rooms (no key, no growth, otherwise), and is stripped from `get_chart_data()`'s `state_log`.
Hourly and daily buckets carry the per-room mean under the same key. Additive and downgrade-safe: an older release
ignores the unknown key when it loads the file, and rows from before rooms have no key. Format details:
[chart-log-spec.md](chart-log-spec.md#room-temps-field-issue-1353).

### Tests

`tests/test_room_tracker_1353.py` (reader, tracker, entities, chart_log round trip including an old-format file, a
seven-day simulation of a room at the edge with and without unavailable blips) and
`tests_ha/test_room_entities_1353.py` (real Home Assistant: entities and registry, translated names and states in all 17
languages and in German, transitions with hysteresis and dwell on the frozen clock, stale and unavailable sensors,
the delta sensor and its unit change, a Celsius install, observe-only, a 5-minute blip in the release zone and a 20-minute
outage, the silent-sensor timer, the thermostat state change, deleting and adding a room through the options flow, the reload
repair, a room whose sensor is the main sensor, a missing sensor, the chart row). The simulation lives in the unit
tier (not in `tools/simulations`, whose scenario format drives the control engine, not room outputs).

## Owner additions (2026-12-03)

**PR 4 docs: ["Balancing manual registers" guide](balancing-manual-registers.md) (shipped in 0.9.131).** A per-room imbalance template sensor (`offset_from_main`, only
while heating or cooling), a 7-day `statistics` mean, a dashboard card ranking rooms with "open more / close a bit"
hints, and an optional weekly digest automation; the same for cooling, with the advice reversed.

**PR 5: Rooms panel in the CA dashboard (shipped in 0.9.134)** (display only, two-way door): per zone, each room's
performance and a register/airflow recommendation to even out heating (and cooling).

- Data: the room readings already in chart_log (Q5) plus `hvac_action`; no new stored format, no new entities.
- Per room: current temperature, demand state, average offset from the main sensor while heating (and while
  cooling) over the last 7 days, hours of heating observed, a trend sparkline.
- Recommendation (proposed defaults): needs at least 6 h of heating in the window; mean offset at or below
  -1.5 °F (-0.8 °C) → "open register more / more airflow"; at or above +1.5 °F → "close register a bit / less
  airflow"; within ±1.5 °F → "balanced"; under 6 h → "learning". Cooling uses the cooling-time offset with the
  advice reversed. Shown separately per season when both have data.
- The wording makes clear it is advice; Climate Advisor does not move registers or dampers.
- Translated (17 languages); Playwright UI tests plus unit tests for the advice computation; a real-HA test for the
  data endpoint.
- This is the display half of R3b (balancing advice); R3b entities, if ever wanted, stay a separate decision.

### Rooms panel, as built (0.9.134)

- **Where:** a "Rooms" card on the dashboard's **Analysis** tab (`#analysis/rooms`), shown only when the zone lists
  rooms (hidden for a zone without rooms, or against an install whose backend lacks the endpoint). `nd_rooms.js`;
  every word is a `dashboard.rooms.*` catalog message in the 17 languages.
- **Data:** `GET /api/climate_advisor/rooms` ([rest-api.md](rest-api.md)). `room_balance.py` (pure, strict typed) reads
  chart_log's last 7 days: each row's `room_temps`, the main sensor's reading in `indoor_sensors` (the same entity
  `offset_from_main` uses: the configured indoor sensor or `input_number`, else the thermostat; never the sleep-window
  swap) and the thermostat's `hvac`. The live state and temperature come from the zone's `RoomDemandTracker`
  (`coordinator.room_tracker`, set while the sensor platform is loaded). No new entity, option or stored format.
- **Offset and hours:** per room and per season (`heating` / `cooling` rows), the room minus the main sensor, weighted by
  the time until the next row; a stretch longer than 60 minutes between rows (a restart, an outage) counts for nothing,
  and the newest row counts until now. Hours are those observed with both readings present, so a room added mid-window
  counts from its first reading.
- **Advice** (the guide's numbers): at least 6 h in the season, else `learning`. Heating: mean offset at or below
  -1.5 °F (-0.8 °C) `open_more`, at or above +1.5 °F (+0.8 °C) `close_a_bit`, else `balanced`. Cooling is the same with
  the advice reversed. The limit is compared with the mean in the zone's display unit (scale only), constants
  `ROOM_BALANCE_*` in `const.py`; 0.8 °C is the limit as a Celsius zone reads it, so what the person sees is what the
  rule used. Heating and cooling are shown separately; a season with no observation is empty.
- **Sparkline:** the room's temperature as 3-hour means over the window (56 points, `null` where nothing was read).
- **Off the loop:** the chart log is walked in an executor job (`api.py:ClimateAdvisorRoomsView.get._build`, a
  `short_cpu` entry of the executor registry: about 18 ms for 10 rooms and 1,000 rows); the coordinator reads its inputs on
  the loop first (`room_balance_inputs`).
- **Valve wording for radiators / underfloor (0.9.140, UX review):** the payload carries the zone's `heating_system`
  (`api.py`, read from the zone's own config: forced air when the option is absent; never auto-detected). For
  `radiators` / `underfloor` the panel words the **heating** advice for a valve (`dashboard.rooms.advice.open_more_valve`
  / `close_a_bit_valve`: "Turn this room's radiator or floor-loop valve up / down a little") and the note says
  "valve, register or damper" (`advice_note_valve`). The advice codes, thresholds and cooling wording are unchanged.
- **Columns (0.9.140):** Room, Now, Comfort, Advice, Offset while heating, Offset while cooling, Trend. Advice sits next
  to Comfort and the Trend sparkline is hidden under 520 px, so the actionable cell is on screen on a phone.
- **Advice only:** the panel says so; nothing in it moves a register or a valve, and it has no write path.
- **Tests:** `tests/test_room_balance_1353.py` (advice table including the 1.5 °F / 0.8 °C edges, the 6 h boundary,
  cooling reversal, gaps, a room added mid-window, missing data, Celsius, the sparkline), `tests/test_rooms_api_1353.py`,
  `tests/rooms_panel_1353.mjs` (run by `tests/test_rooms_panel_1353.py` and in CI's i18n step),
  `tests_ha/test_rooms_panel_1353.py` (real Home Assistant: the endpoint's payload and auth) and the Playwright spec
  `tests/ui/rooms-panel-1353.spec.js` (not in CI).

## Steering, the bedroom room and balancing (step 4, as built in 1.0.17)

Occupant view: [Rooms that steer the thermostat](configuration-options.md#rooms-that-steer-the-thermostat-issue-1353).

- **Storage (owner approved 2026-12-08).** Optional fields on a stored room: `drives` (`heat` / `cool` / `both`;
  absent = advice only), `when` (`schedule` / `sleep` / `occupancy`; absent = always), `schedule_start` /
  `schedule_end` (`HH:MM:SS`, local) and `occupancy_entity`. `rooms.build_room` already keeps unknown fields, so an
  older release keeps them on a save. No schema version bump. Pure rules: `room_steering.py`.
- **Steering value, not decisions.** The rooms only supply the value the step-1 remote-sensor loop (#1194 / #1838,
  `decide_remote_offset`) steers on; the zone's main sensor keeps every comfort decision. The group of the loop's
  current mode steers (heat: heating group average; cool: cooling group average) under the context key `rooms:heat` /
  `rooms:cool`, so a mode change or a switch from the main sensor's context resets the offset. With a remote main
  sensor the coldest (heat) / warmest (cool) of the group and the main sensor steers. In the sleep window a bedroom
  sensor's sleep context wins. Every step-1 gate applies (occupant change, fireplace, away, override, door/window
  pause, fan, open window, debounce) and the 1-minute loop timer runs while any steering room exists. Only fresh,
  plausible readings count (`remote_reading_fresh`). Engine: `AutomationEngine._room_steering_context`,
  `room_steering_view`.
- **The bedroom room.** The zone's sleep sensor is the first room with `drives: both, when: sleep`; it is not a
  steering room (`steering_rooms` leaves it out) and behaves exactly as the sleep sensor did. The Rooms form writes
  the old key `sleep_indoor_temp_entity` whenever the bedroom room changes (`sleep_key_after_save`); at setup
  `reconcile_sleep_room` makes the list agree with the old key, which wins (an older release or the Temperature
  Sources step wrote it last) without ever discarding a room setting: a bedroom room whose sensor is no longer the
  key goes back to advice only; an advice-only room with the key's sensor becomes the bedroom room (full list or
  not); a room with the key's sensor and its own `drives` keeps its settings; with no such room a
  bedroom room named after the sensor is added (the migration). A full list keeps the old key alone, and a rooms list
  that does not read cleanly is never rewritten. Deleting the bedroom room clears the key only while the key still
  names that room's sensor (a key set in Temperature Sources in the same session stays).
- **Entities (`room_steering_live.py`).** Only for a zone with a steering room: Heating / Cooling group demand
  (the per-room demand rule on the group average, latch in memory), Steering priority (`none` / `heating` /
  `cooling`), Normal comfort target, Room steering active. One publisher per zone re-reads on coordinator updates,
  each minute and on any room sensor, occupancy entity or thermostat change, and writes only on change. Defined
  values after a restart and with inputs unavailable (off / `none`). The entities are removed from the registry when
  no steering room is left. With two thermostats (Issue #1546) the Normal comfort target reads the mode of the
  thermostat the loop steers (the source in use), and the rooms' offset stays on that thermostat: a Heat source switch
  hands the other one the plain target. Planning targets never include the offset; each thermostat's learning reads
  the setpoint that thermostat held (offset included, as for one thermostat, #1620).
- **Balancing.** Each counted stretch belongs to a run (consecutive heating or cooling rows); a run of 15 minutes or
  more is a long run. Each room gets per-season `regimes` (`short`, `long`: hours and mean offset) and a `pattern`:
  `grows_on_long_runs` when the long-run offset is at least 1.5 times the short-run one on the same side, `steady`
  otherwise, none until each regime has 1 hour. The payload lists `suggestions`: the rooms whose advice asks for a
  change, one per room (the season the zone runs now when both seasons ask, else the one farthest past the limit),
  farthest past the limit first, at most two, never "fully close". The season advice itself is unchanged.
- **Tests:** `tests/test_room_steering_1353.py`, `tests/test_room_balance_regimes_1353.py`,
  `tests/rooms_panel_1353.mjs` and `tests_ha/test_room_steering_1353.py` (real Home Assistant).

## Not in R3a

- Room readings in control, learning, the sleep offset loop or recalibration.
- Per-room ranges, priority and scores (R5). (Steering, the bedroom migration and the balancing split shipped in
  1.0.17, above.)

## Roadmap after R3a

- **R3b, balancing advice** (its display half is PR 5 above): each room's offset from the main sensor, sampled every 5 min only while `hvac_action`
  is heating or cooling, kept per season; ranked suggestions (never "fully close", at most two at a time).
- **R3c, steering and the bedroom migration:** per-entry "drives" (heat/cool/both) and "when" (always, schedule,
  sleep window, occupancy); generalises the #1194 outer loop; the bedroom sensor becomes one entry; zone-level
  "steering active" / "dampers fully open" entities and the blueprint.
- **R5, rooms with their own ranges (#1587):** an optional own range and priority per entry, occupancy in-use/idle
  (idle = comfort ±2 °F), per-room comfort scores, away/vacation ignore rooms.

The storage shape above is chosen so each of these adds fields to a room entry without a migration.
